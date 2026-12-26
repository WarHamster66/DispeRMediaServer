"""Ввод логина и пароля от сайта прямо в боте (LostFilm, RuTracker).

Только в личке; сообщение с паролем бот сразу удаляет. Значения пишутся
в .env и сразу применяются — без перезапуска. Права (только админ)
проверяет вызывающий.
"""
import logging
from telebot.types import ForceReply
from typing import Callable

from core import config, envfile, steps

logger = logging.getLogger(__name__)


def ask(bot, chat_id: int, chat_type: str, user_id: int, *, site: str, login_prompt: str,
        keys: tuple[str, str], on_saved: Callable, check: Callable[[str], str | None] = lambda s: None,
        comment: str = '') -> None:
    """Спросить логин, потом пароль, сохранить в .env под keys = (KEY_LOGIN, KEY_PASSWORD).

    check(login) → текст ошибки или None. on_saved(message, login, changed, note)
    вызывается после сохранения: changed — сменился ли логин, note — предупреждение
    (например, что сообщение с паролем не удалось удалить).
    """
    if chat_type != 'private':
        bot.send_message(chat_id, f'🔒 Логин и пароль {site} пришли мне в личные сообщения: '
                                  'открой чат с ботом и повтори команду.')
        return
    msg = bot.send_message(chat_id, f'{login_prompt}\nСохраню в .env на сервере. '
                                    'Передумал — отправь любую команду.')
    bot.clear_step_handler_by_chat_id(chat_id)  # не копим ожидания от прошлых шагов
    flow = dict(site=site, keys=keys, on_saved=on_saved, check=check, comment=comment, user_id=user_id)
    _wait_login(bot, msg, flow)


def _expired(bot, message):
    try:
        bot.delete_message(message.chat.id, message.message_id)
        note = ''
    except Exception:
        note = ' Удали сообщение вручную.'
    bot.send_message(message.chat.id, 'Ввод данных истёк. Начни вход заново.' + note)


def _wait_login(bot, msg, flow):
    steps.wait_reply(bot, msg, lambda m: _login(bot, m, flow), on_expire=lambda m: _expired(bot, m))


def _secret_reply(m):
    parent = getattr(m, 'reply_to_message', None)
    return bool(m.chat.type == 'private' and parent and getattr(parent.from_user, 'is_bot', False)
                and (parent.text or '').startswith('🔑 Теперь пароль от '))


def register(bot):
    # Ответ на старый ForceReply даже после перезапуска не должен попасть в поиск.
    bot.message_handler(func=_secret_reply, content_types=['text'])(lambda m: _expired(bot, m))


def _login(bot, message, flow: dict) -> None:
    text = (message.text or '').strip()
    if text.startswith('/'):
        bot.process_new_messages([message])  # прислали команду — выполнить её
        return
    if message.from_user.id != flow['user_id']:
        return
    error = flow['check'](text) if text else 'Пусто — пришли ещё раз:'
    if error:
        msg = bot.reply_to(message, error)
        _wait_login(bot, msg, flow)
        return
    msg = bot.reply_to(message, f"🔑 Теперь пароль от {flow['site']}.\n"
                                'Ответь на это сообщение в течение 5 минут. Ответ удалю.',
                       reply_markup=ForceReply(selective=True))

    def receive(m):
        if getattr(getattr(m, 'reply_to_message', None), 'message_id', None) != msg.message_id:
            if (m.text or '').startswith('/'):
                bot.process_new_messages([m])
            else:
                _expired(bot, m)
            return
        _password(bot, m, flow, text)

    steps.wait_reply(bot, msg, receive, on_expire=lambda m: _expired(bot, m))


def _password(bot, message, flow: dict, login: str) -> None:
    password = (message.text or '').strip()
    if message.from_user.id != flow['user_id']:
        return
    chat_id = message.chat.id
    try:
        bot.delete_message(chat_id, message.message_id)  # пароль не должен висеть в чате
        note = ''
    except Exception:
        note = '\n⚠️ Не смог удалить сообщение с паролем — удали его сам.'
    if not password:
        bot.send_message(chat_id, 'Пароль пустой — начни заново.')
        return
    key_login, key_password = flow['keys']
    try:
        envfile.set_values(config.BASE_DIR / '.env', {key_login: login, key_password: password},
                           comment=flow['comment'])
    except Exception as e:
        logger.error(f"Could not save {flow['site']} account to .env: {e}")
        bot.send_message(chat_id, f'⚠️ Не смог записать .env: {e}')
        return
    changed = login.lower() != (getattr(config, key_login, '') or '').lower()
    setattr(config, key_login, login)
    setattr(config, key_password, password)
    flow['on_saved'](message, login, changed, note)
