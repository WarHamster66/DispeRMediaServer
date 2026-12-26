"""File operations — rename, move, create folders (replaces disperDIR3).

Fixes:
  - Uses shutil.move instead of os.rename (works across filesystems).
  - Move destination is browsed page-by-page instead of os.walk (avoids huge keyboards).
  - Input is validated to prevent path traversal.
"""
import logging
import os
import shutil

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from core import config, steps
from file_manager import (id_to_path, is_allowed, is_inside_share, is_valid_name,
                          listdir_allowed, nav_buttons, page_of, path_to_id)

logger = logging.getLogger(__name__)

_PREFIX = 'fileops'

# Per-user interaction state: {user_id: {'action': str, 'path': str, 'msg_id': int}}
_state: dict[int, dict] = {}


def register(bot) -> None:
    bot.callback_query_handler(func=lambda c: c.data.startswith(f'{_PREFIX}:'))(
        lambda c: _handle(bot, c)
    )


def send_root(bot, chat_id: int) -> None:
    bot.send_message(chat_id, 'Выберите действие:', reply_markup=_action_keyboard(config.SHARED_FOLDER))


# ── keyboards ─────────────────────────────────────────────────────────────────

def _action_keyboard(path: str) -> InlineKeyboardMarkup:
    uid = path_to_id(path)
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton('📁 Создать папку', callback_data=f'{_PREFIX}:create_{uid}'))
    kb.add(InlineKeyboardButton('✏️ Переименовать файл', callback_data=f'{_PREFIX}:rename_file_{uid}'))
    kb.add(InlineKeyboardButton('📂 Переименовать папку', callback_data=f'{_PREFIX}:rename_folder_{uid}'))
    kb.add(InlineKeyboardButton('🚚 Переместить', callback_data=f'{_PREFIX}:move_src_{uid}'))
    kb.add(InlineKeyboardButton('❌ Отмена', callback_data=f'{_PREFIX}:close'))
    return kb


# Режимы обзора папок — для кнопок листания: fileops:pg_<режим>_<uid>_<страница>
_MODES = {'f': 'pick_file', 'd': 'pick_folder', 'm': 'move_item'}


def _keyboard_for(mode: str, path: str, page: int = 0) -> InlineKeyboardMarkup:
    if mode == 't':
        return _browse_dest_keyboard(path, page)
    extra = _move_folder_button(path) if mode == 'm' else None
    return _browse_keyboard(path, f'{_PREFIX}:{_MODES[mode]}', extra, page=page, mode=mode)


def _browse_keyboard(path: str, callback_prefix: str, extra_btn: InlineKeyboardButton | None = None,
                     page: int = 0, mode: str = '') -> InlineKeyboardMarkup:
    """Generic directory-listing keyboard. callback_prefix is appended with _{uid}."""
    kb = InlineKeyboardMarkup()

    if os.path.abspath(path) != os.path.abspath(config.SHARED_FOLDER):
        parent = os.path.dirname(path)
        kb.add(InlineKeyboardButton('⬅️ Назад', callback_data=f'{_PREFIX}:pg_{mode}_{path_to_id(parent)}_0'))

    if extra_btn:
        kb.add(extra_btn)

    items, page, pages = page_of(listdir_allowed(path), page)
    for item in items:
        item_path = os.path.join(path, item)
        if mode == 'd' and (not os.path.isdir(item_path) or not _movable_folder(item_path)):
            if os.path.isdir(item_path):
                kb.add(InlineKeyboardButton(f'📁 {item}', callback_data=f'{_PREFIX}:browse_d_{path_to_id(item_path)}'))
            continue
        icon = '📁' if os.path.isdir(item_path) else '📄'
        kb.add(InlineKeyboardButton(f'{icon} {item}', callback_data=f'{callback_prefix}_{path_to_id(item_path)}'))

    if mode:
        here = path_to_id(path)
        nav = nav_buttons(lambda n: f'{_PREFIX}:pg_{mode}_{here}_{n}', page, pages)
        if nav:
            kb.row(*nav)
    kb.add(InlineKeyboardButton('❌ Отмена', callback_data=f'{_PREFIX}:close'))
    return kb


def _movable_folder(path: str) -> bool:
    """Папку можно переместить: не корень шары, не медиапапка верхнего уровня
    и не точка монтирования (за ней — целый диск)."""
    real = os.path.realpath(path)
    root = os.path.realpath(config.SHARED_FOLDER)
    if real == root or not is_allowed(path) or os.path.ismount(path):
        return False
    return not (os.path.dirname(real) == root and os.path.basename(real) in config.PROTECTED_FOLDERS)


