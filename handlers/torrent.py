"""Torrent commands: add (file + magnet), list, pause, resume, clear."""
import hashlib
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time

import psutil
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from core import config
from core.storage import save_json
from core.audit import audit
from core.auth import is_authorized
from services import freedomist, transmission as tr

logger = logging.getLogger(__name__)

# Pending confirmations: {message_id: {torrent_id, file_hash, name, size, ts, chat_id, menu_msg_id}}
# This is a dict-per-request so 10 simultaneous uploads all work independently.
_pending: dict[int, dict] = {}
_pending_lock = threading.RLock()
_pending_file = config.DATA / 'pending.json'
_confirmations = {}
_cards = {}


def _save_pending():
    with _pending_lock:
        save_json(_pending_file, {k: {**v, 'wanted': sorted(v.get('wanted', [])), 'starting': False}
                                  for k, v in _pending.items()})


def _restore_pending():
    if _pending_file.exists():
        with _pending_lock:
            for k, v in json.loads(_pending_file.read_text('utf8')).items():
                _pending[int(k)] = {**v, 'wanted': set(v['wanted'])}


def waiting(hs):
    with _pending_lock:
        return any(v['torrent_id'] == hs for v in _pending.values())


def control(action, hs):
    if action == 'cancel':
        tr.remove_from_queue(hs)
        with _pending_lock:
            for key, v in list(_pending.items()):
                if v['torrent_id'] == hs:
                    _pending.pop(key)
            _save_pending()
    elif action == 'resume' and not waiting(hs):
        tr.resume_torrent(hs)
    elif action == 'pause':
        tr.pause_torrent(hs)
    else:
        raise ValueError('Сначала выбери папку в чате')


# Если пользователь не выбрал папку за это время — торрент убирается из очереди
_PENDING_TTL = 30 * 60  # 30 минут


def register(bot) -> None:
    try:
        _restore_pending()
    except Exception:
        logger.exception('Не удалось восстановить выбор папок')
    bot.message_handler(commands=['torrent'])(lambda m: _cmd_torrent(bot, m))
    bot.message_handler(commands=['torrents'])(lambda m: _cmd_torrents(bot, m))
    bot.message_handler(commands=['pause'])(lambda m: _cmd_pause(bot, m))
    bot.message_handler(commands=['resume'])(lambda m: _cmd_resume(bot, m))
    bot.message_handler(commands=['clear_downloads'])(lambda m: _cmd_clear(bot, m))
    bot.message_handler(
        func=lambda m: m.document and (m.document.mime_type == 'application/x-bittorrent'
                                      or (m.document.file_name or '').lower().endswith('.torrent')),
        content_types=['document'],
    )(lambda m: _handle_torrent_file(bot, m))
    bot.message_handler(func=_is_card, content_types=['text', 'photo', 'document'])(
        lambda m: _card(bot, m))
    bot.message_handler(
        func=lambda m: m.text and m.text.strip().startswith('magnet:'),
    )(lambda m: _handle_magnet(bot, m))
    bot.callback_query_handler(func=lambda c: c.data.startswith('torrent:'))(
        lambda c: _callback(bot, c)
    )
    threading.Thread(target=_pending_cleanup_loop, args=(bot,),
                     name='PendingCleanup', daemon=True).start()


def _pending_cleanup_loop(bot) -> None:
    """Раз в минуту убирает торренты, для которых так и не выбрали папку."""
    while True:
        time.sleep(60)
        now = time.time()
        expired = []
        with _pending_lock:
            for msg_id, p in list(_pending.items()):
                if not p.get('starting') and now - p.get('ts', now) > _PENDING_TTL:
                    expired.append((msg_id, p))
                    p['starting'] = True
        for key, p in expired:
            try:
                removed = tr.remove_from_queue(p['torrent_id'], only_pending=True)
                with _pending_lock:
                    _pending.pop(key, None)
                    _save_pending()
                if not removed:
                    continue
            except Exception as e:
                logger.warning(f"Could not remove expired torrent {p['name']}: {e}")
                p['starting'] = False
                continue
            audit('system', 'PENDING_EXPIRED', p['name'])
            try:
                bot.edit_message_text(
                    f"⏰ Папка не выбрана за 30 минут — «{p['name']}» удалён из очереди.\n"
                    f"Отправь торрент заново, если он ещё нужен.",
                    p['chat_id'], p['menu_msg_id'],
                )
            except Exception:
                pass


