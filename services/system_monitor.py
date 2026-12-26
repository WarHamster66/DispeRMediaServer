"""System metrics: CPU, RAM, disk, temperature, network, services, logs."""
import logging
from datetime import datetime
from pathlib import Path
import time
import os
import subprocess

import psutil

from core import config

logger = logging.getLogger(__name__)


def get_uptime() -> str:
    return f"⏱️ Время работы: {subprocess.getoutput('uptime -p')}"


def get_cpu_load() -> str:
    return f"💻 CPU: {psutil.cpu_percent(interval=0.25):.1f}%"


def get_memory_usage() -> str:
    m = psutil.virtual_memory()
    return f"💾 RAM: {m.percent}% ({_fmt(m.used)} / {_fmt(m.total)})"


def get_disk_usage() -> str:
    main = psutil.disk_usage('/')
    ext = psutil.disk_usage(config.DISK_PATH)
    return (
        f"📂 Системный диск: {main.percent}% ({_fmt(main.used)} / {_fmt(main.total)})\n"
        f"📂 Медиадиск: {ext.percent}% ({_fmt(ext.used)} / {_fmt(ext.total)}, "
        f"свободно {_fmt(ext.free)})"
    )


def temperatures():
    try:
        sensors = psutil.sensors_temperatures()
    except (AttributeError, OSError):
        return {}
    values = {}
    packages, cores = [], []
    for chip, rows in sensors.items():
        for row in rows:
            if row.current is None:
                continue
            label = row.label.lower()
            if chip.startswith(('coretemp', 'k10temp', 'zenpower', 'cpu_thermal', 'cpu-thermal')):
                cores.append(row.current)
                if label.startswith(('package', 'tdie', 'tctl')):
                    packages.append(row.current)
            if chip.startswith('nvme') and label == 'composite':
                values['NVMe'] = max(values.get('NVMe', -273), row.current)
            if chip.startswith('drivetemp'):
                values['SATA'] = max(values.get('SATA', -273), row.current)
    if packages or cores:
        values['CPU'] = max(packages or cores)
    return values


def get_cpu_temperature() -> str:
    t = temperatures().get('CPU')
    return f'🌡️ CPU: {t:g} °C' if t is not None else '🌡️ Датчик CPU недоступен'


def _smart_reading(path, now):
    """smartd attrlog uses ID;normalized;raw. Read the last complete ATA record only."""
    with path.open('rb') as f:
        f.seek(max(0, os.fstat(f.fileno()).st_size - 8192))
        line = f.read().decode('ascii', errors='replace').strip().splitlines()[-1]
    fields = [v.strip() for v in line.split(';')]
    when = datetime.strptime(fields[0], '%Y-%m-%d %H:%M:%S')
    if not 0 <= now - when.timestamp() <= 3600:
        return None
    for i in range(1, len(fields)-2, 3):
        if fields[i] == '194':
            temp = int(fields[i+2]) & 255
            if 1 <= temp <= 100:
                return temp, when.strftime('%H:%M')
    return None


def media_temperature():
    """Only trust a recent log for the serial mounted under DISK_PATH. No sudo or disk wakeup."""
    try:
        logdir = Path('/var/lib/smartmontools')
        if not logdir.is_dir():
            return None
        disk = os.path.realpath(config.DISK_PATH)
        devices = [p for p in psutil.disk_partitions()
                   if os.path.commonpath([p.mountpoint, disk]) == p.mountpoint]
        source = max(devices, key=lambda p: len(p.mountpoint)).device
        serial = subprocess.check_output(['lsblk', '-dnro', 'SERIAL', source],
                                         stderr=subprocess.DEVNULL, text=True, timeout=3).strip()
        if not serial or len(serial) < 5:
            return None
        logs = [p for p in logdir.glob('*.ata.csv') if p.name.endswith('-' + serial + '.ata.csv')]
        if len(logs) == 1:
            return _smart_reading(logs[0], time.time())
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None
    return None