def _move_folder_button(path: str) -> InlineKeyboardButton | None:
    if not os.path.isdir(path) or not _movable_folder(path):
        return None
    return InlineKeyboardButton(f'📦 Переместить папку «{os.path.basename(path)}» целиком',
                                callback_data=f'{_PREFIX}:move_pick_{path_to_id(path)}')


def _is_allowed(path: str) -> bool:
    return is_allowed(path)


def _safe_path(new_path: str) -> bool:
    """Prevent path traversal outside SHARED_FOLDER."""
    return is_inside_share(new_path) and is_allowed(new_path)


# ── callback dispatcher ────────────────────────────────────────────────────────

def _handle(bot, call) -> None:
    from core.auth import is_authorized
    if not is_authorized(call.from_user.id):
        bot.answer_callback_query(call.id, 'Нет доступа')
        return

    uid_val = call.from_user.id
    raw = call.data[len(f'{_PREFIX}:'):]

    # ── close ──
    if raw == 'close':
        _state.pop(uid_val, None)
        bot.delete_message(call.message.chat.id, call.message.message_id)
        return

    # ── create folder: pick location ──
    if raw.startswith('create_'):
        uid = raw[7:]
        path = id_to_path(uid)
        if not path:
            bot.answer_callback_query(call.id, 'Путь не найден'); return
        if not is_allowed(path):
            kb = InlineKeyboardMarkup()
            for item in listdir_allowed(path, dirs_only=True):
                key = path_to_id(os.path.join(path, item))
                kb.add(InlineKeyboardButton('📁 ' + item, callback_data=f'{_PREFIX}:create_{key}'))
            bot.edit_message_text('Где создать папку?', call.message.chat.id, call.message.message_id,
                                  reply_markup=kb)
            bot.answer_callback_query(call.id)
            return
        _state[uid_val] = {'action': 'create', 'path': path, 'msg_id': call.message.message_id}
        bot.send_message(call.message.chat.id, f'Введите имя новой папки в {path}:')
        steps.wait_reply(bot, call.message, lambda m: _step_create_folder(bot, m))
        return

    # ── rename file: browse to file ──
    if raw.startswith('rename_file_'):
        uid = raw[12:]
        path = id_to_path(uid)
        if not path:
            bot.answer_callback_query(call.id, 'Путь не найден'); return
        _state[uid_val] = {'action': 'rename_file', 'msg_id': call.message.message_id}
        bot.edit_message_text(
            'Выберите файл для переименования:', call.message.chat.id, call.message.message_id,
            reply_markup=_keyboard_for('f', path),
        )
        return

    # ── pick file for rename ──
    if raw.startswith('pick_file_'):
        uid = raw[10:]
        path = id_to_path(uid)
        if not path:
            bot.answer_callback_query(call.id, 'Путь не найден'); return
        if os.path.isdir(path):
            bot.edit_message_text(
                f'📁 {path}', call.message.chat.id, call.message.message_id,
                reply_markup=_keyboard_for('f', path),
            )
            return
        # It's a file
        state = _state.get(uid_val, {})
        state.update({'action': 'rename_file', 'path': path})
        _state[uid_val] = state
        bot.send_message(call.message.chat.id, f'Введите новое имя для:\n{os.path.basename(path)}')
        steps.wait_reply(bot, call.message, lambda m: _step_rename(bot, m, is_file=True))
        return

    # ── rename folder: browse to folder ──
    if raw.startswith('rename_folder_'):
        uid = raw[14:]
        path = id_to_path(uid)
        if not path:
            bot.answer_callback_query(call.id, 'Путь не найден'); return
        _state[uid_val] = {'action': 'rename_folder', 'msg_id': call.message.message_id}
        bot.edit_message_text(
            'Выберите папку для переименования:', call.message.chat.id, call.message.message_id,
            reply_markup=_keyboard_for('d', path),
        )
        return

    # ── pick folder for rename ──
    if raw.startswith('browse_d_'):
        path = id_to_path(raw[9:])
        if path and is_allowed(path):
            bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id,
                                          reply_markup=_keyboard_for('d', path))
        bot.answer_callback_query(call.id)
        return
    if raw.startswith('pick_folder_'):
        uid = raw[12:]
        path = id_to_path(uid)
        if not path or not os.path.isdir(path) or not _movable_folder(path):
            bot.answer_callback_query(call.id, 'Папка не найдена'); return
        state = _state.get(uid_val, {})
        state.update({'action': 'rename_folder', 'path': path})
        _state[uid_val] = state
        bot.send_message(call.message.chat.id, f'Введите новое имя для папки:\n{os.path.basename(path)}')
        steps.wait_reply(bot, call.message, lambda m: _step_rename(bot, m, is_file=False))
        return

    # ── move: pick source ──
    if raw.startswith('move_src_'):
        uid = raw[9:]
        path = id_to_path(uid)
        if not path:
            bot.answer_callback_query(call.id, 'Путь не найден'); return
        _state[uid_val] = {'action': 'move', 'msg_id': call.message.message_id}
        bot.edit_message_text(
            'Выберите файл или папку для перемещения:', call.message.chat.id, call.message.message_id,
            reply_markup=_keyboard_for('m', path),
        )
        return

    # ── move: source selected, browse items ──
    if raw.startswith('move_item_'):
        uid = raw[10:]
        path = id_to_path(uid)
        if not path:
            bot.answer_callback_query(call.id, 'Путь не найден'); return
        if os.path.isdir(path):
            # заходим внутрь; целиком папку выбирают кнопкой «📦 Переместить папку»
            bot.edit_message_text(
                f'📁 {path}', call.message.chat.id, call.message.message_id,
                reply_markup=_keyboard_for('m', path),
            )
            return
        _choose_move_source(bot, call, uid_val, path)
        return

    # ── move: whole folder selected as source ──
    if raw.startswith('move_pick_'):
        path = id_to_path(raw[10:])
        if not path or not os.path.isdir(path) or not _movable_folder(path):
            bot.answer_callback_query(call.id, 'Эту папку перемещать нельзя'); return
        _choose_move_source(bot, call, uid_val, path)
        return

    # ── page navigation in any browse mode ──
    if raw.startswith('pg_'):
        mode, _, rest = raw[3:].partition('_')
        uid, _, page = rest.rpartition('_')
        path = id_to_path(uid)
        if mode not in ('f', 'd', 'm', 't') or not path or not page.isdigit():
            bot.answer_callback_query(call.id, 'Путь не найден'); return
        try:
            bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id,
                                          reply_markup=_keyboard_for(mode, path, int(page)))
        except Exception as e:
            logger.debug(e)
        bot.answer_callback_query(call.id)
        return

    # ── move: browse destination ──
    if raw.startswith('move_dest_browse_'):
        uid = raw[17:]
        path = id_to_path(uid)
        if not path or not os.path.isdir(path):
            bot.answer_callback_query(call.id, 'Папка не найдена'); return
        bot.edit_message_text(
            f'Куда переместить? ({path})', call.message.chat.id, call.message.message_id,
            reply_markup=_keyboard_for('t', path),
        )
        return

    # ── move: destination confirmed ──
    if raw.startswith('move_dest_'):
        uid = raw[10:]
        dest_dir = id_to_path(uid)
        if not dest_dir:
            bot.answer_callback_query(call.id, 'Папка не найдена'); return
        state = _state.get(uid_val, {})
        src = state.get('src')
        if not src:
            bot.answer_callback_query(call.id, 'Источник не выбран'); return
        new_path = os.path.join(dest_dir, os.path.basename(src))
        if (not is_allowed(src) or os.path.islink(src) or not _safe_path(new_path)
                or (os.path.isdir(src) and not _movable_folder(src))):
            bot.answer_callback_query(call.id, 'Недопустимый путь'); return
        src_real, dest_real = os.path.realpath(src), os.path.realpath(dest_dir)
        if os.path.isdir(src) and os.path.commonpath([src_real, dest_real]) == src_real:
            bot.answer_callback_query(call.id, 'Нельзя переместить папку в саму себя', show_alert=True)
            return
        if os.path.lexists(new_path):
            # shutil.move молча затёр бы файл с таким же именем
            bot.answer_callback_query(call.id, 'В этой папке уже есть файл с таким именем',
                                      show_alert=True)
            return
        try:
            shutil.move(src, new_path)
            from core.audit import audit
            audit(call.from_user, 'MOVE', f'{src} → {new_path}')
            bot.answer_callback_query(call.id, 'Перемещено')
            bot.edit_message_text(
                f'✅ {os.path.basename(src)} → {dest_dir}',
                call.message.chat.id, call.message.message_id,
            )
        except Exception as e:
            bot.send_message(call.message.chat.id, f'❌ Ошибка: {e}')
        finally:
            _state.pop(uid_val, None)
        return

    bot.answer_callback_query(call.id, 'Неизвестное действие')