# ── commands ──────────────────────────────────────────────────────────────────

def _cmd_torrent(bot, message) -> None:
    if not is_authorized(message.from_user.id):
        bot.reply_to(message, 'Нет доступа.')
        return
    bot.reply_to(message, 'Отправьте .torrent файл или magnet-ссылку.')


def _cmd_torrents(bot, message) -> None:
    if not is_authorized(message.from_user.id):
        bot.reply_to(message, 'Нет доступа.')
        return
    try:
        _queue(bot, message.chat.id)
    except Exception as e:
        bot.reply_to(message, f'Ошибка: {e}')


def _queue(bot, chat, mid=None, page=0):
    rows = tr.queue_rows()
    page = max(0, min(page, (len(rows)-1)//5))
    kb = InlineKeyboardMarkup()
    lines = [f'📥 Очередь · {len(rows)}']
    for i, t in enumerate(rows[page*5:page*5+5], page*5+1):
        hs = t['hash']
        paused = t['status'] == 'stopped'
        state = {'downloading': 'загрузка', 'seeding': 'раздача', 'stopped': 'пауза',
                 'checking': 'проверка'}.get(t['status'], t['status'])
        bar = int(t['pct']/10)
        eta = f" · ≈ {max(1, (t['eta']+59)//60)} мин" if t['eta'] else ''
        lines += ['', f"{i}. {t['name'][:120]} · {state}",
                  f"{'█'*bar}{'░'*(10-bar)} {t['pct']}% · {_fmt(t['size'])}",
                  f"⬇ {_fmt(t['speed'])}/с{eta}"]
        if t['error']:
            lines.append('⚠️ ' + t['error'][:120])
        action = 'resume' if paused else 'pause'
        kb.row(InlineKeyboardButton(f"{i} {'▶' if paused else '⏸'}", callback_data=f'torrent:{action}_{hs}'),
               InlineKeyboardButton('Файлы', callback_data=f'torrent:list_{hs}'),
               InlineKeyboardButton('Отменить', callback_data=f'torrent:ask_{hs}'))
    nav = []
    for n, label in [(page-1, '⬅'), (page, '🔄 Обновить'), (page+1, '➡')]:
        if n == page or 0 <= n*5 < len(rows):
            nav.append(InlineKeyboardButton(label, callback_data=f'torrent:page_{n}'))
    kb.row(*nav)
    if mid is None:
        bot.send_message(chat, '\n'.join(lines), reply_markup=kb)
    else:
        bot.edit_message_text('\n'.join(lines), chat, mid, reply_markup=kb)


def _cmd_pause(bot, message) -> None:
    if not is_authorized(message.from_user.id):
        bot.reply_to(message, 'Нет доступа.')
        return
    try:
        torrents = [t for t in tr.get_all_torrents() if t.status == 'downloading']
        if not torrents:
            bot.reply_to(message, 'Нет загружаемых торрентов.')
            return
        kb = InlineKeyboardMarkup()
        for t in torrents:
            kb.add(InlineKeyboardButton(
                f'⏸ {t.name} ({t.progress:.0f}%)',
                callback_data=f'torrent:pause_{tr._hash_of(t)}',
            ))
        kb.add(InlineKeyboardButton('❌ Отмена', callback_data='torrent:close'))
        bot.reply_to(message, 'Выберите торрент для паузы:', reply_markup=kb)
    except Exception as e:
        bot.reply_to(message, f'Ошибка: {e}')


def _cmd_resume(bot, message) -> None:
    if not is_authorized(message.from_user.id):
        bot.reply_to(message, 'Нет доступа.')
        return
    try:
        torrents = [t for t in tr.get_all_torrents() if t.status == 'stopped' and not waiting(tr._hash_of(t))]
        if not torrents:
            bot.reply_to(message, 'Нет остановленных торрентов.')
            return
        kb = InlineKeyboardMarkup()
        for t in torrents:
            kb.add(InlineKeyboardButton(
                f'▶️ {t.name}',
                callback_data=f'torrent:resume_{tr._hash_of(t)}',
            ))
        kb.add(InlineKeyboardButton('❌ Отмена', callback_data='torrent:close'))
        bot.reply_to(message, 'Выберите торрент для возобновления:', reply_markup=kb)
    except Exception as e:
        bot.reply_to(message, f'Ошибка: {e}')


def _cmd_clear(bot, message) -> None:
    if not is_authorized(message.from_user.id):
        bot.reply_to(message, 'Нет доступа.')
        return
    try:
        torrents = tr.get_all_torrents()
        if not torrents:
            bot.reply_to(message, 'Список загрузок уже пуст.')
            return
        _confirm(bot, message.chat.id, message.from_user.id, torrents)
    except Exception as e:
        bot.reply_to(message, f'Ошибка: {e}')


def _confirm(bot, chat, uid, torrents):
    now = time.time()
    token = secrets.token_hex(8)
    with _pending_lock:
        for k, v in list(_confirmations.items()):
            if v[0] < now:
                _confirmations.pop(k)
        _confirmations[token] = (now+120, chat, uid, [tr._hash_of(t) for t in torrents])
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton('Убрать из очереди', callback_data=f'torrent:yes_{token}'),
           InlineKeyboardButton('Назад', callback_data='torrent:close'))
    names = '\n'.join(t.name[:90] for t in torrents[:20])
    bot.send_message(chat, f'Остановить и убрать из очереди ({len(torrents)})?\n{names}\n'
                           'Файлы останутся на диске. Подтверждение действует 2 минуты.', reply_markup=kb)


def _manage(bot, call, data):
    action, _, value = data.partition('_')
    chat, mid = call.message.chat.id, call.message.message_id
    bot.answer_callback_query(call.id)
    try:
        if action == 'yes':
            with _pending_lock:
                entry = _confirmations.get(value)
                if not entry or entry[0] < time.time() or entry[1:3] != (chat, call.from_user.id):
                    bot.send_message(chat, 'Подтверждение устарело или принадлежит другому пользователю.')
                    return
                _confirmations.pop(value)
            ok = 0
            for hs in entry[3]:
                try:
                    control('cancel', hs)
                    ok += 1
                except Exception:
                    logger.exception('Не получилось убрать торрент из очереди')
            result = f'Убрано из очереди: {ok} из {len(entry[3])}. Файлы сохранены.'
            audit(call.from_user, 'CLEAR_DOWNLOADS', result)
            bot.edit_message_text(result, chat, mid)
            return
        if action == 'page':
            _queue(bot, chat, mid, int(value))
            return
        if len(value) != 40:
            raise ValueError('Кнопка устарела. Открой /torrents')
        if action == 'ask':
            _confirm(bot, chat, call.from_user.id, [tr.get_client().get_torrent(value)])
        elif action == 'list':
            files = tr.get_files(value)
            from core.textutil import chunks
            for part in chunks('\n'.join(f"{_fmt(f['size'])} · {f['name']}" for f in files) or 'Нет метаданных'):
                bot.send_message(chat, part)
        else:
            control(action, value)
            _queue(bot, chat, mid)
    except Exception as e:
        if 'message is not modified' not in str(e):
            bot.send_message(chat, f'⚠️ {e}')


# ── incoming torrent file ─────────────────────────────────────────────────────

def _handle_torrent_file(bot, message) -> None:
    if not is_authorized(message.from_user.id):
        return

    try:
        file_info = bot.get_file(message.document.file_id)
        # Имя временного файла не берём из сообщения: оно задаётся отправителем
        # (может содержать «../») и совпадает у одинаковых файлов от разных людей
        offer_torrent_bytes(bot, message.chat.id, message.from_user,
                            bot.download_file(file_info.file_path),
                            reply_to=message.message_id, key=_new_key())
    except Exception as e:
        logger.error(f'Error handling torrent file: {e}', exc_info=True)
        bot.reply_to(message, f'Ошибка при обработке файла: {e}')


def offer_torrent_bytes(bot, chat_id: int, user, data: bytes, reply_to: int | None = None,
                        key: int | None = None) -> None:
    """Предложить скачать .torrent из памяти (присланный файл или найденный поиском).

    Проверка дублей и места, выбор папки, выбор серий.
    """
    fd, tmp_path = tempfile.mkstemp(suffix='.torrent')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        _offer_torrent_path(bot, chat_id, user, tmp_path,
                            key=key if key is not None else _new_key(), reply_to=reply_to)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _new_key() -> int:
    """Уникальный ключ для _pending, когда нет исходного сообщения с файлом."""
    with _pending_lock:
        while True:
            key = 10 ** 9 + secrets.randbelow(10 ** 9)
            if key not in _pending:
                return key


def _offer_torrent_path(bot, chat_id: int, user, tmp_path: str, key: int, reply_to: int | None) -> None:
    file_hash = _hash_file(tmp_path)

    # Duplicate check — already being monitored in this session
    if _still_active(file_hash):
        bot.send_message(
            chat_id,
            '⚠️ Этот торрент уже загружается.\n'
            'Если это не так — выполни /clear_downloads и отправь снова.',
            reply_to_message_id=reply_to,
        )
        return

    # Add paused to Transmission — also checks disk space and existing torrents
    try:
        torrent = tr.add_torrent_file(tmp_path)
    except tr.DuplicateTorrentError as e:
        bot.send_message(chat_id, _duplicate_text(e.torrent), reply_to_message_id=reply_to)
        return
    except tr.InsufficientSpaceError as e:
        bot.send_message(
            chat_id,
            f'❌ Недостаточно места на диске.\n'
            f'Нужно: {_fmt(e.required)}\n'
            f'Свободно: {_fmt(e.available)}',
            reply_to_message_id=reply_to,
        )
        return

    # Check for name duplicate among existing torrents
    try:
        for existing_t in tr.get_all_torrents():
            if existing_t.id != torrent.id and existing_t.name == torrent.name:
                tr.remove_torrent(torrent.id, delete_data=False)
                bot.send_message(
                    chat_id,
                    f"⚠️ '{torrent.name}' уже есть в Transmission.\n"
                    f"Статус: {existing_t.status}, прогресс: {existing_t.progress:.1f}%",
                    reply_to_message_id=reply_to,
                )
                return
    except Exception:
        pass  # Non-critical — proceed

    size_str = _fmt(torrent.total_size) if torrent.total_size else 'неизвестно'
    sent = bot.send_message(
        chat_id,
        f'📥 {torrent.name}\n📦 Размер: {size_str}\n\nКуда скачать?',
        reply_markup=_folder_keyboard(key),
        reply_to_message_id=reply_to,
    )
    with _pending_lock:
        _pending[key] = {
            'torrent_id': tr._hash_of(torrent),
            'file_hash': file_hash,
            'name': torrent.name,
            'size': torrent.total_size,
            'ts': time.time(),
            'chat_id': chat_id,
            'menu_msg_id': sent.message_id,
        }
    _save_pending()
    audit(user, 'TORRENT_ADD', f'{torrent.name} ({size_str})')


def _duplicate_text(torrent) -> str:
    """Торрент уже есть в Transmission — его не трогаем, просто объясняем."""
    with _pending_lock:
        waiting = any(p['torrent_id'] == tr._hash_of(torrent) for p in _pending.values())
    if waiting:
        return '⚠️ Этот торрент уже добавлен и ждёт выбора папки — выбери её в сообщении выше.'
    try:
        state = f' ({torrent.status}, {torrent.progress:.1f}%)'
    except Exception:
        state = ''
    return f'⚠️ «{torrent.name}» уже есть в Transmission{state}.\nСписок загрузок: /torrents'


# ── incoming magnet link ──────────────────────────────────────────────────────

def _card_links(m):
    text = m.text or m.caption or ''
    for match in re.finditer(r"""magnet:\?[^\s<>"'\u200b-\u200f\u2066-\u2069]+""", text, re.I):
        yield match.group(0)
    for entity in (m.entities or []) + (m.caption_entities or []):
        url = getattr(entity, 'url', None)
        if url and url.lower().startswith('magnet:?'):
            yield url


def _is_card(m):
    if m.chat.type != 'private':
        return False
    text = (m.text or m.caption or '').strip()
    if text.startswith('/'):
        return False
    if ('\n' not in text and text.startswith('magnet:') and not getattr(m, 'forward_origin', None)
            and not getattr(m, 'forward_from', None) and not m.caption):
        return False  # прежний сценарий для отдельной ссылки
    return bool(next(_card_links(m), None) or re.search(r'/m_[a-f0-9]{8,12}\b', text, re.I))


def _card(bot, message):
    uid = message.from_user.id
    if not is_authorized(uid):
        return
    hashes = {freedomist.infohash(url) for url in _card_links(message)}
    if len(hashes) != 1 or None in hashes:
        bot.reply_to(message, 'Нужна одна раздача. В @torrents_2_bot нажми /m_… под ней и перешли '
                              'открывшуюся карточку или скопируй саму magnet-ссылку.')
        return
    hs = hashes.pop()
    token = secrets.token_hex(8)
    now = time.monotonic()
    with _pending_lock:
        for key in list(_cards):
            if _cards[key][2] <= now:
                _cards.pop(key)
        _cards[token] = (uid, hs, now + 300)
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton('📁 Выбрать папку', callback_data='torrent:card_' + token),
           InlineKeyboardButton('Отмена', callback_data='torrent:skip_' + token))
    bot.reply_to(message, f'В карточке нашёл одну раздачу. Добавить на паузе в Transmission?\n'
                          f'Infohash — {hs}\nПодтверждение действует 5 минут.', reply_markup=kb)


