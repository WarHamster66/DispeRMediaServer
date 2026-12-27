"""Только основной администратор в личном чате. Сам браузер запускается через SSH."""
import secrets
import threading
import time

from telebot.types import InlineKeyboardButton as Button, InlineKeyboardMarkup as Keyboard

from handlers import torrent
from services import rt_window as window

_jobs = {}
_lock = threading.Lock()
_BUTTON_TTL = 2 * 3600


def _job(query, topic):
    now = time.time()
    key = secrets.token_hex(8)
    with _lock:
        for old in list(_jobs):
            if now - _jobs[old][2] > _BUTTON_TTL:
                _jobs.pop(old)
        _jobs[key] = (query, topic, now)
    return key


def button(kb, query='', topic=''):
    if window.available():
        kb.add(Button('🖥 Открыть на сервере · SSH', callback_data='win:open_' + _job(query, topic)))


def register(bot):
    bot.message_handler(commands=['rtbrowser'])(lambda m: _command(bot, m))
    bot.callback_query_handler(func=lambda c: c.data.startswith('win:'))(lambda c: _callback(bot, c))


def _allowed(message, user):
    return message.chat.type == 'private' and message.chat.id == user.id and window.owner(user.id)


def _command(bot, message):
    if not _allowed(message, message.from_user):
        bot.reply_to(message, 'Окно доступно основному администратору в личном чате.')
        return
    submit(bot, message.chat.id, ' '.join(message.text.split()[1:])[:100])


def submit(bot, chat, query='', topic=''):
    if not window.owner(chat) or not window.available():
        bot.send_message(chat, 'Нужны права основного администратора, Chromium и noVNC на сервере.')
        return
    key = _job(query, topic)
    try:
        window.request(query, topic)
    except OSError:
        bot.send_message(chat, 'Не удалось сохранить запрос для браузера.')
        return
    kb = Keyboard()
    kb.row(Button('📥 Забрать результат', callback_data='win:get_' + key))
    kb.row(Button('↪️ Открыть повторно', callback_data='win:open_' + _job(query, topic)))
    text = ('🖥 RuTracker · ручной режим\n'
            'На компьютере запусти Open-RuTracker.cmd, открой адрес из окна терминала и введи код оттуда. '
            'Если окно уже открыто, запрос появится в новой вкладке.\n\n'
            'Пройди проверку или войди на самом сайте. Если запрос потерялся, нажми «Открыть повторно».\n'
            'Скачай .torrent или сохрани таблицу раздач через Ctrl+S («только HTML») в папку incoming. '
            'Нажми «Забрать результат» для последнего файла.\n\n'
            'Запрос ждёт запуска окна 5 минут. Окно закроется через 30 минут бездействия. '
            'Кнопки действуют 2 часа.')
    bot.send_message(chat, text, reply_markup=kb)


def _callback(bot, call):
    if not _allowed(call.message, call.from_user):
        bot.answer_callback_query(call.id, 'Только для основного администратора в личном чате')
        return
    op, _, token = call.data[4:].partition('_')
    with _lock:
        job = _jobs.get(token)
    if not job or time.time() - job[2] > _BUTTON_TTL or op not in ('open', 'get'):
        bot.answer_callback_query(call.id, 'Запрос устарел. Повтори /rtbrowser')
        return
    query, topic, since = job
    chat = call.message.chat.id
    if op == 'open':
        bot.answer_callback_query(call.id)
        submit(bot, chat, query, topic)
        return
    try:
        filename, result = window.saved_file(since)
    except (ValueError, OSError) as exc:
        text = str(exc) if isinstance(exc, ValueError) else 'Не удалось открыть файл'
        bot.answer_callback_query(call.id, text[:190], show_alert=True)
        return
    bot.answer_callback_query(call.id)
    if isinstance(result, bytes):
        with _lock:
            if not _jobs.pop(token, None):
                return
        torrent.offer_torrent_bytes(bot, chat, call.from_user, result, reply_to=call.message.message_id)
        return
    from handlers import rutracker as ui
    for row in result:
        row['manual'] = True
    key = ui.add_results(query or 'Поиск в браузере', result,
                         note='Выбери номер, чтобы открыть раздачу в окне сервера.')
    status = bot.send_message(chat, f'Читаю {filename[:100]}…')
    ui.show_page(bot, chat, status.message_id, key, 0)
