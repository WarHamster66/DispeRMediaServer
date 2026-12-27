"""RuTracker: страницы результатов поиска, скачивание и вход на сайт (/rutracker)."""
import html
import io
import logging
import secrets
import threading
import time
from datetime import datetime

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from core import config, steps
from core.audit import audit
from core.auth import is_admin, is_authorized
from handlers import credentials, rt_window, torrent
from services import freedomist, rutracker, metadata, plex

logger = logging.getLogger(__name__)

# token → {query, results, ts}
_searches: dict[str, dict] = {}
_lock = threading.Lock()
_PER_PAGE = 8
_TTL = 2 * 3600
_CAPTCHA_TRIES = 3


def register(bot) -> None:
    bot.message_handler(commands=['rutracker'])(lambda m: _cmd_rutracker(bot, m))
    bot.message_handler(commands=['index'])(lambda m: _index(bot, m))
    bot.callback_query_handler(func=lambda c: c.data.startswith('rt:'))(lambda c: _callback(bot, c))


def _thread(target, *args, name: str = 'RuTracker') -> None:
    threading.Thread(target=target, args=args, name=name, daemon=True).start()


def need_login_text() -> str:
    if not rutracker.is_configured():
        return ('🔎 Поиск по RuTracker ещё не настроен.\n'
                'Администратор: /rutracker — указать аккаунт (в личке с ботом).')
    return '🔑 Нужно войти на RuTracker: /rutracker'


def _index_button(kb, query):
    kb.add(InlineKeyboardButton('🔍 Искать в @torrents_2_bot', url=freedomist.chat_link(query)))
    return kb


def _index(bot, message):
    if not is_authorized(message.from_user.id):
        return
    if message.chat.type != 'private':
        bot.reply_to(message, 'Открой личный чат и напиши /index с названием.')
        return
    query = ' '.join((message.text or '').split()[1:])
    if not query or not config.FREEDOMIST_KEY:
        hint = 'Напиши /index и название. Например, /index Ubuntu.\n' if not query else ''
        if not config.FREEDOMIST_KEY:
            hint += ('Прямой доступ к API не настроен. Открой @torrents_2_bot и отправь запрос. '
                     'Нажми /m_… под нужной раздачей и перешли сюда её карточку с magnet-ссылкой.')
        bot.reply_to(message, hint, reply_markup=_index_button(InlineKeyboardMarkup(), query))
        return
    status = bot.reply_to(message, '🔍 Ищу в индексе Freedomist…')
    _thread(_index_results, bot, message.chat.id, status.message_id, query, name='IndexSearch')


def _index_results(bot, chat, mid, query):
    try:
        rows, total = freedomist.search(query)
    except freedomist.IndexErrorResponse as exc:
        _edit(bot, chat, mid, str(exc), _index_button(InlineKeyboardMarkup(), query))
        return
    if not rows:
        _edit(bot, chat, mid, 'Freedomist не нашёл совпадений.')
        return
    token = add_results(query, rows, note=f'Всего в индексе по запросу — {total}. Дата означает обновление индекса.')
    show_page(bot, chat, mid, token, 0)


def browser_keyboard(query='', *, topic='', kb=None):
    """Пользователь открывает свой браузер. Данные аккаунта бота в ссылку не входят."""
    url = rutracker.browser_url(query, topic=topic)
    if not url:
        return kb
    title = 'Открыть раздачу' if topic else 'Открыть поиск' if query else 'Открыть RuTracker'
    if kb is None:
        kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton(f'🌐 {title} в браузере', url=url))
    if query:
        _index_button(kb, query)
    rt_window.button(kb, query, topic)
    return kb


BROWSER_HINT = 'Пришли .torrent, magnet-ссылку или перешли карточку с magnet из @torrents_2_bot.'


# ── результаты поиска (сам поиск — handlers/search.py) ────────────────────────

