"""On-demand dashboard. No listener until a private admin command starts one."""
import asyncio
from collections import deque
from datetime import datetime
import ipaddress
import logging
import os
from pathlib import Path
import re
import secrets
import ssl
import threading
import time

from aiohttp import web

from core import config, logfilter
from core.audit import audit
from core.auth import is_admin
from file_manager import is_allowed, is_valid_name, listdir_allowed
from services import health, plex, series, transmission, trash

STATIC = config.BASE_DIR / 'panel'
_lock = threading.Lock()
_codes = {}
_sessions = {}
_thread = None
_url = ''
log = logging.getLogger(__name__)


def _prune():
    for store in (_codes, _sessions):
        for k, (expires, uid) in list(store.items()):
            if time.monotonic() > expires or not is_admin(uid):
                store.pop(k)


def issue(uid):
    if not is_admin(uid):
        raise PermissionError
    with _lock:
        _prune()
        key = secrets.token_urlsafe(18)
        _codes[key] = (time.monotonic() + 180, uid)
        return key


def _exchange(code):
    with _lock:
        _prune()
        record = _codes.pop(code, None)
        if not record:
            raise web.HTTPUnauthorized()
        key = secrets.token_urlsafe(36)
        _sessions[key] = (time.monotonic() + 3600, record[1])
    audit(record[1], 'PANEL_LOGIN')
    return key


def _path(value):
    root = Path(config.SHARED_FOLDER).resolve()
    p = root / value
    if (p != p.resolve() or '..' in p.parts or not p.is_relative_to(root)
            or (p != root and not is_allowed(str(p)))):
        raise ValueError('Недоступный путь')
    return p


def _browse(value):
    path = _path(value)
    health.check_target(path)
    rows = []
    for name in listdir_allowed(str(path)):
        p = path / name
        try:
            rows.append(dict(name=name, directory=p.is_dir(), size=p.stat().st_size if p.is_file() else 0))
        except OSError:
            continue
    return sorted(rows, key=lambda x: (not x['directory'], x['name'].lower()))


def _change_file(data):
    src = _path(data['path'])
    if data['action'] == 'trash':
        trash.put(src)
        return
    if not is_valid_name(data['name']):
        raise ValueError('Недопустимое имя')
    if data['action'] == 'mkdir':
        new = _path(str(src / data['name']))
        health.check_target(src)
        new.mkdir()
        return
    if src == Path(config.SHARED_FOLDER).resolve() or src.is_mount():
        raise ValueError('Папка защищена')
    if src.parent == Path(config.SHARED_FOLDER).resolve() and src.name in config.PROTECTED_FOLDERS:
        raise ValueError('Папка защищена')
    dest = _path(data['folder'])
    health.check_target(dest)
    health.check_target(src.parent)
    new = _path(str(dest / data['name']))
    if os.path.lexists(new) or new.is_relative_to(src):
        raise ValueError('Неверное назначение или имя занято')
    # Never silently fall back to copy/delete across volumes.
    src.rename(new)


def _logs():
    if not os.path.isfile(config.LOG_FILE):
        return []
    with open(config.LOG_FILE, encoding='utf8', errors='replace') as f:
        return [logfilter.redact(s.strip())[:500] for s in deque(f, maxlen=80)][::-1]