def _confirm_card(bot, call, data):
    action, token = data.split('_', 1)
    with _pending_lock:
        item = _cards.get(token)
        valid = (item and item[0] == call.from_user.id == call.message.chat.id
                 and item[2] > time.monotonic())
        if valid:
            _cards.pop(token)
    if not valid:
        bot.answer_callback_query(call.id, 'Уже обработано или истекло время')
        return
    bot.answer_callback_query(call.id)
    chat = call.message.chat.id
    try:
        bot.edit_message_text('Отменено.' if action == 'skip' else 'Передаю в Transmission…',
                              chat, call.message.message_id)
    except Exception:
        pass
    if action == 'card':
        # Из чужой карточки используем только проверенный хеш, без произвольных URL.
        offer_magnet(bot, chat, call.from_user, 'magnet:?xt=urn:btih:' + item[1],
                     reply_to=call.message.message_id)


def _handle_magnet(bot, message) -> None:
    if not is_authorized(message.from_user.id):
        return
    offer_magnet(bot, message.chat.id, message.from_user, message.text.strip(),
                 key=_new_key(), reply_to=message.message_id)


def offer_magnet(bot, chat_id: int, user, magnet: str,
                 key: int | None = None, reply_to: int | None = None) -> None:
    """Добавить magnet на паузе и предложить выбрать папку."""
    key = key if key is not None else _new_key()
    file_hash = hashlib.sha256(magnet.encode()).hexdigest()[:20]
    if _still_active(file_hash):
        bot.send_message(
            chat_id,
            '⚠️ Этот торрент уже загружается.\n'
            'Если это не так — выполни /clear_downloads и отправь снова.',
            reply_to_message_id=reply_to,
        )
        return
    try:
        torrent = tr.add_magnet(magnet)
        sent = bot.send_message(
            chat_id,
            f'🧲 {torrent.name or "Магнет"}\n\nКуда скачать?',
            reply_markup=_folder_keyboard(key),
            reply_to_message_id=reply_to,
        )
        with _pending_lock:
            _pending[key] = {
                'torrent_id': tr._hash_of(torrent),
                'file_hash': file_hash,
                'name': torrent.name or 'magnet',
                'size': 0,
                'ts': time.time(),
                'chat_id': chat_id,
                'menu_msg_id': sent.message_id,
            }
        _save_pending()
        audit(user, 'TORRENT_ADD', f'magnet: {torrent.name or magnet[:60]}')
        logger.info(f'Magnet added (paused): {torrent.name}')
    except tr.DuplicateTorrentError as e:
        bot.send_message(chat_id, _duplicate_text(e.torrent), reply_to_message_id=reply_to)
    except Exception as e:
        logger.error(f'Error adding magnet: {e}', exc_info=True)
        bot.send_message(chat_id, f'Ошибка при добавлении magnet: {e}', reply_to_message_id=reply_to)


