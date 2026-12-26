"""Local Plex library, posters and refresh. Never put tokens in URLs."""
import logging
import re
import requests

from core import config

logger = logging.getLogger(__name__)


def _get(path, **params):
    headers = {'Accept': 'application/json'}
    if config.PLEX_TOKEN:
        headers['X-Plex-Token'] = config.PLEX_TOKEN
    r = requests.get(config.PLEX_URL.rstrip('/') + path, params=params, headers=headers,
                     timeout=6, allow_redirects=False)
    if not 200 <= r.status_code < 300:
        raise RuntimeError(f'Plex HTTP {r.status_code}')
    return r


def sections():
    return _get('/library/sections').json()['MediaContainer'].get('Directory', [])


def refresh_libraries() -> int:
    libraries = [s for s in sections() if s.get('key')]
    count = 0
    for sec in libraries:
        try:
            _get(f"/library/sections/{int(sec['key'])}/refresh")
            count += 1
        except Exception as e:
            logger.warning('Plex: ошибка сканирования раздела (%s)', type(e).__name__)
    if count != len(libraries):
        raise RuntimeError(f'Plex принял {count} из {len(libraries)} запросов сканирования')
    logger.info('Plex: refresh triggered for %d libraries', count)
    return count


def refresh_libraries_safe():
    try:
        refresh_libraries()
    except Exception as e:
        logger.warning('Plex refresh skipped: %s', e)


def _item(x):
    return {'id': str(x.get('ratingKey', '')), 'title': x.get('title', ''),
            'original': x.get('originalTitle', ''), 'year': x.get('year'),
            'rating': x.get('audienceRating') or x.get('rating'), 'summary': x.get('summary', ''),
            'thumb': x.get('thumb', ''), 'source': 'Plex'}


def catalog(section, offset=0):
    data = _get(f'/library/sections/{int(section)}/all', **{
        'X-Plex-Container-Start': max(0, offset), 'X-Plex-Container-Size': 36}).json()['MediaContainer']
    return {'items': [_item(x) for x in data.get('Metadata', [])],
            'total': data.get('totalSize', data.get('size', 0))}


def poster(path):
    if not re.fullmatch(r'/library/metadata/\d+/thumb(?:/\d+)?', path):
        raise ValueError('Некорректный постер')
    r = _get('/photo/:/transcode', url=path, width=350, height=525, minSize=1, upscale=1)
    if not r.headers.get('Content-Type', '').startswith(('image/jpeg', 'image/png', 'image/webp')):
        raise ValueError('Нет изображения')
    return r.content, r.headers['Content-Type']


def match(title, year=''):
    """Only flag an exact normalized title match, never a partial search hit."""
    def norm(s):
        return re.sub(r'[^\w]+', ' ', (s or '').casefold()).strip()
    terms = [t.strip() for t in title.split(' / ') if t.strip()]
    if not terms:
        return None
    data = _get('/hubs/search', query=terms[0], limit=12).json()['MediaContainer']
    for hub in data.get('Hub', []):
        for x in hub.get('Metadata', []):
            if x.get('type') not in ('movie', 'show'):
                continue
            if year and str(x.get('year')) != str(year):
                continue
            if any(norm(t) in (norm(x.get('title')), norm(x.get('originalTitle'))) for t in terms):
                return _item(x)
    return None