def _choose_move_source(bot, call, uid_val: int, path: str) -> None:
    state = _state.get(uid_val, {})
    state.update({'action': 'move', 'src': path})
    _state[uid_val] = state
    bot.edit_message_text(
        f'Источник: {os.path.basename(path)}\nВыберите папку назначения:',
        call.message.chat.id, call.message.message_id,
        reply_markup=_keyboard_for('t', config.SHARED_FOLDER),
    )


def _browse_dest_keyboard(path: str, page: int = 0) -> InlineKeyboardMarkup:
    """Keyboard for selecting move destination — shows only directories."""
    kb = InlineKeyboardMarkup()
    uid = path_to_id(path)

    kb.add(InlineKeyboardButton(f'📌 Переместить сюда ({os.path.basename(path) or "/"})',
                                callback_data=f'{_PREFIX}:move_dest_{uid}'))

    if os.path.abspath(path) != os.path.abspath(config.SHARED_FOLDER):
        parent = os.path.dirname(path)
        kb.add(InlineKeyboardButton('⬅️ Назад', callback_data=f'{_PREFIX}:move_dest_browse_{path_to_id(parent)}'))

    folders, page, pages = page_of(listdir_allowed(path, dirs_only=True), page)
    for item in folders:
        item_path = os.path.join(path, item)
        kb.add(InlineKeyboardButton(f'📁 {item}', callback_data=f'{_PREFIX}:move_dest_browse_{path_to_id(item_path)}'))

    nav = nav_buttons(lambda n: f'{_PREFIX}:pg_t_{uid}_{n}', page, pages)
    if nav:
        kb.row(*nav)
    kb.add(InlineKeyboardButton('❌ Отмена', callback_data=f'{_PREFIX}:close'))
    return kb


