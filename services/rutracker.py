"""RuTracker: поиск раздач и скачивание .torrent.

  • сайт закрыт проверкой Cloudflare. Раз в долгое время её проходит
    FlareSolverr (настоящий Chrome в Docker), а бот потом ходит обычными
    быстрыми запросами с выданным пропуском (cookie cf_clearance + тот же
    User-Agent). Всё это — в data/rutracker_session.json;
  • поиск и скачивание — только после входа: логин и пароль из .env
    (RUTRACKER_USER / RUTRACKER_PASSWORD), капчу (если сайт попросит) бот
    присылает картинкой — команда /rutracker;
  • в РФ сайт заблокирован — запросы идут через PROXY_URL.

Страницы сайта в windows-1251, и запросы туда — тоже в windows-1251.
"""
import html as htmllib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime
from functools import wraps
from pathlib import Path
from urllib.parse import quote, urlencode, urljoin

import requests

from core import config
from services import flaresolverr

logger = logging.getLogger(__name__)

_ENC = 'cp1251'
_UA = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
       '(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36')
_TIMEOUT = 40
_SESSION_FILE = Path(config.HISTORY_FILE).parent / 'rutracker_session.json'
_LOGIN_TTL = 600
_LOGGED_IN = 'id="logged-in-username"'

_lock = threading.Lock()
_auth_lock = threading.RLock()
_solve_lock = threading.Lock()
_state: dict = {}   # {ua, cookies: [{name, value, domain, path}], name, since, solved_at, sort_seeders}
_login: dict = {}   # начатый вход: {cap_sid, cap_field, ts}


class RuTrackerError(Exception):
    pass


class NeedLogin(RuTrackerError):
    """Нет входа или сессия истекла — нужен /rutracker."""


class BadCaptcha(RuTrackerError):
    pass


class BadCredentials(RuTrackerError):
    pass


# ── state ─────────────────────────────────────────────────────────────────────

def _load() -> None:
    try:
        _state.update(json.loads(_SESSION_FILE.read_text(encoding='utf-8')))
    except Exception:
        pass


def _persist() -> None:
    tmp = _SESSION_FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(_state, ensure_ascii=False, indent=2), encoding='utf-8')
    os.chmod(tmp, 0o600)  # куки входа — почти как пароль
    tmp.replace(_SESSION_FILE)


_load()


def is_configured() -> bool:
    return bool(config.RUTRACKER_USER and config.RUTRACKER_PASSWORD)


def logged_in_as() -> str | None:
    with _lock:
        has_session = any(c['name'] == 'bb_session' for c in _state.get('cookies', []))
        return (_state.get('name') or config.RUTRACKER_USER or '?') if has_session else None


def _serialized(func):
    """Не менять общий аккаунт посреди проверки или восстановления входа."""
    @wraps(func)
    def wrapped(*args, **kwargs):
        with _auth_lock:
            return func(*args, **kwargs)
    return wrapped


@_serialized
def forget_session() -> None:
    """Забыть вход (пропуск Cloudflare оставляем — он к аккаунту не привязан)."""
    with _lock:
        _state['cookies'] = [c for c in _state.get('cookies', []) if c['name'] != 'bb_session']
        _state.pop('name', None)
        _state.pop('retry_after', None)
        _state['revision'] = _state.get('revision', 0) + 1
        _persist()


# ── http ──────────────────────────────────────────────────────────────────────

def _base() -> str:
    url = config.RUTRACKER_URL.strip() or 'https://rutracker.org/'
    return url if url.endswith('/') else url + '/'


def _session() -> requests.Session:
    s = requests.Session()
    with _lock:
        s.revision = _state.get('revision', 0)
        s.clearance_at = _state.get('solved_at')
        s.headers.update({'User-Agent': _state.get('ua') or _UA,
                          'Accept-Language': 'ru-RU,ru;q=0.9,en;q=0.8'})
        for c in _state.get('cookies', []):
            s.cookies.set(c['name'], c['value'], domain=c.get('domain', ''), path=c.get('path', '/'))
    if config.PROXY_URL:
        s.proxies = {'http': config.PROXY_URL, 'https': config.PROXY_URL}
    return s


def _remember_cookies(s: requests.Session) -> None:
    with _lock:
        if s.revision != _state.get('revision', 0) or s.clearance_at != _state.get('solved_at'):
            return
        known = {(c['name'], c.get('domain', '')): c for c in _state.get('cookies', [])}
        for c in s.cookies:
            known[(c.name, c.domain)] = {'name': c.name, 'value': c.value, 'domain': c.domain, 'path': c.path}
        _state['cookies'] = list(known.values())
        _persist()


