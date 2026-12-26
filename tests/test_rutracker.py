"""Offline regression tests. No Telegram, tracker or Docker connection required."""
import os
import unittest
from unittest.mock import Mock, patch

import requests

with patch.dict(os.environ, TELEGRAM_TOKEN='test', TELEGRAM_CHAT_ID='1', CREATOR_IDS='1',
                TRANSMISSION_HOST='localhost', TRANSMISSION_USER='test', TRANSMISSION_PASSWORD='test'):
    from services import rutracker as rt
    from services import flaresolverr as fs


def response(body, code=200):
    return Mock(content=body.encode('cp1251'), status_code=code, headers={},
                url='https://example.org/forum/tracker.php')


SIGNED_IN = response('<a id="logged-in-username">Tester</a>')
EXPIRED = response('<input name="login_username">')
CHALLENGE = response('Just a moment', 403)


class Recovery(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(rt, '_state', {
            'cookies': [{'name': 'bb_session', 'value': 'original'}]}))
        self.enterContext(patch.object(rt, '_login', {}))
        self.enterContext(patch.object(rt, '_persist'))
        self.enterContext(patch.multiple(rt.config, RUTRACKER_USER='Tester', RUTRACKER_PASSWORD='test'))
        self.request = self.enterContext(patch.object(requests.Session, 'request'))
        self.solve = self.enterContext(patch.object(fs, 'solve'))

    def test_retry_cloudflare_preserves_account(self):
        self.request.side_effect = [CHALLENGE, SIGNED_IN]
        self.solve.side_effect = [fs.ChallengeTimeout(), {
            'cookies': [{'name': 'cf_clearance', 'value': 'pass'},
                        {'name': 'bb_session', 'value': 'guest'}], 'user_agent': 'ua'}]
        progress = []
        self.assertEqual(rt.verify_login(progress.append), 'Tester')
        self.assertEqual(self.solve.call_count, 2)
        self.assertEqual(rt._session().cookies.get('bb_session'), 'original')
        self.assertEqual(rt._session().cookies.get('cf_clearance'), 'pass')
        self.assertEqual(len(progress), 3)

    def test_two_timeouts_stop(self):
        self.request.return_value = CHALLENGE
        self.solve.side_effect = fs.ChallengeTimeout()
        with self.assertRaisesRegex(rt.RuTrackerError, 'Cloudflare'):
            rt.search('film')
        self.assertEqual(self.solve.call_count, 2)
        self.assertEqual(rt.logged_in_as(), 'Tester')

    def test_repeat_original_search(self):
        self.request.side_effect = [EXPIRED, response('form'), SIGNED_IN, SIGNED_IN]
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
        self.request.side_effect = [EXPIRED, response('form'), SIGNED_IN, EXPIRED]
        with self.assertRaises(rt.NeedLogin):
            rt.download('12')
        self.assertEqual(self.request.call_count, 4)

    def test_unknown_page_does_not_log_out(self):
        self.request.return_value = response('Maintenance')
        with self.assertRaisesRegex(rt.RuTrackerError, 'проверить'):
            rt.verify_login()
        self.assertEqual(rt.logged_in_as(), 'Tester')

    def test_bad_password_stops(self):
        self.request.side_effect = [EXPIRED, response('form'),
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
                                    response('form'), SIGNED_IN, SIGNED_IN]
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