def get_hdd_temperature() -> str:
    data = temperatures()
    readout = media_temperature()
    parts = [f'{name}: {data[name]:.0f} °C' for name in ('NVMe', 'SATA') if name in data]
    if readout:
        parts.append(f'Медиадиск: {readout[0]} °C (SMART, {readout[1]})')
    elif 'SATA' not in data:
        parts.append('Медиадиск: нет показаний')
    return '💿 ' + ' · '.join(parts)


def get_wifi_signal() -> str:
    """Состояние сетевого подключения — WiFi или проводное (Ethernet)."""
    iface = subprocess.getoutput("ip route show default 2>/dev/null | awk '{print $5; exit}'").strip()
    if not iface:
        return "🌐 Сеть: нет подключения"

    # WiFi-интерфейс имеет каталог /sys/class/net/<iface>/wireless
    if os.path.isdir(f'/sys/class/net/{iface}/wireless'):
        raw = subprocess.getoutput(
            f"iwconfig {iface} 2>/dev/null | grep -i 'link quality' | awk -F'=' '{{print $2}}'"
        ).strip()
        return f"📶 WiFi ({iface}): {raw}" if raw else f"📶 WiFi: {iface}"

    speed = subprocess.getoutput(f"cat /sys/class/net/{iface}/speed 2>/dev/null").strip()
    state = subprocess.getoutput(f"cat /sys/class/net/{iface}/operstate 2>/dev/null").strip()
    if speed.lstrip('-').isdigit() and int(speed) > 0:
        return f"🔌 Сеть: проводное ({iface}), {speed} Мбит/с"
    return f"🔌 Сеть: {iface} ({state or 'активно'})"


def get_internal_ip() -> str:
    try:
        ip = subprocess.getoutput('hostname -I').split()[0]
        return f"🏠 Внутренний IP: {ip}"
    except Exception as e:
        return f"🏠 Внутренний IP: ошибка ({e})"


def get_external_ip() -> str:
    try:
        import requests
        ip = requests.get('https://api.ipify.org', timeout=10).text
        return f"🌍 Внешний IP: {ip}"
    except Exception as e:
        return f"🌍 Внешний IP: ошибка ({e})"


def get_last_logs(lines: int = 8) -> str:
    """Последние события самого бота (загрузки, ошибки) из его лог-файла."""
    try:
        with open(config.LOG_FILE, encoding='utf-8', errors='replace') as f:
            tail = f.readlines()[-lines:]
        return ''.join(tail).strip() or 'Лог пуст'
    except FileNotFoundError:
        return 'Лог-файл ещё не создан'
    except Exception as e:
        return f'Лог недоступен: {e}'


def get_services_status() -> str:
    """Статус каждой отслеживаемой службы — включая упавшие (их важнее всего видеть)."""
    lines = []
    for svc in config.CUSTOM_SERVICES:
        state = subprocess.run(
            ['systemctl', 'is-active', svc], capture_output=True, text=True,
        ).stdout.strip() or 'unknown'
        if state == 'active':
            icon = '✅'
        elif state in ('activating', 'reloading'):
            icon = '⏳'
        else:
            icon = '❌'
        lines.append(f'{icon} {svc} — {state}')
    return '\n'.join(lines) if lines else 'Нет отслеживаемых служб'


def get_media_stats() -> str:
    """Count files and total size per media category."""
    parts = []
    for folder_name in config.ALLOWED_FOLDERS:
        folder_path = os.path.join(config.SHARED_FOLDER, folder_name)
        if not os.path.isdir(folder_path):
            continue
        count = 0
        total = 0
        for root, dirs, files in os.walk(folder_path):
            dirs[:] = [d for d in dirs if d != '.disper-trash']
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                    count += 1
                except OSError:
                    pass
        parts.append(f"📁 {folder_name}: {count} файлов, {_fmt(total)}")
    return '\n'.join(parts) if parts else 'Нет данных'


def _fmt(b: int) -> str:
    gb = b / 1024 ** 3
    if gb >= 1024:
        return f"{gb / 1024:.1f} ТБ"
    if gb >= 1:
        return f"{gb:.1f} ГБ"
    mb = b / 1024 ** 2
    return f"{mb:.0f} МБ"
