"""Health, trash and one-time dashboard login."""
from datetime import datetime
import logging
import threading
from telebot.types import InlineKeyboardButton as Button, InlineKeyboardMarkup as Keyboard

from core.audit import audit
from core.auth import is_authorized, is_admin
from services import health, trash


def register(bot):
    bot.message_handler(commands=['health', 'trash', 'panel'])(lambda m: _command(bot, m))
    bot.callback_query_handler(func=lambda c: c.data.startswith('dash:'))(lambda c: _callback(bot, c))


def _command(bot, message):
    uid, chat = message.from_user.id, message.chat.id
    if not is_authorized(uid):
        return
    cmd = message.text.split()[0].split('@')[0]
    if cmd == '/panel':
        if message.chat.type != 'private' or not is_admin(uid):
            bot.reply_to(message, 'Вход доступен администратору в личном чате.')
            return
        try:
            from services import panel
            url = panel.start(bot)
            code = panel.issue(uid)
        except Exception:
            logging.exception('Panel startup failed')
            bot.reply_to(message, 'Не удалось запустить панель. Проверь зависимости, адрес и порт.')
            return
        audit(uid, 'PANEL_ISSUE')
        note = ('\nДля другого компьютера нужен туннель SSH (см. README).'
                if '127.0.0.1' in url else '')
        bot.send_message(chat, f'Панель администратора\n{url}\nОдноразовый код на 3 минуты\n'
                              f'<code>{code}</code>\nНе передавай код другим.{note}',
                         parse_mode='HTML', disable_web_page_preview=True, protect_content=True)
    elif cmd == '/trash':
        _bin(bot, chat)
    else:
        status = bot.reply_to(message, 'Проверяю медиасервер…')
        _refresh(bot, chat, status.message_id)


def _refresh(bot, chat, mid):
    def run():
        health.check(bot, interactive=True)
        kb = Keyboard()
        kb.row(Button('Обновить', callback_data='dash:health'))
        if is_admin(chat):
            kb.add(Button('Журнал', callback_data='dash:logs'))
        try:
            bot.edit_message_text(health.text(), chat, mid, reply_markup=kb)
        except Exception as e:
            if 'message is not modified' not in str(e):
                logging.warning('Health display: %s', e)
    threading.Thread(target=run, daemon=True).start()


def _bin(bot, chat, page=0, mid=None):
    rows = trash.entries()
    page = max(0, min(page, (len(rows)-1)//8))
    kb = Keyboard()
    for row in rows[page*8:page*8+8]:
        date = datetime.fromtimestamp(row['until']).strftime('%d.%m %H:%M')
        kb.add(Button(f"↩ {row['name'][:36]} · до {date}", callback_data='dash:restore:' + row['id']))
    if page:
        kb.add(Button('Назад', callback_data=f'dash:bin:{page-1}'))
    if len(rows) > (page+1)*8:
        kb.add(Button('Дальше', callback_data=f'dash:bin:{page+1}'))
    title = f'Корзина · {len(rows)}\nНажми для восстановления. Срок хранения — 7 дней.'
    if mid:
        bot.edit_message_text(title, chat, mid, reply_markup=kb if rows else None)
    else:
        bot.send_message(chat, title, reply_markup=kb if rows else None)


def _callback(bot, call):
    if not is_authorized(call.from_user.id):
        bot.answer_callback_query(call.id, 'Нет доступа')
        return
    _, action, *args = call.data.split(':')
    chat, mid = call.message.chat.id, call.message.message_id
    if action == 'restore':
        try:
            name = trash.restore(args[0])
            audit(call.from_user, 'RESTORE', name)
        except (ValueError, OSError):
            bot.answer_callback_query(call.id, 'Не удалось восстановить. Проверь диск и имя файла.', show_alert=True)
            return
        bot.answer_callback_query(call.id, 'Восстановлено')
        _bin(bot, chat, 0, mid)
        return
    bot.answer_callback_query(call.id)
    if action == 'bin':
        _bin(bot, chat, int(args[0]), mid)
    elif action == 'health':
        _refresh(bot, chat, mid)
    elif action == 'logs' and is_admin(call.from_user.id) and call.message.chat.type == 'private':
        from services.system_monitor import get_last_logs
        from core.logfilter import redact
        bot.send_message(chat, redact(get_last_logs())[-3700:] or 'Пока нет записей.')