def add_results(query: str, results: list[dict], back: str = '', note: str = '') -> str:
    """Запомнить результаты, вернуть token для show_page(). back — callback кнопки «назад»."""
    token = secrets.token_hex(4)
    with _lock:
        now = time.time()
        for k, v in list(_searches.items()):
            if now - v['ts'] > _TTL:
                _searches.pop(k, None)
        _searches[token] = {'query': query, 'results': results, 'back': back, 'note': note, 'ts': now}
    return token


FILTERS = {'res': ['Все', '4K', '1080p', '720p', 'SD'],
           'audio': ['Все переводы', 'Дубляж', 'Озвучка']}


def filtered(found):
    rows = []
    for idx, row in enumerate(found['results']):
        desc = rutracker.describe(row['title'])
        res, audio = found.get('res', 0), found.get('audio', 0)
        if res and desc['res'] != FILTERS['res'][res]:
            continue
        if audio == 1 and desc['audio'] != 'дубляж':
            continue
        if audio == 2 and desc['audio'] in ('дубляж', ''):
            continue
        rows.append((idx, row))
    return sorted(rows, key=lambda x: x[1]['size'] if found.get('size') else -x[1]['seeders'])


def _card(bot, chat, token, idx):
    try:
        row = _searches[token]['results'][idx]
        desc = rutracker.describe(row['title'])
        item = metadata.card(desc['name'], desc['year'])
        text = row['title'][:600]
        image = None
        if item:
            text = (f"🎬 {item['title']} ({item['year'] or '—'}) · ★ {item['rating'] or '—'}\n"
                    f"{'Есть в Plex' if item['source'] == 'Plex' else 'Данные TMDB'}\n\n"
                    f"{item.get('summary') or ''}")[:950]
            try:
                image = metadata.cover(item)
            except Exception:
                pass
        else:
            text += '\n\nНет дополнительных данных в Plex или TMDB.'
        if image:
            try:
                bot.send_photo(chat, io.BytesIO(image), caption=text)
                return
            except Exception:
                pass
        bot.send_message(chat, text)
    except Exception:
        bot.send_message(chat, 'Не удалось получить карточку фильма.')


def show_page(bot, chat_id: int, message_id: int, token: str, page: int) -> None:
    with _lock:
        found = _searches.get(token)
    if not found:
        _edit(bot, chat_id, message_id, '⌛ Результаты устарели — повтори поиск.')
        return
    rows = filtered(found)
    results = [r for _, r in rows]
    pages = (len(results) + _PER_PAGE - 1) // _PER_PAGE
    page = max(0, min(page, pages - 1))
    first = page * _PER_PAGE
    chunk = results[first:first + _PER_PAGE]

    source = 'Freedomist' if found['results'] and 'magnet_key' in found['results'][0] else 'RuTracker'
    lines = [f'🔎 <b>{html.escape(found["query"])}</b> — {source}, {_plural(len(results), "раздача", "раздачи", "раздач")}',
             '<i>Сортировка: ' + ('по размеру ↑' if found.get('size') else 'по сидам ↓') + '</i>', '']
    for i, r in enumerate(chunk, start=first + 1):
        lines += [_format(i, r), '']
    if not results:
        lines.append('Совпадений нет. Измени фильтры.')
    elif not results[0].get('manual'):
        lines.append('Выбери номер для загрузки или карточки фильма.')
    if found.get('note'):
        lines.append(html.escape(found['note']))

    kb = InlineKeyboardMarkup(row_width=4)
    for action, icon in [('d', '⬇️'), ('info', '🎬')]:
        if chunk:
            kb.add(*[InlineKeyboardButton(f'{icon} {i+1}', callback_data=f'rt:{action}_{token}_{rows[i][0]}')
                     for i in range(first, first+len(chunk))])
    for field, labels in FILTERS.items():
        kb.row(*[InlineKeyboardButton(('✓ ' if found.get(field, 0) == i else '') + label,
                                      callback_data=f'rt:filter_{token}_{field}_{i}')
                 for i, label in enumerate(labels)])
    kb.row(InlineKeyboardButton('⇅ По сидам' if found.get('size') else '⇅ По размеру',
                                callback_data=f'rt:filter_{token}_size_{int(not found.get("size"))}'))
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton('◀️', callback_data=f'rt:p_{token}_{page - 1}'))
        nav.append(InlineKeyboardButton(f'стр. {page + 1}/{pages}', callback_data='rt:n'))
        if page < pages - 1:
            nav.append(InlineKeyboardButton('▶️', callback_data=f'rt:p_{token}_{page + 1}'))
        kb.row(*nav)
    last = [InlineKeyboardButton('✖️ Закрыть', callback_data='rt:x')]
    if found.get('back'):
        last.insert(0, InlineKeyboardButton('↩️ Назад', callback_data=found['back']))
    kb.row(*last)
    _edit(bot, chat_id, message_id, '\n'.join(lines), kb, html_mode=True)