def _dispatch(bot, uid, op, d):
    from handlers import reports, torrent
    if op == 'status':
        return health.snapshot()
    if op == 'check':
        health.check(bot, interactive=True)
        return health.snapshot()
    if op == 'queue':
        return transmission.queue_rows()
    if op == 'files':
        return transmission.get_files(d['hash'])
    if op == 'sections':
        return [dict(key=x['key'], title=x['title']) for x in plex.sections() if x.get('type') in ('movie', 'show')]
    if op == 'catalog':
        return plex.catalog(d['key'], int(d['offset']))
    if op == 'series':
        return series.subscription_rows()
    if op == 'inspect':
        sub = next((s for s in series.list_subs() if s['key'] == d['key']), None)
        if not sub:
            raise ValueError('Подписка не найдена')
        return series.inspect_show(sub)
    if op == 'browse':
        return _browse(d['path'])
    if op == 'trash':
        return [dict(id=r['id'], name=r['name'], until=r['until']) for r in trash.entries()]
    if op == 'logs':
        return _logs()
    if op == 'settings':
        return reports.get_report_config()
    if op == 'control':
        if not re.fullmatch('[a-fA-F0-9]{40}', d['hash']):
            raise ValueError('Неизвестный торрент')
        torrent.control(d['action'], d['hash'])
    elif op == 'subscription':
        series.configure(d['key'], d['field'], d['value'])
    elif op == 'restore':
        trash.restore(d['id'])
    elif op == 'file' and d['action'] in ('trash', 'mkdir', 'move'):
        _change_file(d)
    elif op == 'settings_save':
        from scheduler import tasks
        cfg = reports.get_report_config()
        t = datetime.strptime(d['time'], '%H:%M').strftime('%H:%M')
        if not all(isinstance(d['flags'].get(k), bool) for k in cfg['REPORT_SETTINGS']):
            raise ValueError('Проверь настройки')
        from core.storage import save_json
        new = dict(REPORT_TIME=t, REPORT_SETTINGS={k: d['flags'][k] for k in cfg['REPORT_SETTINGS']})
        save_json(config.REPORT_CONFIG_FILE, new)
        cfg.update(new)
        tasks.reschedule_report()
    else:
        raise ValueError('Неизвестная команда')
    audit(uid, 'PANEL_' + op.upper(), str(d.get('action', d.get('field', '')))[:24])
    return {'ok': True}


def application(bot, origin):
    @web.middleware
    async def guard(request, handler):
        if request.host != origin.split('://', 1)[1] or request.headers.get('Origin', origin) != origin:
            raise web.HTTPForbidden()
        try:
            result = await handler(request)
        except web.HTTPException:
            raise
        except Exception as exc:
            log.warning('Panel request failed: %s', type(exc).__name__)
            result = web.json_response({'error': 'Действие не выполнено. Проверь доступность сервиса, путь и права.'}, status=400)
        result.headers.update({'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
                               'Referrer-Policy': 'no-referrer',
                               'Content-Security-Policy': "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; object-src 'none'"})
        return result

    async def api(request):
        if request.content_type != 'application/json':
            raise web.HTTPUnsupportedMediaType()
        d = await request.json()
        op = request.match_info['op']
        if op == 'login':
            return web.json_response({'token': _exchange(d['code'])})
        key = request.headers.get('Authorization', '').removeprefix('Bearer ')
        with _lock:
            _prune()
            if key not in _sessions:
                raise web.HTTPUnauthorized()
            uid = _sessions[key][1]
            if op == 'logout':
                _sessions.pop(key)
                return web.json_response({})
        if op == 'poster':
            raw, mime = await asyncio.to_thread(plex.poster, d['thumb'])
            return web.Response(body=raw, content_type=mime.split(';')[0])
        return web.json_response(await asyncio.to_thread(_dispatch, bot, uid, op, d))

    async def frontend(request):
        return web.FileResponse(STATIC / (request.path[1:] or 'index.html'))

    app = web.Application(middlewares=[guard], client_max_size=16*1024)
    app.router.add_post('/api/{op}', api)
    for path in ('/', '/style.css', '/app.js'):
        app.router.add_get(path, frontend)
    return app


def start(bot):
    global _thread, _url
    with _lock:
        if _thread and _thread.is_alive() and _url:
            return _url
        host = config.PANEL_HOST
        ip = ipaddress.IPv4Address(host)
        port = int(config.PANEL_PORT)
        tls = None
        if not ip.is_loopback:
            if not any(ip in ipaddress.ip_network(n) for n in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')):
                raise ValueError('Нужен локальный IPv4')
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(config.PANEL_CERT, config.PANEL_KEY)
        origin = f"{'https' if tls else 'http'}://{host}:{port}"
        ready = threading.Event()
        errors = []

        async def run():
            runner = web.AppRunner(application(bot, origin), access_log=None, handle_signals=False)
            await runner.setup()
            try:
                await web.TCPSite(runner, host, port, ssl_context=tls).start()
                ready.set()
                await asyncio.Event().wait()
            finally:
                await runner.cleanup()

        def serve():
            try:
                asyncio.run(run())
            except Exception as e:
                errors.append(e)
                ready.set()

        _thread = threading.Thread(target=serve, name='Dashboard', daemon=True)
        _thread.start()
        if not ready.wait(8):
            raise TimeoutError
        if errors:
            raise errors[0]
        _url = origin
        return _url
