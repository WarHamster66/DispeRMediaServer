"""Окно обычного Chromium. Запускается только владельцем через SSH, отдельно от бота."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
import signal
import string
import subprocess as sp
import tempfile
import time

from core import config
from core.storage import save_json
from services import rutracker, socks_bridge

ROOT = Path.home() / '.local/state/dispermedia/rt'
PROFILE = Path.home() / 'snap/chromium/common/disper-rutracker'
DOWNLOADS = PROFILE / 'incoming'
VIEW = ROOT / 'view.sock'
REQUEST = ROOT / 'request.json'
IDLE_SECONDS = 30 * 60


def owner(uid):
    return bool(config.ADMIN_IDS and uid == config.ADMIN_IDS[0])


def available():
    return os.name == 'posix' and Path('/usr/share/novnc/vnc.html').is_file() and Path('/snap/bin/chromium').exists()


def request(query='', topic=''):
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    save_json(REQUEST, dict(query=query[:100], topic=topic, ts=time.time()))


def _next_url():
    try:
        job = json.loads(REQUEST.read_text('utf8'))
    except FileNotFoundError:
        return None
    if not 0 <= time.time() - job['ts'] < 300:
        return None
    return rutracker.browser_url(job['query'], topic=job['topic'])


def saved_file(since):
    """Только явный выбор пользователя в специальной папке окна, без чтения профиля."""
    if not DOWNLOADS.is_dir() or DOWNLOADS.is_symlink():
        raise ValueError('Окно ещё не запускалось. Запусти Open-RuTracker.ps1.')
    paths = [p for p in DOWNLOADS.iterdir() if not p.is_symlink() and p.is_file()
             and p.suffix.lower() in ('.torrent', '.html', '.htm') and p.stat().st_ctime >= since]
    if not paths:
        raise ValueError('Скачай .torrent или сохрани страницу результатов через Ctrl+S в папку incoming.')
    path = max(paths, key=lambda p: p.stat().st_ctime_ns)
    if path.stat().st_size > 5 * 1024 * 1024:
        raise ValueError('Файл больше 5 МБ.')
    data = path.read_bytes()
    if path.suffix.lower() == '.torrent':
        if not (data.startswith(b'd') and b'4:info' in data and data.endswith(b'e')):
            raise ValueError('Не удалось прочитать .torrent.')
        return path.name, data
    try:
        page = data.decode('utf-8-sig')
    except UnicodeError:
        page = data.decode('cp1251', errors='replace')
    rows = rutracker._parse_results(page)[:50]
    if not rows:
        raise ValueError('Нет таблицы раздач. Сохрани страницу с результатами поиска.')
    return path.name, rows


def _stop(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=4)
    except sp.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    except ProcessLookupError:
        pass


def _start(stack, cmd, env, waitfile=None):
    child = sp.Popen(cmd, start_new_session=True, env=env, stdin=sp.DEVNULL,
                     stdout=sp.DEVNULL, stderr=sp.DEVNULL)
    stack.callback(_stop, child)
    if waitfile:
        for _ in range(120):
            if child.poll() is not None:
                break
            if waitfile.is_socket():
                return child
            time.sleep(.05)
        raise RuntimeError(f'{cmd[0]} не запустился')
    return child


def _viewer(stack, env, tmp):
    display = next(i for i in range(80, 200) if not Path(f'/tmp/.X11-unix/X{i}').exists()
                   and not Path(f'/tmp/.X{i}-lock').exists())
    auth = tmp / 'Xauthority'
    auth.touch(mode=0o600)
    env.update(XAUTHORITY=str(auth), DISPLAY=f':{display}')
    sp.run(['xauth', '-q'], input=f'add :{display} . {secrets.token_hex(16)}\n', env=env,
           text=True, check=True, timeout=5)
    password = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(8))
    passwd = tmp / 'password'
    passwd.write_bytes(sp.check_output(['tigervncpasswd', '-f'], input=(password + '\n').encode(), timeout=5))
    rfb = tmp / 'desktop.sock'
    xvnc = _start(stack, ['Xtigervnc', f':{display}', '-geometry', '1360x860', '-depth', '24',
                          '-auth', str(auth), '-nolisten', 'tcp', '-localhost', '-rfbport', '-1',
                          '-rfbunixpath', str(rfb), '-SecurityTypes', 'VncAuth', '-rfbauth', str(passwd),
                          '-SendCutText=0', '-AcceptCutText=0', '-NeverShared=1', '-DisconnectClients=0',
                          '-MaxIdleTime', str(IDLE_SECONDS), '-MaxDisconnectionTime', str(IDLE_SECONDS)],
                  env, rfb)
    VIEW.unlink(missing_ok=True)
    stack.callback(VIEW.unlink, missing_ok=True)
    web = _start(stack, ['websockify', '--web=/usr/share/novnc', '--file-only',
                         f'--unix-listen={VIEW}', f'--unix-target={rfb}'], env, VIEW)
    return xvnc, web, password


def _profile():
    PROFILE.mkdir(mode=0o700, parents=True, exist_ok=True)
    DOWNLOADS.mkdir(mode=0o700, exist_ok=True)
    prefs = PROFILE / 'Default/Preferences'
    if not prefs.exists():
        save_json(prefs, {'download': {'default_directory': str(DOWNLOADS), 'prompt_for_download': False},
                          'savefile': {'default_directory': str(DOWNLOADS)},
                          'credentials_enable_service': False, 'profile': {'password_manager_enabled': False}})


def main():
    import fcntl
    if not available() or os.getuid() == 0:
        raise SystemExit('Нужны Chromium snap и noVNC, запуск от обычного пользователя.')
    os.umask(0o077)
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    _profile()
    env = {k: os.environ[k] for k in ('HOME', 'USER', 'PATH', 'LANG', 'XDG_RUNTIME_DIR',
                                      'DBUS_SESSION_BUS_ADDRESS') if k in os.environ}
    parent = os.getppid()
    with ExitStack() as stack:
        lock = stack.enter_context((ROOT / 'window.lock').open('a'))
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('Окно уже открыто в другом SSH-сеансе.')
        # snapd импортирует Xauthority из приватного временного каталога в /tmp.
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(dir='/tmp')))
        xvnc, web, password = _viewer(stack, env, tmp)
        cmd = ['/snap/bin/chromium', '--no-first-run', '--no-default-browser-check',
               '--window-size=1360,860', '--window-position=0,0', f'--user-data-dir={PROFILE}']
        proxy = socks_bridge.browser_proxy()
        if proxy:
            if proxy.get('username'):
                raise SystemExit('Для браузера не поддерживается HTTP-прокси с паролем.')
            cmd.append('--proxy-server=' + proxy['url'])
        seen = REQUEST.stat().st_mtime_ns if REQUEST.exists() else 0
        url = _next_url() or rutracker.browser_url()
        browser = _start(stack, [*cmd, url or 'about:blank'], env)
        print('http://127.0.0.1:8789/vnc.html?resize=scale&autoconnect=1', flush=True)
        print('VNC password:', password, flush=True)
        print('The window closes after 30 minutes without mouse or keyboard activity.', flush=True)
        # Xtigervnc sees real input. A timer from startup would close an active window.
        while os.getppid() == parent:
            if any(p.poll() is not None for p in (browser, xvnc, web)):
                break
            if REQUEST.exists() and REQUEST.stat().st_mtime_ns != seen:
                seen = REQUEST.stat().st_mtime_ns
                url = _next_url()
                if url:
                    sp.run([*cmd, url], env=env, stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL, timeout=12)
            time.sleep(1)


if __name__ == '__main__':
    def _exit(*_):
        raise SystemExit
    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _exit)
    main()