def _format(i: int, r: dict) -> str:
    """Одна раздача — 4 строки: название, качество, размер/сиды/скорость, дата/раздел."""
    d = rutracker.describe(r['title'])
    name = d['name']
    if d['year'] and d['year'] not in name:
        name += f" ({d['year']})"
    if len(name) > 80:
        name = name[:77] + '…'
    quality = ' · '.join(x for x in (d['res'], d['source'], d['hdr'], d['audio']) if x) or 'качество не указано'
    tv = ', '.join(x for x in (f"сезон {d['season']}" if d['season'] else '',
                               f"серии {d['episodes']}" if d['episodes'] else '') if x)
    date = datetime.fromtimestamp(r['date']).strftime('%d.%m.%Y') if r['date'] else '—'
    forum = r['forum'] if len(r['forum']) <= 45 else r['forum'][:44] + '…'
    return '\n'.join([
        f'<b>{i}. {html.escape(name)}</b>',
        f'🎞 {html.escape(quality)}' + (f'  📺 {html.escape(tv)}' if tv else ''),
        f"📦 {_size(r['size'])} · 🟢 {_plural(r['seeders'], 'сид', 'сида', 'сидов')} · {rutracker.speed(r['seeders'])}",
        f'📅 {date} · {html.escape(forum)}',
    ])


def _size(n: int) -> str:
    if n >= 1024 ** 3:
        return f'{n / 1024 ** 3:.1f} ГБ'
    return f'{n / 1024 ** 2:.0f} МБ' if n else '? ГБ'


def _plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        word = one
    elif 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        word = few
    else:
        word = many
    return f'{n} {word}'


def _download(bot, chat_id: int, message_id: int, user, token: str, idx: int, confirmed=False) -> None:
    with _lock:
        found = _searches.get(token)
    if not found or idx >= len(found['results']):
        bot.send_message(chat_id, '⌛ Результаты устарели — повтори поиск.')
        return
    r = found['results'][idx]
    if not confirmed:
        d = rutracker.describe(r['title'])
        try:
            hit = plex.match(d['name'], d['year'])
            warning = f"В Plex уже есть «{hit['title']}» ({hit['year'] or '—'})." if hit else ''
        except Exception:
            warning = 'Не удалось проверить наличие в Plex.'
        if warning:
            kb = InlineKeyboardMarkup()
            kb.row(InlineKeyboardButton('Всё равно скачать', callback_data=f'rt:force_{token}_{idx}'),
                   InlineKeyboardButton('Отмена', callback_data='rt:x'))
            bot.send_message(chat_id, warning + ' Продолжить?', reply_markup=kb)
            return
    if r.get('manual'):
        rt_window.submit(bot, chat_id, found['query'], r['id'])
        return
    if 'magnet_key' in r:
        with _lock:
            already_requested = r.get('requested')
            r['requested'] = True
        if already_requested:
            bot.send_message(chat_id, 'Эта ссылка уже запрошена. Для новой ссылки повтори /index.')
            return
        try:
            link = freedomist.magnet(r['magnet_key'])
        except freedomist.IndexErrorResponse as exc:
            bot.send_message(chat_id, f'⚠️ {exc} Повтори поиск через /index.')
            return
        torrent.offer_magnet(bot, chat_id, user, link, reply_to=message_id)
        return
    try:
        data = rutracker.download(r['id'])
    except rutracker.SiteCheckFailed as e:
        bot.send_message(chat_id, f'⚠️ RuTracker: {e}\n{BROWSER_HINT}',
                         reply_markup=browser_keyboard(topic=r['id']))
        return
    except rutracker.NeedLogin as e:
        bot.send_message(chat_id, f"🔑 RuTracker: {e}")
        return
    except Exception as e:
        logger.warning(f'RuTracker .torrent download failed ({r["id"]}): {e}')
        try:  # запасной путь — magnet со страницы раздачи
            torrent.offer_magnet(bot, chat_id, user, rutracker.magnet(r['id']), reply_to=message_id)
        except Exception:
            bot.send_message(chat_id, f'⚠️ Не удалось скачать торрент: {e}')
        return
    torrent.offer_torrent_bytes(bot, chat_id, user, data, reply_to=message_id)


