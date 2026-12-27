"""Без Telegram, реальных файлов, сетевых запросов и Transmission."""
import os
from contextlib import ExitStack
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from telebot import types

with patch.dict(os.environ, TELEGRAM_TOKEN='test', TELEGRAM_CHAT_ID='1', CREATOR_IDS='1',
                TRANSMISSION_HOST='localhost', TRANSMISSION_USER='test', TRANSMISSION_PASSWORD='test'):
    from handlers import rt_window as ui, rutracker, torrent
    from services import rt_window as window, freedomist as index
    from core import config


HASH = '1B' * 20
LINK = 'magnet:?xt=urn:btih:' + HASH
KEY = 'ABC123ABC123'


def message(text):
    return types.Message.de_json({'message_id': 9, 'date': 1, 'chat': {'id': 1, 'type': 'private'},
                                  'from': {'id': 1, 'is_bot': False, 'first_name': 'Test'}, 'text': text})


class Index(unittest.TestCase):
    def setUp(self):
        self.bot = Mock()
        self.http = self.enterContext(patch.object(index.requests, 'request'))
        self.enterContext(patch.multiple(config, ADMIN_IDS=[1], CREATOR_IDS=[1, 2], FREEDOMIST_KEY='sample'))
        self.enterContext(patch.object(torrent, '_cards', {}))
        self.offer = self.enterContext(patch.object(torrent, 'offer_magnet'))
        self.enterContext(patch.object(rutracker, '_searches', {}))
        self.enterContext(patch.object(ui, '_jobs', {}))

    def test_api_query_and_one_time_selection(self):
        row = dict(title='Ubuntu 24', category='Linux', tracker='rutracker', seeders=23,
                   size=1000, downloads=55, index_date='2026-01-11T00:00:00Z', magnet_key=KEY)
        res = self.http.return_value
        res.status_code = 200
        res.json.side_effect = [dict(data=[row], total=65), dict(magnet_link=LINK, infohash=HASH.lower())]
        rutracker._index_results(self.bot, 1, 2, 'Ubuntu')
        call = self.http.call_args
        self.assertEqual(call.args, ('POST', 'https://download.exfreedomist.com/api/search'))
        self.assertEqual(call.kwargs['headers']['X-API-Key'], 'sample')
        self.assertFalse(call.kwargs['allow_redirects'])
        self.assertEqual(call.kwargs['json']['order_by'], 'sd')
        reply = self.bot.edit_message_text.call_args
        self.assertIn('Freedomist', reply.args[0])
        self.assertNotIn(KEY, reply.kwargs['reply_markup'].to_json())
        token = next(iter(rutracker._searches))
        for _ in range(2):
            rutracker._download(self.bot, 1, 2, None, token, 0, confirmed=True)
        self.assertEqual(self.http.call_count, 2)
        self.assertTrue(self.http.call_args.args[1].endswith('/magnet/' + KEY))
        self.offer.assert_called_once_with(self.bot, 1, None, LINK, reply_to=2)

    def test_api_errors_and_mismatch(self):
        res = self.http.return_value
        for code in (302, 401, 403, 429, 500):
            res.status_code = code
            with self.assertRaises(index.IndexErrorResponse):
                index.search('test')
        res.status_code = 200
        res.json.return_value = dict(infohash='B' * 40, magnet_link=LINK)
        with self.assertRaises(index.IndexErrorResponse):
            index.magnet(KEY)

    def test_without_key_telegram_draft_only(self):
        with patch.object(config, 'FREEDOMIST_KEY', ''):
            rutracker._index(self.bot, message('/index test & check'))
        self.http.assert_not_called()
        btn = self.bot.reply_to.call_args.kwargs['reply_markup'].keyboard[0][0]
        self.assertEqual(btn.url, 'https://t.me/torrents_2_bot?text=test%20%26%20check')

    def test_forwarded_card_confirm_once(self):
        m = message('Раздача\n' + LINK + '&tr=https%3A%2F%2Fexample.org')
        m.entities = [NS(url=LINK)]
        self.assertTrue(torrent._is_card(m))
        torrent._card(self.bot, m)
        self.offer.assert_not_called()
        kb = self.bot.reply_to.call_args.kwargs['reply_markup']
        callback = NS(id='1', data=kb.keyboard[0][0].callback_data, message=m, from_user=NS(id=2))
        torrent._callback(self.bot, callback)
        self.offer.assert_not_called()
        callback.from_user = m.from_user
        for _ in range(2):
            torrent._callback(self.bot, callback)
        self.offer.assert_called_once_with(self.bot, 1, m.from_user, LINK, reply_to=9)

    def test_ambiguous_magnet_and_forwarded_list(self):
        self.assertFalse(torrent._is_card(message(LINK)))
        self.assertFalse(torrent._is_card(message('Обычный запрос')))
        for text in ['Скачать: /m_2b6f6a40', 'Две ссылки\n'+LINK+'\n'+LINK.replace('1B', 'CC'),
                     'Повреждено magnet:?xt=urn:btih:11']:
            m = message(text)
            self.assertTrue(torrent._is_card(m))
            torrent._card(self.bot, m)
        self.assertFalse(torrent._cards)
        self.offer.assert_not_called()

    def test_hidden_link_and_cancel(self):
        m = message('Скачать')
        m.entities = [NS(url=LINK)]
        self.assertTrue(torrent._is_card(m))
        torrent._card(self.bot, m)
        token = next(iter(torrent._cards))
        cb = NS(id='2', data='torrent:skip_' + token, message=m, from_user=m.from_user)
        torrent._callback(self.bot, cb)
        self.offer.assert_not_called()
        self.assertFalse(torrent._cards)

    def test_manual_search_owner_and_expiry(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.multiple(window, ROOT=home, REQUEST=home/'request.json'), \
                patch.object(window, 'available', return_value=True), \
                patch.object(config, 'RUTRACKER_URL', 'https://example.org/'):
            m = message('/rtbrowser test')
            m.from_user.id = 2
            ui._command(self.bot, m)
            self.assertFalse(window.REQUEST.exists())
            m.from_user.id = 1
            ui._command(self.bot, m)
            self.assertTrue(window._next_url().startswith('https://example.org/forum/tracker.php?nm=test'))
            with patch.object(window.time, 'time', return_value=window.time.time()+310):
                self.assertIsNone(window._next_url())

    def test_browser_idle_limit_is_not_a_connection_limit(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with ExitStack() as stack, patch.object(window, 'VIEW', root/'view.sock'), \
                patch.object(window, '_start') as start, patch.object(window.sp, 'run'), \
                patch.object(window.sp, 'check_output', return_value=b'test'):
            window._viewer(stack, {}, root)
            args = start.call_args_list[0].args[1]
            for flag in ('-MaxIdleTime', '-MaxDisconnectionTime'):
                self.assertEqual(args[args.index(flag) + 1], '1800')
            self.assertNotIn('-MaxConnectionTime', args)

    def test_active_search_buttons_outlive_thirty_minutes(self):
        msg = message('/rtbrowser test')
        token = ui._job('test', '')
        cb = NS(id='1', data='win:open_' + token, message=msg, from_user=msg.from_user)
        now = window.time.time()
        with patch.object(ui, 'submit') as submit:
            with patch.object(ui.time, 'time', return_value=now + 1860):
                ui._callback(self.bot, cb)
                submit.assert_called_once_with(self.bot, 1, 'test', '')
            with patch.object(ui.time, 'time', return_value=now + 7201):
                ui._callback(self.bot, cb)
                self.assertEqual(submit.call_count, 1)

    def test_manual_files(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.object(window, 'DOWNLOADS', home):
            (home/'other.txt').write_text('not a torrent')
            with self.assertRaises(ValueError):
                window.saved_file(0)
            page = home/'results.html'
            page.write_bytes(('<table id="tor-tbl"><tbody><tr><td class="tr-dl">'
                              '<a class="tLink" href="viewtopic.php?t=25">Тест</a>'
                              '</td></tr></tbody></table>').encode('cp1251'))
            rows = window.saved_file(0)[1]
            self.assertEqual((rows[0]['title'], rows[0]['id']), ('Тест', '25'))
            page.unlink()
            p = home/'test.torrent'
            p.write_bytes(b'd4:infodee')
            self.assertEqual(window.saved_file(0), (p.name, p.read_bytes()))
            with self.assertRaises(ValueError):
                window.saved_file(window.time.time()+300)
            p.write_bytes(b'Not a torrent')
            with self.assertRaises(ValueError):
                window.saved_file(0)
