"""Isolated functional checks. The filesystem, Telegram and RPC are test doubles."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from aiohttp.test_utils import TestClient, TestServer

with patch.dict(os.environ, TELEGRAM_TOKEN='test', TELEGRAM_CHAT_ID='1', CREATOR_IDS='1',
                TRANSMISSION_HOST='localhost', TRANSMISSION_USER='test', TRANSMISSION_PASSWORD='test'):
    from core import config, logfilter, steps
    from handlers import credentials, search, torrent, rutracker as ui
    from services import backup, download_history, health, lostfilm, panel, plex, series, trash
    from services import system_monitor as sm, transmission as tr
    from file_manager import file_ops, listdir_allowed


class Media(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        share = self.home / 'share'
        self.folder = share / 'TV'
        self.folder.mkdir(parents=True)
        self.enterContext(patch.multiple(config, BASE_DIR=self.home, SHARED_FOLDER=str(share), SERIES_FOLDER='TV',
                          BACKUP_DIR=str(self.home/'backups'), HISTORY_FILE=str(self.home/'history.json'),
                          USE_ALLOWED_FOLDERS=True, ALLOWED_FOLDERS=['TV'], PROTECTED_FOLDERS=['TV']))
        self.enterContext(patch.object(trash, 'INDEX', self.home/'receipts'))
        self.enterContext(patch.object(health, '_expected', set()))

    def test_expired_password_does_not_reach_search(self):
        bot = Mock()
        msg = NS(chat=NS(id=1), text='test', from_user=NS(id=1), message_id=22)
        bot.reply_to.return_value = msg
        with patch.object(steps.time, 'time', return_value=0):
            credentials._login(bot, msg, dict(user_id=1, site='Test', check=lambda _: None))
        step = bot.register_next_step_handler.call_args.args[1]
        with patch.object(steps.time, 'time', return_value=301):
            step(msg)
        bot.process_new_messages.assert_not_called()
        bot.delete_message.assert_called_once()

    def test_trash_restore_conflict(self):
        file = self.folder/'sample.mkv'
        file.write_text('movie')
        entry = trash.put(file)
        self.assertFalse(file.exists())
        self.assertEqual(listdir_allowed(str(self.folder)), [])
        file.write_text('different')
        with self.assertRaises(ValueError):
            trash.restore(entry['id'])
        self.assertEqual(file.read_text(), 'different')
        file.unlink()
        trash.restore(entry['id'])
        self.assertEqual(file.read_text(), 'movie')
        self.assertEqual(trash.entries(), [])

    def test_trash_folder_expiry_and_protection(self):
        with self.assertRaises(ValueError):
            trash.put(self.folder)
        show = self.folder/'show'
        show.mkdir()
        (show/'a').write_text('demo')
        item = trash.put(show)
        trash.cleanup()
        self.assertEqual(len(trash.entries()), 1)
        with patch.object(trash.time, 'time', return_value=item['until'] + 10):
            trash.cleanup()
        self.assertEqual(trash.entries(), [])

    def test_reject_outside_path(self):
        with self.assertRaises(ValueError):
            panel._path('../other')
        with self.assertRaises(ValueError):
            panel._path('TV/.disper-trash')

    def test_no_protected_rename(self):
        with patch('core.auth.is_authorized', return_value=True), patch.object(file_ops, '_state', {
                1: {'path': str(self.folder)}}):
            file_ops._step_rename(Mock(), NS(from_user=NS(id=1), text='other'), is_file=False)
        self.assertTrue(self.folder.exists())

    def test_history_parallel(self):
        with ThreadPoolExecutor(5) as pool:
            list(pool.map(lambda i: download_history.record_download(str(i), i, 'test'), range(15)))
        self.assertEqual(len(download_history.get_history()), 15)

    def test_backup(self):
        (self.home/'data').mkdir()
        (self.home/'data/state.json').write_text('{}')
        (self.home/'.env').write_text('sample')
        path = backup.save_backup()
        with ZipFile(path) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(z.namelist(), ['data/state.json'])
        if os.name == 'posix':
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_plex_status_and_header(self):
        response = Mock(status_code=500)
        with patch.object(config, 'PLEX_TOKEN', 'dummy'), patch.object(plex, 'sections', return_value=[{'key':'1'}]), \
                patch.object(plex.requests, 'get', return_value=response) as get:
            with self.assertRaisesRegex(RuntimeError, '0 из 1'):
                plex.refresh_libraries()
            self.assertEqual(get.call_args.kwargs['headers']['X-Plex-Token'], 'dummy')
            self.assertNotIn('X-Plex-Token', get.call_args.kwargs['params'])
        self.assertNotIn('dummy', logfilter.redact('?X-Plex-Token=dummy&test=1'))

    def test_smart_log_current_temperature_and_expiry(self):
        path = self.home/'drive.ata.csv'
        path.write_text('2026-01-03 14:30:20;\t1;100;0;\t194;100;223339413536;\t199;200;0;\n')
        when = sm.datetime(2026,1,3,14,30,20).timestamp()
        self.assertEqual(sm._smart_reading(path, when+120), (32,'14:30'))
        self.assertIsNone(sm._smart_reading(path, when+3700))

    def test_correct_cpu(self):
        sensors = {'acpitz': [NS(label='temp1', current=27.8)],
                   'coretemp': [NS(label='Package id 0', current=66)]}
        with patch.object(sm.psutil, 'sensors_temperatures', return_value=sensors, create=True):
            self.assertEqual(sm.temperatures()['CPU'], 66)

    def test_series_disk(self):
        with patch.object(search.psutil, 'disk_usage', return_value=NS(free=100)) as usage:
            self.assertEqual(search._free({'show':'x'}), 100)
            usage.assert_called_once_with(str(self.folder))

    def test_seeding_cleanup(self):
        tc = Mock()
        with patch.object(tr, '_SEED_FILE', self.home/'seed.json'), patch.object(tr, 'get_client', return_value=tc):
            tr._seed_add('sample', 'test', -1)
            tc.get_torrent.return_value = NS(status='downloading', left_until_done=10)
            self.assertEqual(tr.cleanup_seeding(), 0)
            tc.remove_torrent.assert_not_called()
            tr._seed_add('sample', 'test', -1)
            tc.get_torrent.return_value = NS(name='demo', status='seeding', left_until_done=0)
            self.assertEqual(tr.cleanup_seeding(), 1)
            tc.remove_torrent.assert_called_once_with('sample', delete_data=False)

    def test_clear_partial_failure(self):
        bot = Mock()
        call = NS(id=0, message=NS(chat=NS(id=7), message_id=8), from_user=NS(id=9))
        pending = {'token':(time.time()+30, 7, 9, ['a','b'])}
        with patch.object(torrent, '_confirmations', pending), patch.object(torrent, 'audit'), \
                patch.object(torrent, 'control', side_effect=[None, RuntimeError()]), \
                self.assertLogs('handlers.torrent', level='ERROR'):
            torrent._manage(bot, call, 'yes_token')
        self.assertIn('1 из 2', bot.edit_message_text.call_args.args[0])

    def test_pending_restart(self):
        pending = {2:dict(torrent_id='a'*40, wanted={1,4}, starting=True)}
        with patch.object(torrent, '_pending_file', self.home/'pending.json'), patch.object(torrent, '_pending', pending):
            torrent._save_pending()
            pending.clear()
            torrent._restore_pending()
            self.assertEqual(pending[2]['wanted'], {1,4})
            self.assertFalse(pending[2]['starting'])

    def test_defer_space_check(self):
        tc = Mock()
        tc.get_torrents.return_value = []
        tc.add_torrent.return_value = tc.get_torrent.return_value = NS(hash_string='sample', id=12, total_size=500)
        with patch.object(tr, 'get_client', return_value=tc), patch.object(tr,'_forget_seed'), \
                patch.object(tr.psutil,'disk_usage', return_value=NS(free=20)), patch.object(tr.time,'sleep'):
            src = self.home/'demo.torrent'
            src.touch()
            self.assertEqual(tr.add_torrent_file(src).id, 12)
            tc.remove_torrent.assert_not_called()

    def test_series_schedule(self):
        page = '<div class="serie-block"><tr><td>/season_4/episode_2/</td><td>Ru: 02.03.2099</td></tr></div>'
        with patch.object(lostfilm, '_where', return_value=('https://example.test/',False)), \
                patch.object(lostfilm, '_request', return_value=NS(text=page)):
            data = lostfilm.series_info('/series/X')
        self.assertEqual(data['upcoming'], [{'date':'2099-03-02','season':4,'episode':2}])
        self.assertFalse(data['episodes'])

    def test_pause_and_quality(self):
        with patch.object(series, '_FILE', self.home/'shows.json'), patch.object(lostfilm, 'series_info') as fetch:
            series.subscribe({'show':'Show','link':'/series/Show'}, 1, 1, 2, 'test')
            key = series.list_subs()[0]['key']
            series.configure(key, 'quality', '720p')
            series.configure(key, 'paused', True)
            self.assertEqual(series.check_new(Mock()), 0)
            fetch.assert_not_called()
            self.assertEqual(series.subscription_rows()[0]['quality'], '720p')

    def test_filters_keep_original_indexes(self):
        rows = [dict(title=f'Movie [{r}, DUB]', seeders=5,size=size)
                for r,size in [('720p',2),('1080p',10),('1080p',3)]]
        self.assertEqual([i for i,_ in ui.filtered(dict(results=rows,res=2,audio=1,size=True))],[2,1])

    def test_launch_selected_and_reject_missing_disk(self):
        item = dict(folder='TV', location=str(self.folder), files=[dict(id=0,size=5),dict(id=1,size=6000)],
                    wanted={0},name='test',file_hash='sample',torrent_id='a'*40)
        call = NS(id=9,message=NS(chat=NS(id=1),message_id=3),from_user=NS(id=1))
        with patch.object(torrent, '_pending', {2:item}), patch.object(torrent,'_save_pending'), \
                patch.object(torrent,'audit'),patch.object(tr,'_watch_add'),patch.object(tr,'mark_active'), \
                patch.object(tr,'start_monitoring'), patch.object(tr,'set_files_wanted') as select, \
                patch.object(tr,'resume_torrent') as resume, patch.object(tr.psutil,'disk_usage',return_value=NS(free=8)):
            with patch.object(health,'check_target',side_effect=OSError()):
                self.assertFalse(torrent._launch(Mock(), call, 2, item))
                resume.assert_not_called()
            self.assertTrue(torrent._launch(Mock(), call, 2, item))
            select.assert_called_once_with(item['torrent_id'], [0], [1])
            resume.assert_called_once_with(item['torrent_id'])

    def test_duplicate_plex_prevents_download(self):
        bot = Mock()
        found = {'a': dict(results=[dict(title='Film (2024)',id='123')])}
        with patch.object(ui, '_searches', found), patch.object(plex,'match',return_value={'title':'Film','year':2024}), \
                patch.object(ui.rutracker,'download') as download:
            ui._download(bot, 1, 2, None, 'a', 0)
            download.assert_not_called()
            self.assertIn('Plex', bot.send_message.call_args.args[1])

    def test_media_changes(self):
        with patch.object(config, 'PROTECTED_FOLDERS', ['TV']):
            panel._change_file(dict(action='mkdir', name='Test',path='TV'))
            panel._change_file(dict(action='move', path='TV/Test', name='Example', folder='TV'))
            self.assertTrue((self.folder/'Example').is_dir())
            panel._change_file(dict(action='trash',path='TV/Example'))
            self.assertFalse((self.folder/'Example').exists())
            with self.assertRaises(ValueError):
                panel._change_file(dict(action='trash',path='TV'))

    def test_real_rpc_data_shape(self):
        from transmission_rpc import Torrent
        t = Torrent(fields=dict(id=1,name="Show",hashString='a'*40, sizeWhenDone=500,totalSize=500,
                                leftUntilDone=250,rateDownload=5,status=4,error=0))
        with patch.object(tr, 'get_all_torrents', return_value=[t]):
            row = tr.queue_rows()[0]
            self.assertEqual(row['hash'], 'a'*40)
            self.assertEqual(row['pct'], 50)
            self.assertEqual(row['status'], 'downloading')
            self.assertEqual(row['eta'], 50)

    def test_alert_dedup_and_recovery(self):
        bot = Mock()
        with patch.multiple(health, _alerts={}, _states={}, _failures={}, _alert_file=self.home/'alerts.json'):
            for state in [False,False,False,True,True]:
                health.observe('Samba',state,'test')
                health.notify(bot)
            self.assertEqual(bot.send_message.call_count, 2)
            self.assertFalse(json.loads((self.home/'alerts.json').read_text())['Samba'])


class Dashboard(unittest.IsolatedAsyncioTestCase):
    async def test_login_session_and_expiry(self):
        with patch.object(panel,'audit'), patch.object(config,'ADMIN_IDS',[42]):
            app = panel.application(Mock(),'http://127.0.0.1:8787')
            async with TestClient(TestServer(app), headers={'Host':'127.0.0.1:8787'}) as c:
                self.assertEqual((await c.post('/api/status',json={})).status,401)
                self.assertEqual((await c.post('/api/status',json={},headers={'Origin':'https://example.org'})).status,403)
                with self.assertRaises(PermissionError):
                    panel.issue(9)
                code = panel.issue(42)
                response = await c.post('/api/login',json={'code':code})
                auth = {'Authorization':'Bearer '+(await response.json())['token']}
                self.assertEqual((await c.post('/api/login',json={'code':code})).status,401)
                self.assertEqual((await c.post('/api/status',json={},headers=auth)).status,200)
                await c.post('/api/logout',json={},headers=auth)
                self.assertEqual((await c.post('/api/status',json={},headers=auth)).status,401)