def _is_challenge(r: requests.Response) -> bool:
    return (r.status_code in (403, 503)
            and (r.headers.get('cf-mitigated') == 'challenge' or b'Just a moment' in r.content[:3000]))


def _solve_challenge(url, previous, progress):
    if progress and _solve_lock.locked():
        progress('⏳ Проверка Cloudflare уже идёт. Жду результат…')
    with _solve_lock:
        if _state.get('solved_at') != previous:
            return  # другой поток уже обновил пропуск
        if time.time() - _state.get('challenge_failed', 0) < 60:
            raise RuTrackerError('Проверка Cloudflare не прошла. Повтори через минуту.')
        for attempt in range(2):
            if progress:
                progress('🔄 Повторяю проверку Cloudflare…' if attempt else
                         '⏳ Прохожу проверку Cloudflare (до 2 минут на попытку)…')
            try:
                sol = flaresolverr.solve(url)
                break
            except flaresolverr.ChallengeTimeout:
                logger.warning('RuTracker: таймаут Cloudflare, попытка %d/2', attempt + 1)
                if attempt:
                    with _lock:
                        _state['challenge_failed'] = time.time()
                    raise RuTrackerError('Cloudflare дважды не ответил вовремя. '
                                         'Повтори запрос позже. Вход не проверен.') from None
        # У браузера своя сессия сайта. Не заменяем ею вход пользователя.
        fresh = [c for c in sol['cookies'] if c['name'].startswith(('cf_', '__cf'))]
        if not any(c['name'] == 'cf_clearance' and c['value'] for c in fresh):
            raise RuTrackerError('Cloudflare не выдал пропуск. Повтори запрос позже.')
        with _lock:
            names = {c['name'] for c in fresh}
            cookies = [c for c in _state.get('cookies', []) if c['name'] not in names]
            cookies += [{'name': c['name'], 'value': c['value'], 'domain': c.get('domain', ''),
                         'path': c.get('path', '/')} for c in fresh]
            _state.update(cookies=cookies, ua=sol['user_agent'] or _state.get('ua') or _UA,
                          solved_at=time.time())
            _persist()
        logger.info('RuTracker: проверка Cloudflare пройдена (FlareSolverr)')
        if progress:
            progress('✅ Проверка Cloudflare пройдена. Продолжаю…')


def _request(method: str, path: str, progress=None, **kw) -> requests.Response:
    """Запрос к сайту: при проверке Cloudflare — пройти её и повторить."""
    url = urljoin(_base(), path)
    kw.setdefault('timeout', _TIMEOUT)
    solved = False
    last = ''
    failures = 0
    while failures < 3:
        s = _session()
        previous = s.clearance_at
        try:
            r = s.request(method, url, **kw)
        except requests.RequestException as e:
            last = e.__class__.__name__
            failures += 1
            if failures < 3:
                time.sleep(3)
            continue
        if _is_challenge(r):
            if solved:
                raise RuTrackerError('Cloudflare не пускает даже после проверки браузером')
            try:
                # браузер умеет только GET — для отправки формы проходим проверку на её странице
                _solve_challenge(url if method == 'GET' else urljoin(_base(), 'forum/login.php'),
                                 previous, progress)
            except flaresolverr.FlareSolverrError as e:
                raise RuTrackerError(str(e)) from None
            solved = True
            continue
        if r.status_code >= 500:
            last = f'HTTP {r.status_code}'
            failures += 1
            if failures < 3:
                time.sleep(3)
            continue
        if r.status_code < 400:
            _remember_cookies(s)
        return r
    if last == 'ProxyError':
        raise RuTrackerError('Нет соединения с прокси. Проверь PROXY_URL.')
    raise RuTrackerError(f'Сайт временно недоступен ({last}). Повтори запрос позже.')


def _page(r: requests.Response) -> str:
    return r.content.decode(_ENC, errors='replace')


def _find(pattern: str, text: str) -> str:
    m = re.search(pattern, text or '', re.S | re.I)
    return m.group(1) if m else ''


def _text(fragment: str) -> str:
    return ' '.join(htmllib.unescape(re.sub(r'<[^>]+>', ' ', fragment or '')).split())


def _input_value(page: str, name: str) -> str:
    tag = _find(rf'(<input[^>]*name="{re.escape(name)}"[^>]*>)', page)
    return htmllib.unescape(_find(r'value="([^"]*)"', tag))


# ── login ─────────────────────────────────────────────────────────────────────

