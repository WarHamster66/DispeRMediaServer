"""Health checks, event history and sampled metrics shared by the bot and dashboard."""
from collections import deque
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import socket
import subprocess
import threading
import time

import psutil
import requests

from core import config
from core.storage import save_json
from services import system_monitor as sm

log = logging.getLogger(__name__)
_lock = threading.RLock()
_checking = threading.Lock()
_states = {}
_samples = deque(maxlen=360)
_alerts = {}
_failures = {}
_last_io = None
_alert_file = config.DATA / 'alerts.json'


def _mounts():
    paths = {os.path.realpath(config.DISK_PATH)}
    paths.update(os.path.realpath(os.path.join(config.SHARED_FOLDER, p)) for p in config.ALLOWED_FOLDERS)
    try:
        table = Path('/etc/fstab').read_text().splitlines()
    except OSError:
        table = []
    targets = {line.split()[1].replace('\\040', ' ') for line in table
               if not line.lstrip().startswith('#') and len(line.split()) >= 2}
    return {p for p in paths if p in targets or os.path.ismount(p)}


_expected = _mounts()


def check_target(path):
    real = os.path.realpath(path)
    if not os.path.isdir(real):
        raise OSError('Каталог недоступен')
    for mount in _expected:
        if os.path.commonpath([real, mount]) == mount and not os.path.ismount(mount):
            raise OSError('Медиадиск не подключён')


def stamp():
    return datetime.now().strftime('%d.%m %H:%M:%S')


def observe(name, ok, detail, ms=None):
    with _lock:
        now = stamp()
        old = _states.get(name, {})
        _states[name] = dict(name=name, ok=ok, detail=str(detail)[:130], at=now, ms=ms,
                             last_ok=now if ok else old.get('last_ok'),
                             last_fail=old.get('last_fail') if ok is not False else now + ' · ' + str(detail)[:100])
        _failures[name] = 0 if ok is not False else _failures.get(name, 0) + 1


def _probe(name, func):
    start = time.monotonic()
    try:
        detail = func()
    except Exception as exc:
        observe(name, False, type(exc).__name__)
    else:
        observe(name, True, detail, round((time.monotonic() - start) * 1000))


def _storage():
    for path in _expected | {config.DISK_PATH}:
        check_target(path)
    reading = sm.media_temperature()
    extra = f' · {reading[0]} °C (SMART, {reading[1]})' if reading else ''
    return f'Свободно {psutil.disk_usage(config.DISK_PATH).free / 2**30:.0f} ГиБ' + extra


def _samba():
    if subprocess.run(['systemctl', 'is-active', '--quiet', 'smbd'], timeout=5).returncode:
        raise RuntimeError('smbd')
    return 'Работает'


def _internet():
    with socket.create_connection(('github.com', 443), timeout=5):
        return 'Прямой TCP 443 до GitHub'


def _solver():
    s = requests.Session()
    s.trust_env = False
    r = s.get(config.FLARESOLVERR_URL.rstrip('/') + '/', timeout=4)
    r.raise_for_status()
    return 'API доступен'


def check(bot, *, interactive=False):
    from services import transmission as tr, plex, lostfilm, rutracker, series
    if not _checking.acquire(blocking=interactive):
        return
    try:
        _probe('Медиадиск', _storage)
        if 'smbd' in config.CUSTOM_SERVICES:
            _probe('Samba', _samba)
        _probe('Plex', lambda: f'Библиотек: {len(plex.sections())}')
        _probe('Transmission', lambda: f'В очереди: {len(tr.get_all_torrents())}')
        if rutracker.is_configured():
            _probe('FlareSolverr', _solver)
            if interactive:
                status, detail = rutracker.probe_status()
                observe('RuTracker', status, detail)
            elif 'RuTracker' not in _states:
                observe('RuTracker', None, 'Не проверен · /rutracker' if rutracker.ready() else 'Вход /rutracker')
        if lostfilm.is_configured() and 'Вход LostFilm' not in _states:
            observe('Вход LostFilm', None, f'Подписок: {len(series.list_subs())} · /lostfilm'
                    if lostfilm.logged_in_as() else 'Вход /lostfilm')
        # Telegram может быть доступен только через прокси.
        _probe('Сеть', _internet)
        _probe('Telegram', lambda: 'API доступен' if bot.get_me() else 'Нет данных')
    finally:
        _checking.release()


def sample():
    global _last_io
    from services.network_tracker import _counters
    temps = sm.temperatures()
    t = temps.get('CPU')
    if t is not None:
        with _lock:
            threshold = 80 if _states.get('CPU', {}).get('ok') is False else 85
        observe('CPU', t < threshold, f'{t:g} °C')
    iface, rx, tx = _counters()
    now = time.monotonic()
    down = up = 0
    if _last_io and iface == _last_io[0]:
        dt = max(1, now - _last_io[1])
        down = max(0, rx - _last_io[2]) / dt
        up = max(0, tx - _last_io[3]) / dt
    _last_io = (iface, now, rx, tx)
    with _lock:
        _samples.append(dict(time=stamp(), cpu=psutil.cpu_percent(), temp=t, ram=psutil.virtual_memory().percent,
                             down=int(down), up=int(up)))


def snapshot():
    with _lock:
        return {'services': list(_states.values()), 'metrics': list(_samples)}


def text():
    lines = ['🩺 Состояние медиасервера']
    for row in snapshot()['services']:
        mark = {True: '🟢', False: '🔴', None: '⚪'}[row['ok']]
        delay = f" · {row['ms']} мс" if row['ms'] is not None else ''
        lines.append(f"{mark} {row['name']} — {row['detail']}{delay}")
        if row['ok'] is not True and row['last_ok']:
            lines.append('    Последний успех: ' + row['last_ok'])
        if row['ok'] is False:
            lines.append('    Проверено: ' + row['at'])
        elif row['last_fail']:
            lines.append('    Сбой: ' + row['last_fail'])
    return '\n'.join(lines)[:3900]


def notify(bot):
    with _lock:
        rows = list(_states.items())
    for name, row in rows:
        if row['ok'] is None:
            continue
        down = not row['ok']
        if _alerts.get(name, False) == down:
            continue
        if down and name not in ('Медиадиск', 'Бэкап', 'RuTracker', 'Вход LostFilm') and _failures[name] < 2:
            continue
        try:
            label = '⚠️ Сбой' if down else '✅ Восстановлено'
            bot.send_message(config.CHAT_ID, f"{label} · {name}\n{row['detail']}\n/health")
        except Exception:
            continue
        _alerts[name] = down
        save_json(_alert_file, _alerts)


def run(bot):
    try:
        _alerts.update(json.loads(_alert_file.read_text('utf8')))
    except (OSError, ValueError):
        pass
    i = 0
    while True:
        try:
            sample()
            if i % 10 == 0:
                check(bot)
            notify(bot)
        except Exception:
            log.exception('Health monitor')
        i += 1
        time.sleep(30)
