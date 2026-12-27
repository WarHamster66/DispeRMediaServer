"""Media Server Bot — entry point."""
import logging

# ── logging must be configured before any other imports ──────────────────────
from core import config  # also loads .env

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s  %(name)-28s  %(levelname)s  %(message)s',
    handlers=[
        logging.FileHandler(config.LOG_FILE, encoding='utf-8'),
        logging.StreamHandler(),
    ],
)
logging.getLogger('urllib3').setLevel(logging.WARNING)
logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)

# Приглушаем спам от временных сетевых сбоев (прокси/Telegram)
from core.logfilter import TransientNetworkFilter, redact_handlers

_noise_filter = TransientNetworkFilter(min_interval=60)
for _name in ('TeleBot', 'urllib3', 'urllib3.connectionpool'):
    logging.getLogger(_name).addFilter(_noise_filter)
for _h in logging.getLogger().handlers:
    _h.addFilter(_noise_filter)
redact_handlers('')  # токен бота не должен попадать в лог

logger = logging.getLogger(__name__)

# ── bot setup ─────────────────────────────────────────────────────────────────
import telebot
from telebot import apihelper

redact_handlers('TeleBot')  # у telebot свой вывод в stderr — он появляется при импорте

if config.PROXY_URL:
    apihelper.proxy = {'https': config.PROXY_URL}
    logger.info(f'Using proxy: {config.PROXY_URL.split("@")[-1]}')

bot = telebot.TeleBot(config.TOKEN, parse_mode=None)

# Обновление меню команд — это сетевой запрос. Если сеть/прокси недоступны,
# он НЕ должен ронять бота при старте (иначе systemd крутит краш-луп рестартов).
try:
    bot.set_my_commands([
        telebot.types.BotCommand('/find', 'Найти фильм или сериал'),
        telebot.types.BotCommand('/rutracker', 'Аккаунт и вход на RuTracker'),
        telebot.types.BotCommand('/follow', 'Подписаться на сериал (LostFilm)'),
        telebot.types.BotCommand('/series', 'Мои подписки на сериалы'),
        telebot.types.BotCommand('/lostfilm', 'Аккаунт и вход на LostFilm'),
        telebot.types.BotCommand('/torrent', 'Добавить торрент или magnet-ссылку'),
        telebot.types.BotCommand('/torrents', 'Активные загрузки'),
        telebot.types.BotCommand('/pause', 'Пауза торрента'),
        telebot.types.BotCommand('/resume', 'Возобновить торрент'),
        telebot.types.BotCommand('/health', 'Состояние сервисов'),
        telebot.types.BotCommand('/index', 'Поиск через Freedomist'),
        telebot.types.BotCommand('/rtbrowser', 'Ручной поиск на сервере через SSH'),
        telebot.types.BotCommand('/trash', 'Восстановить из корзины'),
        telebot.types.BotCommand('/panel', 'Панель администратора'),
        telebot.types.BotCommand('/calendar', 'График выхода серий'),
        telebot.types.BotCommand('/gaps', 'Проверить пропущенные серии'),
        telebot.types.BotCommand('/report', 'Отчёт о сервере'),
        telebot.types.BotCommand('/configure', 'Настроить отчёт'),
        telebot.types.BotCommand('/media', 'Статистика медиатеки'),
        telebot.types.BotCommand('/history', 'История загрузок'),
        telebot.types.BotCommand('/dir', 'Файловый менеджер'),
        telebot.types.BotCommand('/help', 'Все команды'),
    ])
except Exception as e:
    logger.warning(f'Could not set command menu (нет сети?), продолжаю: {e}')

# ── register handlers ─────────────────────────────────────────────────────────
from handlers import credentials, dashboard, files, history, reports, rt_window, rutracker, search, series, system, torrent

credentials.register(bot)
torrent.register(bot)
reports.register(bot)
files.register(bot)
dashboard.register(bot)
system.register(bot)
history.register(bot)
series.register(bot)
rutracker.register(bot)
rt_window.register(bot)
# Поиск — последним: он ловит любой обычный текст в личке, поэтому все
# остальные обработчики (magnet-ссылки, команды) должны сработать раньше.
search.register(bot)

# ── background tasks ──────────────────────────────────────────────────────────
from scheduler.tasks import start_background_tasks

start_background_tasks(bot)
series.start_login_reminder(bot)
rutracker.start_login_reminder(bot)

# ── run ───────────────────────────────────────────────────────────────────────
logger.info('Bot started. Polling…')
try:
    bot.infinity_polling(timeout=60, long_polling_timeout=60, logger_level=logging.WARNING)
except KeyboardInterrupt:
    logger.info('Stopped by user')
except Exception as e:
    logger.critical(f'Fatal error: {e}', exc_info=True)
finally:
    logger.info('Bot stopped')