def _captcha_url(page: str) -> str:
    return _find(r'<img[^>]+src="([^"]*/captcha/[^"]+)"', page)


@_serialized
def start_login(progress=None) -> bytes | None:
    """Шаг 1: открыть страницу входа. Вернёт картинку капчи или None (капча не нужна)."""
    if not is_configured():
        raise RuTrackerError('в .env нет RUTRACKER_USER / RUTRACKER_PASSWORD')
    page = _page(_request('GET', 'forum/login.php', progress=progress))
    img = _captcha_url(page)
    pending = {'ts': time.time()}
    image = None
    if img:
        pending.update(cap_sid=_input_value(page, 'cap_sid'),
                       cap_field=_find(r'name="(cap_code_[^"]+)"', page))
        image = _request('GET', urljoin(_base() + 'forum/', htmllib.unescape(img))).content
    with _lock:
        _login.clear()
        _login.update(pending)
    return image


@_serialized
def finish_login(code: str = '', progress=None) -> str:
    """Шаг 2: войти (с кодом капчи, если она была). Вернёт имя на сайте."""
    with _lock:
        pending = dict(_login)
        _login.clear()  # капча одноразовая
    if not pending or time.time() - pending['ts'] > _LOGIN_TTL:
        raise RuTrackerError('вход устарел — начни заново: /rutracker')
    form = {'login_username': config.RUTRACKER_USER, 'login_password': config.RUTRACKER_PASSWORD,
            'login': 'вход'}
    if pending.get('cap_sid') and pending.get('cap_field'):
        form.update({'cap_sid': pending['cap_sid'], pending['cap_field']: code.strip()})
    r = _request('POST', 'forum/login.php', progress=progress, data=urlencode(form, encoding=_ENC),
                 headers={'Content-Type': 'application/x-www-form-urlencoded',
                          'Referer': _base() + 'forum/login.php'})
    page = _page(r)
    if _LOGGED_IN in page:
        name = _text(_find(r'id="logged-in-username"[^>]*>(.*?)</a>', page)) or config.RUTRACKER_USER
        with _lock:
            _state.pop('retry_after', None)
            _state['revision'] = _state.get('revision', 0) + 1
            _state.update(name=name, since=datetime.now().isoformat(timespec='seconds'))
            _persist()
        logger.info(f'RuTracker: вход выполнен ({name})')
        from services.health import observe
        observe('RuTracker', True, 'Вход подтверждён')
        return name

    message = (_text(_find(r'<h4[^>]*warnColor1[^>]*>(.*?)</h4>', page))
               or _text(_find(r'<div[^>]*class="msg-main"[^>]*>(.*?)</div>', page)))
    low = message.lower()
    if 'парол' in low or 'имя пользовател' in low:
        raise BadCredentials(message or 'неверный логин или пароль')
    if _captcha_url(page):
        raise BadCaptcha(message or ('неверный код с картинки' if pending.get('cap_sid')
                                     else 'RuTracker просит ввести код с картинки'))
    raise RuTrackerError(message or 'RuTracker не пустил (неизвестная причина)')


# ── search ────────────────────────────────────────────────────────────────────

def ready():
    return bool(logged_in_as() or (is_configured() and _state.get('retry_after')))


def _renew(progress):
    if _login and time.time() - _login['ts'] < _LOGIN_TTL:
        raise NeedLogin('Заверши начатый вход — /rutracker')
    if not is_configured():
        raise NeedLogin('Нужно войти — /rutracker')
    if _state.get('retry_after', 0) > time.time():
        raise RuTrackerError('Сбой соединения при входе. Повтори поиск через минуту.')
    if progress:
        progress('🔑 Сессия истекла. Вхожу заново…')
    forget_session()
    try:
        if start_login(progress) is not None:
            with _lock:
                _login.clear()
            raise BadCaptcha()
        finish_login(progress=progress)
    except BadCaptcha:
        forget_session()
        raise NeedLogin('Нужна капча. Отправь /rutracker и введи код с картинки.') from None
    except BadCredentials:
        forget_session()
        raise NeedLogin('Проверь логин и пароль через /rutracker') from None
    except RuTrackerError:
        with _lock:
            _state['retry_after'] = time.time() + 60
            _persist()
        raise RuTrackerError('Вход не завершён. Повтори поиск через минуту или открой /rutracker.') from None
    if progress:
        progress('✅ Вход восстановлен. Повторяю запрос…')


