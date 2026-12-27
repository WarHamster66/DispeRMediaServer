"""Опциональный официальный API Freedomist. Никакой авторизации от имени Telegram-пользователя."""
import base64
from datetime import datetime
import re
from urllib.parse import parse_qs, quote, urlsplit

import requests

from core import config


class IndexErrorResponse(Exception):
    pass


def chat_link(query):
    return 'https://t.me/torrents_2_bot' + ('?text=' + quote(query[:100], safe='') if query else '')


def infohash(link):
    """Только однозначный BitTorrent v1 infohash. Поддерживаем hex и Base32."""
    try:
        parts = urlsplit(link)
        if parts.scheme != 'magnet' or parts.netloc or parts.path:
            return None
        values = parse_qs(parts.query, max_num_fields=100).get('xt', [])
        hashes = set()
        for value in values:
            if value.lower().startswith('urn:btih:'):
                h = value[9:].upper()
                if re.fullmatch('[A-Z2-7]{32}', h):
                    h = base64.b32decode(h).hex().upper()
                if not re.fullmatch('[A-F0-9]{40}', h):
                    return None
                hashes.add(h)
        return next(iter(hashes)) if len(hashes) == 1 else None
    except (ValueError, TypeError):
        return None


def _call(method, path, **kwargs):
    if not config.FREEDOMIST_KEY:
        raise IndexErrorResponse('Ключ Freedomist не настроен.')
    try:
        response = requests.request(method, 'https://download.exfreedomist.com/api/' + path,
                                    headers={'X-API-Key': config.FREEDOMIST_KEY},
                                    proxies={'https': config.PROXY_URL} if config.PROXY_URL else {},
                                    allow_redirects=False, timeout=(6, 15), **kwargs)
        if response.status_code in (401, 403, 429):
            raise IndexErrorResponse('Проверь доступ к API Freedomist и остаток запросов.')
        if response.status_code == 404:
            raise IndexErrorResponse('Ссылка устарела. Повтори /index с названием.')
        if response.status_code != 200:
            raise IndexErrorResponse(f'Freedomist ответил HTTP {response.status_code}.')
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (requests.RequestException, ValueError):
        raise IndexErrorResponse('Нет корректного ответа Freedomist.') from None


def search(query):
    if not 3 <= len(query) <= 100:
        raise IndexErrorResponse('Укажи от 3 до 100 символов после /index.')
    data = _call('POST', 'search', json={'query': query, 'pagesize': 25, 'order_by': 'sd'})
    try:
        rows = []
        for item in data['data'][:25]:
            if not re.fullmatch('[0-9A-F]{12}', item['magnet_key']):
                raise ValueError
            rows.append(dict(title=str(item['title'])[:600], forum=f"[{item['tracker']}] {item['category']}",
                             date=int(datetime.fromisoformat(item['index_date']).timestamp()),
                             size=int(item['size']), seeders=int(item['seeders']), grabs=int(item['downloads']),
                             magnet_key=item['magnet_key']))
        return rows, int(data['total'])
    except (ValueError, TypeError, KeyError, OverflowError, OSError):
        raise IndexErrorResponse('Формат выдачи Freedomist изменился.') from None


def magnet(key):
    if not re.fullmatch('[0-9A-F]{12}', key):
        raise IndexErrorResponse('Неверный идентификатор раздачи.')
    data = _call('GET', 'magnet/' + key)
    link = data.get('magnet_link')
    if not isinstance(link, str) or not infohash(link) or infohash(link) != str(data.get('infohash')).upper():
        raise IndexErrorResponse('Не удалось проверить magnet-ссылку Freedomist.')
    return link