# ── callbacks ─────────────────────────────────────────────────────────────────

def _callback(bot, call) -> None:
    if not is_authorized(call.from_user.id):
        bot.answer_callback_query(call.id, 'Нет доступа')
        return

    data = call.data[len('torrent:'):]

    if data.startswith(('card_', 'skip_')):
        _confirm_card(bot, call, data)
        return
    if data.startswith(('yes_', 'page_', 'list_', 'ask_', 'pause_', 'resume_')):
        _manage(bot, call, data)
        return
    if data.startswith(('dest_', 'reject_', 'fsel_', 'fpg_', 'fgo_', 'fall_', 'fnone_')):
        key = int(data.split('_')[1])
        with _pending_lock:
            item = _pending.get(key)
            if (not item or item['chat_id'] != call.message.chat.id
                    or item['menu_msg_id'] != call.message.message_id or item.get('starting')):
                bot.answer_callback_query(call.id, 'Запрос устарел или уже выполняется')
                return

    if data == 'close':
        bot.delete_message(call.message.chat.id, call.message.message_id)
        return

    if data.startswith('dest_'):
        # формат: dest_<msg_id>_<folder_idx>
        rest = data[len('dest_'):]
        try:
            msg_id_str, idx_str = rest.rsplit('_', 1)
            msg_id, idx = int(msg_id_str), int(idx_str)
        except ValueError:
            bot.answer_callback_query(call.id, 'Неверные данные')
            return
        with _pending_lock:
            pending = _pending.get(msg_id)
        if not pending:
            bot.answer_callback_query(call.id, 'Запрос устарел')
            bot.delete_message(call.message.chat.id, call.message.message_id)
            return
        if idx < 0 or idx >= len(config.ALLOWED_FOLDERS):
            bot.answer_callback_query(call.id, 'Папка не найдена')
            return

        folder = config.ALLOWED_FOLDERS[idx]
        location = os.path.join(config.SHARED_FOLDER, folder)
        pending.update({'folder': folder, 'location': location, 'ts': time.time()})

        try:
            from services.health import check_target
            check_target(location)
            tr.set_location(pending['torrent_id'], location)
        except Exception as e:
            bot.answer_callback_query(call.id, f'Ошибка: {e}')
            return

        # Многофайловый торрент (сезон сериала) — предложить выбрать серии
        files = tr.get_files(pending['torrent_id'])
        if len(files) > 1:
            pending['files'] = files
            pending['wanted'] = {f['id'] for f in files}
            pending['page'] = 0
            _save_pending()
            bot.edit_message_text(
                f"📥 {pending['name']}\n📁 Папка: {folder}\n\n"
                f"Что скачивать? Сними галочки с ненужного:",
                call.message.chat.id, call.message.message_id,
                reply_markup=_files_keyboard(msg_id, pending),
            )
            bot.answer_callback_query(call.id)
            return

        _start_download(bot, call, msg_id)

    elif data.startswith('fsel_'):
        msg_id, file_id = _parse_two(data[len('fsel_'):])
        pending = _peek(bot, call, msg_id)
        if pending is None:
            return
        wanted = pending.setdefault('wanted', set())
        wanted.symmetric_difference_update({file_id})  # toggle
        pending['ts'] = time.time()
        _refresh_files_kb(bot, call, msg_id, pending)

    elif data.startswith('fall_'):
        msg_id = int(data[len('fall_'):])
        pending = _peek(bot, call, msg_id)
        if pending is None:
            return
        pending['wanted'] = {f['id'] for f in pending['files']}
        pending['ts'] = time.time()
        _refresh_files_kb(bot, call, msg_id, pending)

    elif data.startswith('fnone_'):
        msg_id = int(data[len('fnone_'):])
        pending = _peek(bot, call, msg_id)
        if pending is None:
            return
        pending['wanted'] = set()
        pending['ts'] = time.time()
        _refresh_files_kb(bot, call, msg_id, pending)

    elif data.startswith('fpg_'):
        msg_id, page = _parse_two(data[len('fpg_'):])
        pending = _peek(bot, call, msg_id)
        if pending is None:
            return
        pending['page'] = page
        pending['ts'] = time.time()
        _refresh_files_kb(bot, call, msg_id, pending)

    elif data.startswith('fgo_'):
        _start_download(bot, call, int(data[len('fgo_'):]))

    elif data.startswith('reject_'):
        msg_id = int(data[7:])
        try:
            control('cancel', item['torrent_id'])
        except Exception as e:
            bot.answer_callback_query(call.id, f'Ошибка: {e}'[:180])
            return
        audit(call.from_user, 'TORRENT_CANCEL', item['name'])
        bot.answer_callback_query(call.id, 'Загрузка отменена')
        bot.delete_message(call.message.chat.id, call.message.message_id)


