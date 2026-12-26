"""On-demand title card. A local Plex hit takes precedence over optional TMDB."""
import re
import requests

from core import config
from services import plex


def card(title, year=''):
    try:
        hit = plex.match(title, year)
    except Exception:
        hit = None
    if hit:
        return hit
    if not config.TMDB_KEY:
        return None
    params = {'query': title.split(' / ')[0], 'language': 'ru-RU'}
    if year:
        params['year'] = year
    response = requests.get('https://api.themoviedb.org/3/search/movie',
                            params=params, headers={'Authorization': 'Bearer ' + config.TMDB_KEY},
                            timeout=8)
    if response.status_code != 200:
        return None
    rows = response.json().get('results', [])
    if not rows:
        return None
    x = rows[0]
    return dict(title=x.get('title'), year=(x.get('release_date') or '')[:4],
                rating=x.get('vote_average'), summary=x.get('overview'),
                thumb=x.get('poster_path'), source='TMDB')


def cover(item):
    path = item.get('thumb') or ''
    if item['source'] == 'Plex':
        return plex.poster(path)[0] if path else None
    if re.fullmatch(r'/[A-Za-z0-9]+\.jpg', path):
        r = requests.get('https://image.tmdb.org/t/p/w500' + path, timeout=8)
        if r.ok:
            return r.content