# ── /rutracker: аккаунт и вход ────────────────────────────────────────────────

def start_login_reminder(bot) -> None:
    """Аккаунт указан, а входа нет (например, сразу после установки) — прислать
    админам кнопку «Войти». Капчу сами не шлём: бот принял бы следующее
    сообщение за код с картинки."""
    _thread(_remind_login, bot, name='RuTrackerReminder')


def _remind_login(bot) -> None:
    time.sleep(25)  # даём подняться сети
    if not rutracker.is_configured() or rutracker.logged_in_as():
        return
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton('🔑 Войти на RuTracker', callback_data='rt:login'))
    for admin_id in config.ADMIN_IDS:
        try:
            bot.send_message(admin_id, f'🔎 RuTracker: аккаунт {config.RUTRACKER_USER} указан, но вход '
                                       'не выполнен — без него поиск не работает.', reply_markup=kb)
        except Exception as e:
            logger.warning(f'RuTracker login reminder to {admin_id} failed: {e}')


def _cmd_rutracker(bot, message) -> None:
    uid = message.from_user.id
    if not is_authorized(uid):
        bot.reply_to(message, 'Нет доступа.')
        return
    if not rutracker.is_configured():
        if is_admin(uid):
            _ask_account(bot, message.chat.id, message.chat.type, uid)
        else:
            bot.reply_to(message, '🔑 Аккаунт RuTracker ещё не указан — это делает администратор: /rutracker')
        return
    kb = InlineKeyboardMarkup()
    if is_admin(uid):
        kb.add(InlineKeyboardButton('✏️ Сменить аккаунт', callback_data='rt:acc'))
    if rutracker.logged_in_as():
        status = bot.reply_to(message, '🔎 Проверяю вход на сайте RuTracker…')
        _thread(_verify_login, bot, message.chat.id, status.message_id, kb, name='RuTrackerCheck')
        return
    if is_admin(uid):
        bot.reply_to(message, f'Аккаунт RuTracker: {config.RUTRACKER_USER}. Вхожу…', reply_markup=kb)
    _thread(_login_flow, bot, message.chat.id, message.from_user, 1, name='RuTrackerLogin')


def _verify_login(bot, chat_id, message_id, kb, saved=False):
    def progress(text):
        _edit(bot, chat_id, message_id, f'RuTracker — {text}', browser_keyboard())

    try:
        who = rutracker.verify_login(progress)
        text = (f'✅ RuTracker подтвердил вход ({who}).\n'
                'Для поиска просто напиши боту название фильма или сериала.')
        if saved:
            text += '\nПроверена текущая сессия. Сохранённый пароль понадобится при следующем входе.'
    except Exception as e:
        logger.warning('RuTracker login check failed: %s', e)
        text = f'⚠️ RuTracker: {e}'
        if isinstance(e, rutracker.SiteCheckFailed):
            browser_keyboard(kb=kb)
    kb.add(InlineKeyboardButton('🔄 Проверить вход' if rutracker.logged_in_as() else '🔑 Войти',
                                callback_data='rt:login'))
    _edit(bot, chat_id, message_id, text, kb)


