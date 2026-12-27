"""Offline regression tests. No Telegram, tracker or Docker connection required."""
import os
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests

with patch.dict(os.environ, TELEGRAM_TOKEN='test', TELEGRAM_CHAT_ID='1', CREATOR_IDS='1',
                TRANSMISSION_HOST='localhost', TRANSMISSION_USER='test', TRANSMISSION_PASSWORD='test'):
    from services import rutracker as rt
    from services import flaresolverr as fs
    from services import health
    from handlers import rutracker as ui, search


def response(body, code=200):
    return Mock(content=body.encode('cp1251'), status_code=code, headers={},
                url='https://example.org/forum/tracker.php')


SIGNED_IN = response('<a id="logged-in-username">Tester</a>')
EXPIRED = response('<input name="login_username">')
CHALLENGE = response('Just a moment', 403)


class Recovery(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(rt, '_state', {
            'name': 'Tester', 'cookies': [{'name': 'bb_session', 'value': 'original'}]}))
        self.enterContext(patch.object(rt, '_login', {}))
        self.persist = self.enterContext(patch.object(rt, '_persist'))
        self.enterContext(patch.multiple(health, _states={}, _failures={}))
        self.enterContext(patch.multiple(rt.config, RUTRACKER_USER='Tester', RUTRACKER_PASSWORD='test',
                                         RUTRACKER_URL='https://example.org/'))
        self.request = Mock()

        def send(session, method, url, **kwargs):
            result = self.request(method, url, **kwargs)
            if method == 'POST' and result is SIGNED_IN:
                session.cookies.set('bb_session', 'renewed')
            return result

        self.enterContext(patch.object(requests.Session, 'request', send))
        self.solve = self.enterContext(patch.object(fs, 'solve'))

    def test_router_mode_skips_proxy_for_tracker_and_browser_only(self):
        proxy = 'socks5h://user:pass@proxy.example:1080'
        with patch.multiple(rt.config, PROXY_URL=proxy, RUTRACKER_USE_PROXY=False), \
                patch.dict(os.environ, HTTPS_PROXY='http://proxy.example:3128'), \
                patch.object(fs.socks_bridge, '_ensure_running') as bridge, \
                patch.object(fs._session, 'post') as post, rt._session() as session:
            settings = session.merge_environment_settings('https://example.org/', {}, None, None, None)
            self.assertFalse(settings['proxies'])
            post.return_value.json.return_value = {'status': 'ok'}
            REAL_SOLVE('https://example.org/')
            self.assertNotIn('proxy', post.call_args.kwargs['json'])
            bridge.assert_not_called()
            self.assertEqual(rt.config.PROXY_URL, proxy)

    def test_proxy_mode_keeps_both_clients_on_configured_proxy(self):
        proxy = 'socks5h://proxy.example:1080'
        with patch.multiple(rt.config, PROXY_URL=proxy, RUTRACKER_USE_PROXY=True), \
                patch.object(fs._session, 'post') as post, rt._session() as session:
            self.assertEqual(session.proxies, {'http': proxy, 'https': proxy})
            post.return_value.json.return_value = {'status': 'ok'}
            REAL_SOLVE('https://example.org/')
            self.assertEqual(post.call_args.kwargs['json']['proxy'], {'url': 'socks5://proxy.example:1080'})

    def test_cloudflare_preserves_account(self):
        self.request.side_effect = [CHALLENGE, SIGNED_IN]
        self.solve.return_value = {
            'cookies': [{'name': 'cf_clearance', 'value': 'pass'},
                        {'name': 'bb_session', 'value': 'guest'}], 'user_agent': 'ua'}
        progress = []
        self.assertEqual(rt.verify_login(progress.append), 'Tester')
        self.assertEqual(self.solve.call_count, 1)
        self.assertEqual(rt._session().cookies.get('bb_session'), 'original')
        self.assertEqual(rt._session().cookies.get('cf_clearance'), 'pass')
        self.assertEqual(len(progress), 2)

    def test_timeout_backoff_allows_normal_site_recovery(self):
        self.request.side_effect = [CHALLENGE, CHALLENGE, SIGNED_IN, CHALLENGE]
        self.solve.side_effect = fs.ChallengeTimeout()
        with self.assertRaisesRegex(rt.SiteCheckFailed, 'Cloudflare'):
            rt.search('film')
        with self.assertRaisesRegex(rt.SiteCheckFailed, 'время сервера'):
            rt.verify_login()
        self.assertEqual(self.solve.call_count, 1)
        self.assertEqual(self.solve.call_args.kwargs['timeout_ms'], 75000)
        self.assertIn('вход не проверен', health.text())
        self.assertEqual(rt.logged_in_as(), 'Tester')
        self.assertEqual(rt.verify_login(), 'Tester')
        self.assertTrue(health._states['RuTracker']['ok'])
        rt._state['challenge_failed'] -= rt._CHECK_COOLDOWN
        with self.assertRaises(rt.SiteCheckFailed):
            rt.verify_login()
        self.assertEqual(self.solve.call_count, 2)

    def test_health_never_sends_password_or_mutates_cookies(self):
        redirect = response('', 302)
        redirect.headers['Location'] = '/forum/login.php?redirect=tracker.php'
        self.request.side_effect = [CHALLENGE, SIGNED_IN, redirect, EXPIRED, requests.Timeout()]
        for expected, text in [(None, '403'), (True, 'подтверждён'), (False, '/rutracker'),
                               (False, '/rutracker'), (False, 'Timeout')]:
            ok, detail = rt.probe_status()
            self.assertIs(ok, expected)
            self.assertIn(text, detail)
        self.assertEqual(self.request.call_count, 5)
        for call in self.request.call_args_list:
            self.assertEqual(call.args[0], 'GET')
            self.assertFalse(call.kwargs['allow_redirects'])
        self.solve.assert_not_called()
        self.persist.assert_not_called()

    def test_health_keeps_actual_timeout_visible_during_cooldown(self):
        rt._state['challenge_failed'] = rt.time.time()
        self.request.return_value = CHALLENGE
        ok, detail = rt.probe_status()
        self.assertIs(ok, False)
        self.assertIn('Таймаут', detail)
        self.solve.assert_not_called()

    def test_reentering_account_checks_site_before_success(self):
        bot = Mock()
        message = SimpleNamespace(chat=SimpleNamespace(id=1), from_user=SimpleNamespace(id=11))
        self.request.return_value = CHALLENGE
        self.solve.side_effect = fs.ChallengeTimeout()
        with patch.object(ui, 'audit'), patch.object(ui, '_thread', lambda fn, *args, **kw: fn(*args)):
            ui._account_saved(bot, message, 'Tester', False, '')
        self.assertEqual(self.request.call_count, 1)
        self.assertNotIn('Вход уже выполнен', str(bot.send_message.call_args_list))
        self.assertIn('Вход не проверен', bot.edit_message_text.call_args.args[0])
        self.assertEqual(rt.logged_in_as(), 'Tester')
        self.persist.assert_not_called()

    def test_interactive_health_updates_stale_failure_without_background_site_requests(self):
        health.observe('RuTracker', False, 'Старая ошибка')
        self.request.side_effect = [CHALLENGE, SIGNED_IN]
        with patch.object(health, '_probe'), patch.object(health.config, 'CUSTOM_SERVICES', []):
            health.check(Mock())
            self.request.assert_not_called()
            health.check(Mock(), interactive=True)
            self.assertIn('⚪ RuTracker', health.text())
            self.assertIn('Cloudflare (HTTP 403)', health.text())
            self.assertIn('Старая ошибка', health._states['RuTracker']['last_fail'])
            health.check(Mock(), interactive=True)
            self.assertIn('🟢 RuTracker', health.text())
            self.assertIn('Вход подтверждён сайтом', health.text())
        self.solve.assert_not_called()

    def test_no_session_prompts_for_login_in_bot(self):
        rt._state.pop('name')
        bot = Mock()
        with patch.object(search.lostfilm, 'logged_in_as', return_value=None):
            search._start(bot, Mock(), 'Зверополис')
        self.assertIn('/rutracker', bot.reply_to.call_args.args[1])
        self.assertIsNone(bot.reply_to.call_args.kwargs.get('reply_markup'))
        self.request.assert_not_called()

    def test_blocked_download_reports_error_without_repeating_request(self):
        bot = Mock()
        found = {'t': {'results': [{'title': 'Test', 'id': '123'}]}}
        self.request.return_value = CHALLENGE
        self.solve.side_effect = fs.ChallengeTimeout()
        with patch.object(ui, '_searches', found):
            ui._download(bot, 1, 2, None, 't', 0, confirmed=True)
        self.assertEqual(self.request.call_count, 1)
        self.assertIn('Таймаут', bot.send_message.call_args.args[1])
        self.assertIsNone(bot.send_message.call_args.kwargs.get('reply_markup'))

    def test_unexpected_before_login_no_password(self):
        for page in [response('Maintenance'), response('Access denied', 403)]:
            self.request.return_value = page
            with self.assertRaisesRegex(rt.RuTrackerError, 'Пароль не отправлялся'):
                rt.start_login()
        self.assertEqual([x.args[0] for x in self.request.call_args_list], ['GET', 'GET'])
        self.assertFalse(rt._login)

    def test_login_without_session_not_saved(self):
        rt.forget_session()
        self.request.side_effect = [EXPIRED, response('<a id="logged-in-username">Tester</a>')]
        rt.start_login()
        with self.assertRaisesRegex(rt.RuTrackerError, 'Сайт не выдал сессию'):
            rt.finish_login()
        self.assertIsNone(rt.logged_in_as())

    def test_search_error_keeps_only_in_bot_controls(self):
        bot = Mock()
        s = dict(query='Зверополис & 2', shows=[], rt='Ошибка <403>', use_rt=True,
                 note='', lock=threading.RLock())
        for shows in [[], [dict(show='Show', link='/series/Show')]]:
            s['shows'] = shows
            search._show_first(bot, 1, 2, 'test', s)
            call = bot.edit_message_text.call_args
            self.assertIn('&lt;403&gt;', call.args[0])
            kb = call.kwargs.get('reply_markup')
            if shows:
                self.assertTrue(kb.keyboard)
                self.assertFalse(any(b.url for row in kb.keyboard for b in row))
            else:
                self.assertIsNone(kb)

    def test_rutracker_menu_has_only_account_actions(self):
        bot = Mock()
        message = SimpleNamespace(chat=SimpleNamespace(id=1), from_user=SimpleNamespace(id=11))
        self.request.return_value = SIGNED_IN
        with patch.object(ui, 'is_authorized', return_value=True), patch.object(ui, 'is_admin', return_value=True), \
                patch.object(ui, '_thread', lambda fn, *args, **kw: fn(*args)):
            ui._cmd_rutracker(bot, message)
        kb = bot.edit_message_text.call_args.kwargs['reply_markup']
        self.assertEqual([b.callback_data for row in kb.keyboard for b in row], ['rt:acc', 'rt:login'])
        self.assertEqual(self.request.call_count, 1)

    def test_repeat_original_search(self):
        self.request.side_effect = [EXPIRED, EXPIRED, SIGNED_IN, SIGNED_IN]
        self.assertEqual(rt.search('film'), [])
        calls = self.request.call_args_list
        self.assertEqual([c.args[0] for c in calls], ['GET', 'GET', 'POST', 'GET'])
        self.assertEqual(calls[0].args, calls[-1].args)

    def test_captcha_stops_auto_login(self):
        self.request.return_value = EXPIRED
        with patch.object(rt, 'start_login', return_value=b'image'):
            with self.assertRaisesRegex(rt.NeedLogin, '/rutracker'):
                rt.search('film')
        self.assertEqual(self.request.call_count, 1)
        self.assertIsNone(rt.logged_in_as())

    def test_repeated_expiry_stops(self):
        self.request.side_effect = [EXPIRED, EXPIRED, SIGNED_IN, EXPIRED]
        with self.assertRaises(rt.NeedLogin):
            rt.download('12')
        self.assertEqual(self.request.call_count, 4)

    def test_unknown_page_does_not_log_out(self):
        self.request.return_value = response('Maintenance')
        with self.assertRaisesRegex(rt.RuTrackerError, 'проверить'):
            rt.verify_login()
        self.assertEqual(rt.logged_in_as(), 'Tester')

    def test_bad_password_stops(self):
        self.request.side_effect = [EXPIRED, EXPIRED,
                                    response('<div class="msg-main">Ошибка пароля</div>')]
        with self.assertRaisesRegex(rt.NeedLogin, 'пароль'):
            rt.search('film')
        self.assertEqual(self.request.call_count, 3)
        self.assertIsNone(rt.logged_in_as())

    def test_service_unavailable_is_not_expired_login(self):
        self.request.return_value = response('Maintenance', 503)
        with patch.object(rt.time, 'sleep'), self.assertRaisesRegex(rt.RuTrackerError, 'HTTP 503'):
            rt.search('film')
        self.assertEqual(rt.logged_in_as(), 'Tester')
        self.solve.assert_not_called()

    def test_renewal_network_failure_can_retry(self):
        self.request.side_effect = [EXPIRED, rt.requests.Timeout(), rt.requests.Timeout(), rt.requests.Timeout(),
                                    EXPIRED, SIGNED_IN, SIGNED_IN]
        with patch.object(rt.time, 'sleep'):
            with self.assertRaisesRegex(rt.RuTrackerError, 'минуту'):
                rt.search('film')
            self.assertTrue(rt.ready())
            with self.assertRaisesRegex(rt.RuTrackerError, 'минуту'):
                rt.search('film')
            rt._state['retry_after'] = 1
            self.assertEqual(rt.search('film'), [])
            self.assertNotIn('retry_after', rt._state)

    def test_solver_deadlines(self):
        with patch.object(fs.socks_bridge, 'browser_proxy', return_value=None), \
                patch.object(fs._session, 'post') as post:
            post.return_value.json.return_value = {'status': 'error', 'message': 'Timeout after 120s'}
            # Exercise the real client independently of the mocked tracker.
            with patch.object(fs, 'solve', REAL_SOLVE):
                with self.assertRaises(fs.ChallengeTimeout):
                    fs.solve('https://example.org')
            self.assertEqual(post.call_args.kwargs['json']['maxTimeout'], 120000)
            self.assertEqual(post.call_args.kwargs['timeout'], 150)


REAL_SOLVE = fs.solve