# ── file selection ────────────────────────────────────────────────────────────

_FILES_PER_PAGE = 15


def _still_active(file_hash: str) -> bool:
    """Правда ли торрент ещё качается.

    Реестр активных живёт в памяти и может разойтись с Transmission (например,
    торренты удалили). Если в Transmission пусто — реестр устарел, чистим его,
    чтобы файл можно было добавить заново.
    """
    if not tr.is_active(file_hash):
        return False
    try:
        if not tr.get_all_torrents():
            tr.clear_active()
            return False
    except Exception:
        pass  # Transmission недоступен — доверяем реестру
    return tr.is_active(file_hash)


def _parse_two(raw: str) -> tuple[int, int]:
    """'<msg_id>_<n>' → (msg_id, n)."""
    a, _, b = raw.rpartition('_')
    return int(a), int(b)


def _peek(bot, call, msg_id: int) -> dict | None:
    """Получить pending-запрос или сообщить, что он устарел."""
    with _pending_lock:
        pending = _pending.get(msg_id)
    if not pending or 'files' not in pending:
        bot.answer_callback_query(call.id, 'Запрос устарел')
        return None
    return pending


def _refresh_files_kb(bot, call, msg_id: int, pending: dict) -> None:
    _save_pending()
    try:
        bot.edit_message_reply_markup(
            call.message.chat.id, call.message.message_id,
            reply_markup=_files_keyboard(msg_id, pending),
        )
    except Exception:
        pass  # Telegram ругается, если клавиатура не изменилась
    bot.answer_callback_query(call.id)