def _authenticated_get(path, progress=None, *, torrent=False, **kwargs):
    from services.health import observe
    try:
        result = _read_account(path, progress, torrent, kwargs)
    except NeedLogin:
        observe('RuTracker', False, 'Требуется вход /rutracker')
        raise
    except RuTrackerError as e:
        observe('RuTracker', False, 'Проверка Cloudflare' if 'Cloudflare' in str(e) else 'Ошибка запроса')
        raise
    observe('RuTracker', True, 'Вход подтверждён')
    return result


def _read_account(path, progress, torrent, kwargs):
    renewed = False
    if not logged_in_as():
        with _auth_lock:
            if not logged_in_as():
                if not ready():
                    raise NeedLogin('Нужно войти — /rutracker')
                _renew(progress)
                renewed = True
    while True:
        revision = _state.get('revision', 0)
        r = _request('GET', path, progress=progress, **kwargs)
        if r.status_code != 200:
            raise RuTrackerError(f'Сайт вернул HTTP {r.status_code}. Вход не проверен.')
        if torrent and r.content.startswith(b'd'):
            return r
        page = _page(r)
        if _LOGGED_IN in page:
            return r
        if ('/login.php' not in r.url.split('?')[0]
                and not re.search(r"""name=["']login_username["']""", page)):
            raise RuTrackerError('Не удалось проверить вход. Повтори запрос позже.')
        with _auth_lock:
            if renewed:
                if revision == _state.get('revision', 0):
                    forget_session()
                raise NeedLogin('Сессия истекла. Войди через /rutracker')
            if revision == _state.get('revision', 0):
                _renew(progress)
            elif not logged_in_as():
                raise NeedLogin('Проверь вход — /rutracker')
            renewed = True


def verify_login(progress=None) -> str:
    page = _page(_authenticated_get('forum/tracker.php', progress))
    return _text(_find(r'id="logged-in-username"[^>]*>(.*?)</a>', page)) or logged_in_as()


def search(query: str, progress=None) -> list[dict]:
    """Раздачи по запросу, сначала — где больше раздающих (до 50 шт.)."""
    words = ' '.join(re.sub(r'[^0-9A-Za-zА-Яа-яЁё]+', ' ', query).split())
    if not words:
        return []
    sort = _state.get('sort_seeders', '10')
    page = _page(_authenticated_get(
        f"forum/tracker.php?nm={quote(words, encoding=_ENC)}&o={sort}&s=2", progress))
    _check_sort_param(page, sort)
    results = _parse_results(page)
    if not results and 'tor-tbl' in page and 'tCenter' in page and 'Не найдено' not in page:
        logger.warning(f'RuTracker: таблица есть, но разобрать не вышло: {_text(page)[:300]!r}')
    results.sort(key=lambda x: (x['seeders'], x['grabs']), reverse=True)
    return results


def _check_sort_param(page: str, used: str) -> None:
    """Номер сортировки «по сидам» берём из формы на самой странице поиска."""
    value = _find(r'<option[^>]*value="(\d+)"[^>]*>\s*Сиды', page)
    if value and value != used:
        logger.info(f'RuTracker: сортировка по сидам — o={value}')
        with _lock:
            _state['sort_seeders'] = value
            _persist()


def _int(text: str) -> int:
    digits = re.sub(r'\D', '', text or '')
    return int(digits) if digits else 0


def _parse_results(page: str) -> list[dict]:
    body = _find(r'id="tor-tbl".*?<tbody[^>]*>(.*?)</tbody>', page)
    out = []
    for row in re.findall(r'<tr[^>]*>(.*?)</tr>', body, re.S):
        topic = _find(r'viewtopic\.php\?t=(\d+)', row)
        if not topic or 'tr-dl' not in row:
            continue  # пустая строка или раздача ещё на проверке — скачать нельзя
        size_td = _find(r'(<td[^>]*tor-size[^>]*>)', row)
        stamps = re.findall(r'<td[^>]*data-ts_text="(\d{9,11})"', row)
        out.append({
            'id': topic,
            'title': _text(_find(r'<a[^>]*\btLink\b[^>]*>(.*?)</a>', row)),
            'forum': _text(_find(r'f-name[^>]*>\s*<a[^>]*>(.*?)</a>', row)),
            'size': _int(_find(r'data-ts_text="(\d+)"', size_td)),
            'seeders': _int(_find(r'class="seedmed"[^>]*>(.*?)<', row)),
            'leechers': _int(_find(r'leechmed[^>]*>(?:\s*<b>)?\s*(\d+)', row)),
            'grabs': _int(_find(r'number-format[^>]*>([^<]*)<', row)),
            'date': int(stamps[-1]) if stamps else 0,
        })
    return out