def _ask_account(bot, chat_id: int, chat_type: str, user_id: int) -> None:
    credentials.ask(
        bot, chat_id, chat_type, user_id, site='RuTracker',
        login_prompt='👤 Логин (имя пользователя) на RuTracker?',
        keys=('RUTRACKER_USER', 'RUTRACKER_PASSWORD'),
        comment='RuTracker — поиск раздач в боте (вход: /rutracker)',
        on_saved=lambda m, login, changed, note: _account_saved(bot, m, login, changed, note))


def _account_saved(bot, message, login: str, changed: bool, note: str) -> None:
    chat_id = message.chat.id
    if changed:
        rutracker.forget_session()  # прежний вход был под другим аккаунтом
    audit(message.from_user, 'RUTRACKER_ACCOUNT', login)
    if rutracker.logged_in_as():
        bot.send_message(chat_id, f'Данные аккаунта {login} сохранены.{note}')
        status = bot.send_message(chat_id, '🔎 Проверяю текущую сессию на RuTracker…')
        kb = InlineKeyboardMarkup()
        kb.add(InlineKeyboardButton('✏️ Сменить аккаунт', callback_data='rt:acc'))
        _thread(_verify_login, bot, chat_id, status.message_id, kb, True, name='RuTrackerCheck')
        return
    bot.send_message(chat_id, f'✅ Аккаунт {login} сохранён в .env. Вхожу на RuTracker…{note}')
    _thread(_login_flow, bot, chat_id, message.from_user, 1, name='RuTrackerLogin')


def _login_flow(bot, chat_id: int, user, attempt: int) -> None:
    """Открыть вход; если сайт просит капчу — прислать картинку и ждать код."""
    try:
        image = rutracker.start_login(lambda text: bot.send_message(chat_id, text, reply_markup=browser_keyboard()))
    except Exception as e:
        rutracker.report_error(e)
        bot.send_message(chat_id, f'⚠️ RuTracker: {e}', reply_markup=browser_keyboard())
        return
    if image is None:
        _finish_login(bot, chat_id, user, '', attempt)  # капча не нужна
        return
    msg = bot.send_photo(chat_id, io.BytesIO(image),
                         caption='🔑 Вход на RuTracker: напиши в ответ код с картинки.')
    bot.clear_step_handler_by_chat_id(chat_id)
    steps.wait_reply(bot, msg, lambda m: _captcha_reply(bot, m, attempt))


def _captcha_reply(bot, message, attempt: int) -> None:
    text = (message.text or '').strip()
    if text.startswith('/'):
        bot.process_new_messages([message])  # передумал и прислал команду
        return
    if not is_authorized(message.from_user.id):
        return
    if not text:
        bot.reply_to(message, 'Нужен код с картинки текстом. Начать заново: /rutracker')
        return
    _finish_login(bot, message.chat.id, message.from_user, text, attempt)