def _short(name: str, limit: int = 32) -> str:
    base = os.path.basename(name)
    return base if len(base) <= limit else base[:limit - 1] + '…'


def _files_keyboard(msg_id: int, pending: dict) -> InlineKeyboardMarkup:
    """Клавиатура выбора файлов с галочками и постраничным листанием."""
    files = pending['files']
    wanted = pending.get('wanted', set())
    pages = max(1, (len(files) + _FILES_PER_PAGE - 1) // _FILES_PER_PAGE)
    page = max(0, min(pending.get('page', 0), pages - 1))

    kb = InlineKeyboardMarkup()
    for f in files[page * _FILES_PER_PAGE:(page + 1) * _FILES_PER_PAGE]:
        mark = '✅' if f['id'] in wanted else '⬜'
        kb.add(InlineKeyboardButton(
            f"{mark} {_short(f['name'])} · {_fmt(f['size'])}",
            callback_data=f"torrent:fsel_{msg_id}_{f['id']}",
        ))

    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton('⬅️', callback_data=f'torrent:fpg_{msg_id}_{page - 1}'))
        nav.append(InlineKeyboardButton(f'{page + 1}/{pages}', callback_data=f'torrent:fpg_{msg_id}_{page}'))
        if page < pages - 1:
            nav.append(InlineKeyboardButton('➡️', callback_data=f'torrent:fpg_{msg_id}_{page + 1}'))
        kb.row(*nav)

    kb.row(
        InlineKeyboardButton('✅ Все', callback_data=f'torrent:fall_{msg_id}'),
        InlineKeyboardButton('⬜ Снять все', callback_data=f'torrent:fnone_{msg_id}'),
    )
    total = sum(f['size'] for f in files if f['id'] in wanted)
    kb.add(InlineKeyboardButton(
        f'▶️ Скачать {len(wanted)} из {len(files)} · {_fmt(total)}',
        callback_data=f'torrent:fgo_{msg_id}',
    ))
    kb.add(InlineKeyboardButton('❌ Отмена', callback_data=f'torrent:reject_{msg_id}'))
    return kb