# ── download ──────────────────────────────────────────────────────────────────

def download(topic_id: str) -> bytes:
    """.torrent раздачи (нужен вход)."""
    r = _authenticated_get(f'forum/dl.php?t={topic_id}', torrent=True,
                           headers={'Referer': f'{_base()}forum/viewtopic.php?t={topic_id}'})
    if r.content.startswith(b'd'):
        return r.content
    raise RuTrackerError('вместо .torrent-файла пришло что-то другое')


def magnet(topic_id: str) -> str:
    """Magnet-ссылка со страницы раздачи — запасной путь, если .torrent не скачался."""
    link = _find(r'href="(magnet:\?xt=urn:btih:[^"]+)"', _page(_request('GET', f'forum/viewtopic.php?t={topic_id}')))
    if not link:
        raise RuTrackerError('на странице раздачи нет magnet-ссылки')
    return htmllib.unescape(link)


# ── title → качество ──────────────────────────────────────────────────────────

_SOURCES = (  # от лучшего к худшему; первое совпадение
    (r'remux', 'Remux'), (r'blu-?ray\s*(?:disc|cee)?\b(?!rip)', 'Blu-ray'),
    (r'bd-?rip', 'BDRip'), (r'web-?dl(?!rip)', 'WEB-DL'), (r'web-?dlrip', 'WEB-DLRip'),
    (r'web-?rip', 'WEBRip'), (r'hdrip', 'HDRip'), (r'hdtv-?rip', 'HDTVRip'), (r'hdtv', 'HDTV'),
    (r'dvd-?rip', 'DVDRip'), (r'dvd\s*-?\s*[59]\b', 'DVD'), (r'sat-?rip', 'SATRip'), (r'tv-?rip', 'TVRip'),
    (r'\b(?:cam-?rip|ts|telesync|tc)\b', 'экранка'),
)
_AUDIO = ((r'\bdub\b|дубляж', 'дубляж'), (r'\bmvo\b|многоголос', 'многоголосый'),
          (r'\bdvo\b|двухголос', 'двухголосый'), (r'\bavo\b|авторск', 'авторский'),
          (r'\bvo\b|одноголос', 'одноголосый'))


def describe(title: str) -> dict:
    """Разобрать название раздачи: имя, год, разрешение, источник, HDR, перевод, сезон."""
    t = title or ''
    name = re.split(r'\s+[\(\[]', t, maxsplit=1)[0]
    # «Бункер / Silo / Сезон: 2 / Серии: 1-10 из 10» — сезон покажем отдельной строкой
    name = re.split(r'\s*/\s*(?:сезон|серии|выпуски)\b', name, maxsplit=1, flags=re.I)[0].strip()
    tags = ' '.join(re.findall(r'\[([^\]]*)\]', t))
    year = _find(r'\b((?:19|20)\d{2})\b', tags) or _find(r'\b((?:19|20)\d{2})\b', t)
    low = t.lower()
    if re.search(r'2160p|\b4k\b|\buhd\b', low):
        res = '4K'
    elif re.search(r'1080[pi]', low):
        res = '1080p'
    elif '720p' in low:
        res = '720p'
    else:
        res = ''
    source = next((label for pattern, label in _SOURCES if re.search(pattern, low)), '')
    if not res and source in ('DVDRip', 'DVD', 'SATRip', 'TVRip', 'экранка'):
        res = 'SD'
    hdr = ('Dolby Vision' if re.search(r'dolby\s*vision|\bdv\b', low)
           else 'HDR' if re.search(r'\bhdr(?:10\+?)?\b', low) else '')  # HDRip — не HDR
    audio = next((label for pattern, label in _AUDIO if re.search(pattern, low)), '')
    season = _find(r'сезон[:\s]*(\d+(?:\s*-\s*\d+)?)', t)
    episodes = _find(r'серии[:\s]*(\d+(?:\s*-\s*\d+)?(?:\s*из\s*\d+)?)', t)
    return {'name': name or t, 'year': year, 'res': res, 'source': source, 'hdr': hdr,
            'audio': audio, 'season': season, 'episodes': episodes}


def speed(seeders: int) -> str:
    """Насколько быстро скачается — по числу раздающих."""
    if seeders >= 100:
        return '⚡⚡⚡ очень быстро'
    if seeders >= 20:
        return '⚡⚡ быстро'
    if seeders >= 5:
        return '⚡ нормально'
    if seeders >= 1:
        return '🐢 медленно'
    return '⛔ нет раздающих'