# ── step handlers (text input) ─────────────────────────────────────────────────

def _step_create_folder(bot, message) -> None:
    from core.auth import is_authorized
    if not is_authorized(message.from_user.id):
        return
    uid_val = message.from_user.id
    state = _state.pop(uid_val, None)
    if not state:
        bot.reply_to(message, '⚠️ Сессия истекла, начните заново.')
        return
    name = (message.text or '').strip()
    if not is_valid_name(name):
        bot.reply_to(message, '❌ Недопустимое имя папки (без «/», «..» и т.п.).')
        return
    new_path = os.path.join(state['path'], name)
    if not _safe_path(new_path):
        bot.reply_to(message, '❌ Недопустимое имя папки.')
        return
    try:
        os.makedirs(new_path, exist_ok=False)
        from core.audit import audit
        audit(message.from_user, 'CREATE_FOLDER', new_path)
        bot.reply_to(message, f'✅ Папка создана: {new_path}')
    except FileExistsError:
        bot.reply_to(message, '❌ Папка уже существует.')
    except Exception as e:
        bot.reply_to(message, f'❌ Ошибка: {e}')


def _step_rename(bot, message, *, is_file: bool) -> None:
    from core.auth import is_authorized
    if not is_authorized(message.from_user.id):
        return
    uid_val = message.from_user.id
    state = _state.pop(uid_val, None)
    if not state or 'path' not in state:
        bot.reply_to(message, '⚠️ Сессия истекла, начните заново.')
        return
    old_path = state['path']
    if (not is_allowed(old_path) or os.path.islink(old_path)
            or (not is_file and not _movable_folder(old_path))):
        bot.reply_to(message, 'Защищённая папка или недопустимый путь.')
        return
    new_name = (message.text or '').strip()
    if not is_valid_name(new_name):
        bot.reply_to(message, '❌ Недопустимое имя (без «/», «..» и т.п.).')
        return
    if is_file:
        ext = os.path.splitext(old_path)[1]
        new_name = new_name + ext if not new_name.endswith(ext) else new_name
    new_path = os.path.join(os.path.dirname(old_path), new_name)
    if not _safe_path(new_path):
        bot.reply_to(message, '❌ Недопустимое имя.')
        return
    if os.path.lexists(new_path):
        # shutil.move затёр бы существующий файл, а папку переложил бы внутрь тёзки
        bot.reply_to(message, '❌ Такое имя уже занято — выбери другое.')
        return
    try:
        shutil.move(old_path, new_path)
        from core.audit import audit
        audit(message.from_user, 'RENAME', f'{old_path} → {new_path}')
        label = 'Файл' if is_file else 'Папка'
        bot.reply_to(message, f'✅ {label} переименован в: {new_name}')
    except Exception as e:
        bot.reply_to(message, f'❌ Ошибка: {e}')