def _start_download(bot, call, msg_id: int) -> None:
    """Применить выбор файлов, проверить место и запустить загрузку."""
    with _pending_lock:
        pending = _pending.get(msg_id)
        ready = bool(pending and 'location' in pending)
        busy = ready and pending.get('starting')
        if ready and not busy:
            pending['starting'] = True  # двойное нажатие не запустит два монитора
    if not ready:
        bot.answer_callback_query(call.id, 'Запрос устарел')
        return
    if busy:
        bot.answer_callback_query(call.id, 'Уже запускаю…')
        return
    started = False
    try:
        started = _launch(bot, call, msg_id, pending)
    finally:
        if not started:
            pending['starting'] = False  # можно поправить выбор и нажать ещё раз


def _launch(bot, call, msg_id: int, pending: dict) -> bool:
    files = pending.get('files')
    wanted = pending.get('wanted')
    folder = pending['folder']
    location = pending['location']

    if files:
        if not wanted:
            bot.answer_callback_query(call.id, 'Не выбран ни один файл', show_alert=True)
            return False
        need = sum(f['size'] for f in files if f['id'] in wanted)
        picked = f"\n🎬 Файлов: {len(wanted)} из {len(files)}"
    else:
        need = pending['size']
        picked = ''

    # Место проверяем на диске выбранной папки — папки могут быть на разных дисках
    try:
        from services.health import check_target
        check_target(location)
        if need:
            free = psutil.disk_usage(location).free
            if free < need:
                bot.answer_callback_query(
                    call.id,
                    f'❌ В «{folder}» мало места: свободно {_fmt(free)}, нужно {_fmt(need)}',
                    show_alert=True,
                )
                return False
    except OSError:
        bot.answer_callback_query(call.id, 'Диск недоступен. Проверь /health', show_alert=True)
        return False

    try:
        if files:
            unwanted = [f['id'] for f in files if f['id'] not in wanted]
            tr.set_files_wanted(pending['torrent_id'], sorted(wanted), unwanted)
        tr.resume_torrent(pending['torrent_id'])
    except Exception as e:
        bot.answer_callback_query(call.id, f'Ошибка: {e}')
        return False
    tr._watch_add(pending['torrent_id'], call.message.chat.id, pending['file_hash'], pending['name'])
    tr.mark_active(pending['file_hash'])

    with _pending_lock:
        _pending.pop(msg_id, None)
        try:
            _save_pending()
        except OSError:
            logger.exception('Pending list not saved')

    detail = f"{pending['name']} → {folder}"
    if files:
        detail += f" ({len(wanted)}/{len(files)} файлов)"
    audit(call.from_user, 'TORRENT_START', detail)

    stats = ''
    try:
        if os.path.isdir(location):
            stats = (f"\n📁 В «{folder}» уже {_fmt(_dir_size(location))}"
                     f" · свободно {_fmt(psutil.disk_usage(location).free)}")
    except OSError:
        pass

    # Торрент уже качается — следить за ним надо в любом случае, даже если Telegram
    # сейчас не дал обновить сообщение: иначе не будет ни «сохранён», ни обновления Plex
    chat_id, status_id = call.message.chat.id, call.message.message_id
    try:
        bot.edit_message_text(
            f"⏳ Загружается: {pending['name']}\n📁 Папка: {folder}{picked}{stats}\n⏳ 0%",
            chat_id, status_id,
        )
    except Exception as e:
        logger.warning(f'Could not update status message: {e}')
    tr.start_monitoring(bot, chat_id, status_id, pending['torrent_id'], pending['file_hash'])
    try:
        bot.answer_callback_query(call.id, 'Загрузка началась')
    except Exception:
        pass
    return True