def _finish_login(bot, chat_id: int, user, code: str, attempt: int) -> None:
    try:
        name = rutracker.finish_login(code)
    except rutracker.BadCaptcha as e:
        rutracker.report_error(e)
        if attempt < _CAPTCHA_TRIES:
            bot.send_message(chat_id, f'❌ {e} — вот новая картинка.')
            _thread(_login_flow, bot, chat_id, user, attempt + 1, name='RuTrackerLogin')
        else:
            bot.send_message(chat_id, '❌ Код снова не подошёл. Попробуй позже: /rutracker')
        return
    except rutracker.BadCredentials as e:
        rutracker.report_error(e)
        kb = None
        if user and is_admin(user.id):
            kb = InlineKeyboardMarkup()
            kb.add(InlineKeyboardButton('✏️ Ввести логин и пароль заново', callback_data='rt:acc'))
        bot.send_message(chat_id, f'❌ RuTracker: {e} ({config.RUTRACKER_USER}).', reply_markup=kb)
        return
    except Exception as e:
        rutracker.report_error(e)
        bot.send_message(chat_id, f'⚠️ Не получилось войти на RuTracker: {e}', reply_markup=browser_keyboard())
        return
    if user:
        audit(user, 'RUTRACKER_LOGIN', name)
    bot.send_message(chat_id, f'✅ Вошёл на RuTracker ({name}).\n'
                              'Теперь просто напиши боту название фильма или сериала — найду.')


# ── callbacks ─────────────────────────────────────────────────────────────────

def _callback(bot, call) -> None:
    if not is_authorized(call.from_user.id):
        bot.answer_callback_query(call.id, 'Нет доступа')
        return
    data = call.data[len('rt:'):]
    chat_id = call.message.chat.id
    msg_id = call.message.message_id

    if data.startswith('filter_'):
        _, token, field, idx = data.split('_')
        bot.answer_callback_query(call.id)
        with _lock:
            if token in _searches and field in (*FILTERS, 'size'):
                _searches[token][field] = int(idx)
        show_page(bot, chat_id, msg_id, token, 0)
    elif data.startswith('info_'):
        _, token, idx = data.split('_')
        bot.answer_callback_query(call.id, 'Открываю карточку…')
        _thread(_card, bot, chat_id, token, int(idx))
    elif data.startswith(('d_', 'force_')):
        _, token, idx = data.split('_', 2)
        bot.answer_callback_query(call.id, 'Скачиваю торрент…')
        _thread(_download, bot, chat_id, msg_id, call.from_user, token, int(idx), data.startswith('force_'), name='RuTrackerDownload')
    elif data.startswith('p_'):
        _, token, page = data.split('_', 2)
        bot.answer_callback_query(call.id)
        show_page(bot, chat_id, msg_id, token, int(page))
    elif data == 'n':
        bot.answer_callback_query(call.id)
    elif data == 'x':
        bot.answer_callback_query(call.id)
        try:
            bot.delete_message(chat_id, msg_id)
        except Exception:
            pass
    elif data == 'login':
        bot.answer_callback_query(call.id)
        if rutracker.logged_in_as():
            kb = InlineKeyboardMarkup()
            if is_admin(call.from_user.id):
                kb.add(InlineKeyboardButton('✏️ Сменить аккаунт', callback_data='rt:acc'))
            _edit(bot, chat_id, msg_id, '🔎 Проверяю текущую сессию на RuTracker…')
            _thread(_verify_login, bot, chat_id, msg_id, kb, name='RuTrackerCheck')
            return
        try:
            bot.edit_message_reply_markup(chat_id, msg_id, reply_markup=None)
        except Exception:
            pass
        _thread(_login_flow, bot, chat_id, call.from_user, 1, name='RuTrackerLogin')
    elif data == 'acc':
        if not is_admin(call.from_user.id):
            bot.answer_callback_query(call.id, 'Только для администратора', show_alert=True)
            return
        bot.answer_callback_query(call.id)
        try:
            bot.edit_message_reply_markup(chat_id, msg_id, reply_markup=None)
        except Exception:
            pass
        _ask_account(bot, chat_id, call.message.chat.type, call.from_user.id)
    else:
        bot.answer_callback_query(call.id, 'Неизвестное действие')


def _edit(bot, chat_id: int, message_id: int, text: str, kb=None, html_mode: bool = False) -> None:
    try:
        bot.edit_message_text(text, chat_id, message_id, reply_markup=kb,
                              parse_mode='HTML' if html_mode else None)
    except Exception as e:
        if 'message is not modified' not in str(e):
            logger.warning(f'edit_message_text failed: {e}')
