"""Seven-day recycle bin. Data stays on its filesystem, receipts stay outside the share."""
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import threading
import time

from core import config
from core.storage import save_json
from file_manager import is_allowed, is_inside_share
from services.health import check_target

DAYS = 7
BIN = '.disper-trash'
INDEX = config.DATA / 'trash'
_lock = threading.RLock()


def _paths(path):
    root = Path(config.SHARED_FOLDER).resolve()
    src = Path(path).absolute()
    rel = src.relative_to(root)
    if (not rel.parts or '..' in rel.parts or BIN in rel.parts or not is_inside_share(src)
            or not is_allowed(src) or src.is_symlink() or src.resolve() != src
            or os.path.ismount(src) or (len(rel.parts) == 1 and
            rel.name in set(config.PROTECTED_FOLDERS) | set(config.ALLOWED_FOLDERS))):
        raise ValueError('Защищённый или недопустимый путь')
    base = root / rel.parts[0] if len(rel.parts) > 1 else root
    check_target(base)
    folder = base / BIN
    if folder.is_symlink() or folder.resolve() != folder:
        raise ValueError('Неверный каталог корзины')
    return src, folder


def _check_tree(path):
    if path.is_dir():
        def fail(exc):
            raise exc
        for parent, dirs, _ in os.walk(path, onerror=fail):
            if any(os.path.ismount(os.path.join(parent, d)) for d in dirs):
                raise ValueError('Внутри обнаружена точка монтирования')


def put(path):
    with _lock:
        src, folder = _paths(path)
        _check_tree(src)
        info = src.stat()
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.stat().st_dev != info.st_dev:
            raise ValueError('Корзина находится на другом диске')
        key = secrets.token_hex(16)
        entry = dict(id=key, path=str(src), name=src.name, until=time.time()+DAYS*86400,
                     inode=info.st_ino)
        receipt = INDEX / (key + '.json')
        save_json(receipt, entry)
        try:
            src.rename(folder / key)
        except Exception:
            receipt.unlink(missing_ok=True)
            raise
        return entry


def entries():
    items = []
    with _lock:
        for f in INDEX.glob('*.json'):
            try:
                item = json.loads(f.read_text('utf8'))
                if f.stem == item['id']:
                    items.append(item)
            except (OSError, ValueError, KeyError):
                continue
    return sorted(items, key=lambda x: x['until'], reverse=True)


def _take(key, *, expire=False):
    if not re.fullmatch('[a-f0-9]{32}', key):
        raise ValueError('Неверная запись')
    with _lock:
        receipt = INDEX / (key + '.json')
        item = json.loads(receipt.read_text('utf8'))
        dest, folder = _paths(item['path'])
        obj = folder / key
        if obj.is_symlink() or obj.stat().st_ino != item['inode'] or os.path.ismount(obj):
            raise ValueError('Объект изменился')
        if expire:
            if time.time() < item['until']:
                return
            _check_tree(obj)
            if obj.is_dir():
                shutil.rmtree(obj)
            else:
                obj.unlink()
        else:
            if os.path.lexists(dest):
                raise ValueError('Имя уже занято. Переименуй существующий файл.')
            dest.parent.mkdir(parents=True, exist_ok=True)
            obj.rename(dest)
        receipt.unlink()
        return item['name']


def restore(key):
    return _take(key)


def cleanup():
    for item in entries():
        if item['until'] <= time.time():
            try:
                _take(item['id'], expire=True)
            except (OSError, ValueError):
                import logging
                logging.getLogger(__name__).warning('Очистка корзины отложена: %s', item['id'])