# ── helpers ───────────────────────────────────────────────────────────────────

def _folder_keyboard(msg_id: int) -> InlineKeyboardMarkup:
    """Keyboard to choose the destination folder, with free space per folder."""
    kb = InlineKeyboardMarkup()
    for i, folder in enumerate(config.ALLOWED_FOLDERS):
        path = os.path.join(config.SHARED_FOLDER, folder)
        try:
            free = psutil.disk_usage(path).free
            label = f'📁 {folder} · {_free_h(free)} своб.'
        except OSError:
            label = f'📁 {folder}'
        kb.add(InlineKeyboardButton(label, callback_data=f'torrent:dest_{msg_id}_{i}'))
    kb.add(InlineKeyboardButton('❌ Отмена', callback_data=f'torrent:reject_{msg_id}'))
    return kb


def _free_h(n: int) -> str:
    gb = n / 1024 ** 3
    return f'{gb / 1024:.1f} ТБ' if gb >= 1024 else f'{gb:.0f} ГБ'


def _dir_size(path: str) -> int:
    total = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d != '.disper-trash']
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def _hash_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def _fmt(b: int) -> str:
    if b >= 1024 ** 3:
        return f'{b / 1024 ** 3:.2f} GB'
    if b >= 1024 ** 2:
        return f'{b / 1024 ** 2:.0f} MB'
    return f'{b / 1024:.0f} KB'
