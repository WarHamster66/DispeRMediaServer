"""Backup of config.json and the data/ folder into a local folder on the server.

Used by the weekly scheduler task and the /backup command so settings and
history can be restored after a reinstall. Backups land in config.BACKUP_DIR
(default ~/media-server-backups); only the latest _KEEP archives are kept.
"""
import logging
import os
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

from core import config

logger = logging.getLogger(__name__)

_KEEP = 8  # сколько последних бэкапов хранить


def save_backup() -> Path:
    """Создать zip с config.json и data/ в папке бэкапов. Вернуть путь к файлу."""
    backup_dir = Path(config.BACKUP_DIR)
    backup_dir.mkdir(parents=True, exist_ok=True)

    if backup_dir.resolve().is_relative_to((config.BASE_DIR / 'data').resolve()):
        raise ValueError('Храните архивы вне data')
    if backup_dir == Path.home() / 'media-server-backups':
        backup_dir.chmod(0o700)
        for old in backup_dir.glob('backup_*.zip'):
            if not old.is_symlink() and old.is_file():
                old.chmod(0o600)
    path = backup_dir / f"backup_{datetime.now():%Y%m%d_%H%M%S_%f}.zip"
    fd, tmp = tempfile.mkstemp(dir=backup_dir, suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as stream, zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as z:
            _write(z)
        with zipfile.ZipFile(tmp) as z:
            if z.testzip():
                raise OSError('Ошибка проверки архива')
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    _rotate(backup_dir)
    logger.info(f'Backup saved: {path}')
    return path


def _write(z):
    cfg = config.BASE_DIR / 'config.local.json'
    if not cfg.exists():
        cfg = config.BASE_DIR / 'config.json'
    if cfg.exists():
        z.write(cfg, cfg.name)
    data_dir = config.BASE_DIR / 'data'
    if data_dir.is_dir():
        for f in data_dir.rglob('*'):
            if f.is_file() and not f.is_symlink() and f.suffix != '.tmp':
                z.write(f, str(f.relative_to(config.BASE_DIR)))


def _rotate(backup_dir: Path) -> None:
    """Удалить старые бэкапы, оставив только _KEEP последних."""
    backups = sorted(backup_dir.glob('backup_*.zip'))
    for old in backups[:-_KEEP]:
        try:
            old.unlink()
        except OSError:
            pass
