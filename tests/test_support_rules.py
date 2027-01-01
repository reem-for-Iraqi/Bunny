"""Exact rules of sessions, restore, startup notices, the guide, logs and setup."""
import asyncio
import json
import logging
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, Mock, call, patch

import config
from database import db, exclusions, models, vault
from handlers.user import draft_downloads
from managers import backups, linking, list_notices, ownership, permissions, profile, recovery, session_link, startup
from managers import process_manager as jobs
from managers import session_manager as sessions
from tests import test_setup_env
from tests.support import Case
from utils import guide, install_storage, logger, setup_env, ui
from utils import localization as i18n


class Clock:
	def __init__(self, now):
		self.now = now

	def monotonic(self):
		return self.now

	time = monotonic


class Sessions(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(sessions, stalled=set(), workers={}, stopped={}, clients={}))
		self.enterContext(patch.multiple(session_link, offline={}, ready={}))

	async def test_new_worker_clears_old_health_marks(self):
		sessions.stalled.add(2)
		sessions.stopped[2] = 'expired'
		with patch.object(sessions, 'watch', AsyncMock()):
			sessions.spawn_worker(2)
			self.assertEqual((sessions.stalled, sessions.stopped, set(sessions.workers)), (set(), {}, {2}))
			await self.reach(lambda: not sessions.workers)

	async def test_ready_wait_answers_exactly(self):
		self.assertIs(await session_link.wait_ready(2, 0), False)
		session_link.mark_ready(2)
		self.assertIs(await session_link.wait_ready(2, 0), True)

	async def test_only_stalled_accounts_without_a_worker_are_retried(self):
		await models.save_session(2, 'x')
		await models.update_settings(2, is_active=1)
		with patch.object(sessions, 'spawn_worker') as spawn:
			sessions.stalled.add(2)
			sessions.workers[2] = 'running'
			await sessions.retry_stalled()
			spawn.assert_not_called()
			sessions.workers.clear()
			await sessions.retry_stalled()
			spawn.assert_called_once_with(2)
			self.assertFalse(sessions.stalled)

	async def test_activation_rechecks_membership_and_pause(self):
		for allowed, blocked in ((False, False), (True, True)):
			jobs.blocked.clear()
			if blocked:
				jobs.blocked.add(2)
			with patch.object(models, 'allowed', AsyncMock(return_value=allowed)), patch.object(sessions, 'read_settings', AsyncMock()) as settings:
				self.assertIsNone(await sessions.activate(AsyncMock(), 2))
			settings.assert_not_awaited()
		self.assertFalse(sessions.clients)

	async def test_reconnect_delays(self):
		pause = AsyncMock()
		with patch.object(sessions.asyncio, 'sleep', pause), patch.object(session_link, 'network', None), patch.object(session_link.random, 'uniform', return_value=.25) as jitter:
			for count in range(8):
				await session_link.backoff(2, count, 0)
			self.assertEqual([item.args[0] for item in pause.await_args_list], [0, 1, 2, 5, 10, 15, 30, 30])
			jitter.assert_not_called()
			session_link.offline[3] = 1
			await session_link.backoff(2, 1, 0)
			await session_link.backoff(2, 1, 90)
			self.assertEqual([item.args[0] for item in pause.await_args_list[-2:]], [1.25, 90])
			jitter.assert_called_with(0, .5)

	async def test_storage_trouble_is_logged_once_per_read(self):
		with patch.object(models, 'get_session', AsyncMock(side_effect=[OSError, OSError, 'value'])), patch.object(sessions.asyncio, 'sleep', AsyncMock()) as pause, \
				patch.object(models, 'get_settings', AsyncMock(return_value=dict(is_active=1))), self.assertLogs(level='WARNING') as log:
			self.assertEqual(await session_link.read_session(2), 'value')
		self.assertEqual((len(log.output), [item.args[0] for item in pause.await_args_list]), (1, [1, 2]))

	async def test_worker_waits_for_the_real_disconnect(self):
		ended = asyncio.get_running_loop().create_future()
		steps = []

		async def backoff(*args):
			steps.append(args)
			raise asyncio.CancelledError
		client = Record(disconnected=ended, disconnect=AsyncMock())
		with patch.object(sessions, 'read_settings', AsyncMock(return_value=dict(is_active=1))), patch.object(session_link, 'read_session', AsyncMock(return_value='x')), \
				patch.object(session_link, 'make_client', return_value=client), patch.object(sessions, 'activate', AsyncMock(return_value=True)), \
				patch.object(session_link, 'backoff', backoff), patch.object(sessions, 'clear_tasks', AsyncMock()), \
				patch.object(sessions.asyncio, 'wait', AsyncMock(return_value=(set(), {ended}))) as wait:
			worker = asyncio.create_task(sessions.watch(2))
			await self.reach(lambda: wait.await_count)
			for _ in range(5):
				await asyncio.sleep(0)
			self.assertFalse(worker.done())
			ended.set_result(None)
			await asyncio.gather(worker, return_exceptions=True)
		wait.assert_awaited_once_with([ended], timeout=30)
		self.assertEqual(steps, [(2, 0, 0)])

	async def test_stop_releases_every_trace_after_the_worker_ends(self):
		finished = []

		async def worker():
			try:
				await asyncio.Event().wait()
			finally:
				for _ in range(20):
					await asyncio.sleep(0)
				finished.append(True)
		sessions.workers[2] = asyncio.create_task(worker())
		await asyncio.sleep(0)
		sessions.stalled.add(2)
		session_link.offline[2] = 1
		ui.last_messages[2] = 5
		with patch.object(ownership, 'suspend', AsyncMock()) as suspend, patch.object(linking, 'cancel', AsyncMock()) as cancel, patch.object(session_link, 'disconnect', AsyncMock()):
			await sessions.stop_session(2)
			suspend.assert_awaited_once_with(2)
			cancel.assert_awaited_once_with(2)
		self.assertEqual((finished, sessions.stalled, session_link.offline, sessions.workers), ([True], set(), {}, {}))
		self.assertNotIn(2, ui.last_messages)
		self.assertIn(2, jobs.blocked)


class Tasks(Case):
	async def test_cancelled_task_is_not_an_error(self):
		with patch.object(jobs.logging, 'error') as log, patch.object(jobs, 'send_notification', AsyncMock()):
			await jobs.start(2, 1, 'send', asyncio.Event().wait())
			await jobs.stop(2, 1)
			await jobs.start(2, 1, 'send', asyncio.sleep(0))
			await self.reach(lambda: not jobs.is_running(2, 1))
		log.assert_not_called()

	async def test_policy_stop_is_quiet_and_reported_deletion_is_marked(self):
		with patch.object(jobs, 'send_notification', AsyncMock()) as notice:
			await jobs.start(2, 1, 'delete', asyncio.Event().wait(), feature='delete_all')
			task = jobs.process_for(2, 1)
			with patch.object(jobs, 'cancel', Mock(return_value=())) as cancel:
				jobs.cancel_feature('delete_all')
				cancel.assert_called_once_with(2, 1, task, quiet=True)
			await jobs.stop(2)
			self.assertIs(task.stop_reported, True)
			notice.assert_awaited_once()
			done = asyncio.create_task(asyncio.Event().wait())
			done.cancel()
			await asyncio.gather(done, return_exceptions=True)
			for sent, count in ((True, 1), (False, 2)):
				done.stop_reported = False
				done.delete_progress = Record(sent=sent, summary=Mock(return_value='text'))
				await jobs.report_stopped(2, [(1, done)])
				self.assertEqual(notice.await_count, count)
			done.delete_progress.summary.assert_called_once_with(stopped=True, user_id=2)

	async def test_profile_time_limit(self):
		with patch.object(profile.asyncio, 'timeout', side_effect=OSError) as limit, self.assertLogs(level='WARNING'):
			await profile.sync(AsyncMock())
		limit.assert_called_once_with(12)


class Restore(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(recovery, pending={}, rescue=False, maintenance=False))
		self.enterContext(patch.object(backups, 'lock', asyncio.Lock()))
		self.clock = Clock(1000.0)
		self.enterContext(patch.object(recovery, 'time', self.clock))

	async def test_confirmation_lifetime(self):
		folder = Mock()
		recovery.expire()
		for left, dropped in ((1, 0), (0, 1)):
			recovery.pending.update(folder=folder, expires=self.clock.now + left, token='t')
			recovery.expire()
			self.assertEqual((folder.cleanup.call_count, bool(recovery.pending)), (dropped, not dropped))
		recovery.pending.update(folder=folder, expires=0, token='t')
		async with backups.lock:
			recovery.expire()
		self.assertTrue(recovery.pending)
		folder.cleanup.side_effect = OSError
		with self.assertRaises(OSError):
			recovery.expire()
		self.assertFalse(recovery.pending)

	async def test_confirmation_closes_updates_only_while_working(self):
		seen = []
		bot = Record(drain_members=AsyncMock(side_effect=lambda: seen.append(recovery.maintenance)))

		async def install():
			seen.append(recovery.maintenance)
			return True
		with patch.object(recovery, 'install', install), patch.object(sessions, 'bot_client', bot), patch.object(linking, 'close', AsyncMock()) as close:
			recovery.pending.update(token='t', expires=self.clock.now, folder=Mock())
			with self.assertRaises(ValueError):
				await recovery.confirm('t')
			recovery.pending['expires'] += 1
			with self.assertRaises(ValueError):
				await recovery.confirm('other')
			self.assertEqual(seen, [])
			self.assertIs(await recovery.confirm('t'), True)
			close.assert_awaited_once_with()
		self.assertEqual((seen, recovery.maintenance), ([True, True], False))

	async def test_preview_prepares_a_private_copy(self):
		old = Mock()
		recovery.pending.update(folder=old, expires=9e9, token='old')
		bot = AsyncMock()
		file = Record(document=True)

		async def download(message, file):
			Path(file).write_bytes(b'x')
			return file
		bot.download_media.side_effect = download
		with patch.object(recovery.archive, 'verify', return_value=(b'', dict(a=1, b=2), 4)):
			members, files, token = await recovery.preview(bot, message=file)
		self.assertEqual((members, files), (4, 2))
		self.assertRegex(token, '^[0-9a-f]{24}$')
		old.cleanup.assert_called_once_with()
		self.assertEqual((recovery.pending['token'], recovery.pending['expires']), (token, 1900))
		folder = recovery.pending['path'].parent
		self.assertEqual(folder.parent, backups.directory())
		if os.name != 'nt':
			self.assertEqual(backups.directory().stat().st_mode & 0o177077, 0o40000)
		recovery.discard()
		for message in (None, Record(document=None), file):
			bot.download_media.side_effect = None
			bot.download_media.return_value = None
			with self.assertRaisesRegex(ValueError, 'Missing document'):
				await recovery.preview(bot, message=message)
			self.assertFalse(recovery.pending)
		self.assertEqual(list(backups.directory().iterdir()), [])

	async def test_failed_preview_removes_its_folder_at_once(self):
		folder = Mock()
		folder.name = str(self.root)
		with patch.object(recovery.tempfile, 'TemporaryDirectory', return_value=folder), self.assertRaises(ValueError):
			await recovery.preview(AsyncMock())
		folder.cleanup.assert_called_once_with()
		async with backups.lock:
			with self.assertRaisesRegex(RuntimeError, 'Busy'):
				await recovery.preview(AsyncMock())

	async def test_install_order_releases_everything_before_the_swap(self):
		steps = []

		def step(name, result=None):
			async def run(*args):
				steps.append(name)
				return result
			return run
		recovery.pending.update(path='p', digest='d', folder=Mock(), token='t', expires=1)
		exclusions.cache['x'] = 1
		self.addCleanup(exclusions.cache.clear)
		ui.set_state(2, 'list_ask_name')
		with patch.object(sessions, 'tracked_users', return_value=[2]), patch.object(sessions, 'stop_session', step('session')), patch.object(list_notices, 'close', step('notices')), \
				patch.object(draft_downloads, 'stop_all', step('downloads')), patch.object(db, 'close_pool', step('pool')), patch.object(db, 'archive_job', step('swap', True)), \
				patch.object(recovery, 'reopen', AsyncMock()) as reopen:
			self.assertIs(await recovery.install(), True)
			reopen.assert_awaited_once_with(True)
		self.assertEqual(steps, ['session', 'notices', 'downloads', 'pool', 'swap'])
		self.assertEqual((exclusions.cache, ui.get_state(2)), ({}, None))
		with patch.object(sessions, 'tracked_users', return_value=[]), patch.object(db, 'archive_job', AsyncMock(side_effect=OSError)), patch.object(recovery, 'reopen', AsyncMock()) as reopen:
			recovery.pending.update(path='p', digest='d', folder=Mock(), token='t', expires=1)
			with self.assertRaises(OSError):
				await recovery.install()
			reopen.assert_awaited_once_with(False)

	async def test_reopening(self):
		with patch.object(db, 'open_pool', AsyncMock()) as pool, patch.object(permissions, 'load', AsyncMock()) as policy, patch.object(i18n, 'load_preferences', AsyncMock()) as language, \
				patch.object(sessions, 'start_session', AsyncMock()) as start, patch.object(db, 'archive_job', AsyncMock(return_value='none')) as check:
			await recovery.reopen(True)
			for loaded in (pool, policy, language):
				loaded.assert_awaited_once_with()
			self.assertEqual({item.args for item in start.await_args_list}, {(1,), (2,)})
			check.assert_not_awaited()
			await recovery.reopen(False)
			check.assert_awaited_once_with(recovery.restore.reconcile)
			start.side_effect = OSError
			with self.assertRaises(recovery.RestartRequired):
				await recovery.reopen(True)
			with patch.object(sessions, 'bot_client', None), self.assertRaises(OSError):
				await recovery.reopen(False)

	async def test_cleaning_ignores_files_and_links(self):
		folder = backups.directory()
		folder.mkdir()
		keep = self.root / 'outside'
		keep.mkdir()
		(folder / 'bunny-save-12345678').mkdir()
		(folder / 'bunny-restore-12345678').mkdir()
		(folder / 'bunny-save-file5678').touch()
		(folder / 'bunny-save-123').mkdir()
		if os.name != 'nt':
			(folder / 'bunny-save-link5678').symlink_to(keep)
		with patch.object(recovery.logging, 'warning') as warning:
			recovery.clean_staging()
		warning.assert_not_called()
		self.assertTrue(keep.exists())
		self.assertEqual({path.name for path in folder.iterdir()} - {'bunny-save-link5678'}, {'bunny-save-file5678', 'bunny-save-123'})

	async def test_janitor_period(self):
		pause = AsyncMock(side_effect=[None, asyncio.CancelledError])
		with patch.object(recovery, 'asyncio', Record(sleep=pause)), patch.object(recovery, 'expire') as expire, self.assertRaises(asyncio.CancelledError):
			await recovery.janitor()
		self.assertEqual(pause.await_args_list, [call(60), call(60)])
		expire.assert_called_once_with()


class Startup(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.object(config, 'LOG_FILE', str(self.root / 'new/logs/bot.log')))

	async def test_incident_is_saved_before_and_after_the_message(self):
		clock = Clock(5000.0)
		incident = startup.Incident()
		self.assertEqual((incident.sent, incident.next_try), (False, 0))

		async def notify(text):
			self.assertEqual(json.loads(incident.path.read_text()), dict(sent=False, next=5300.0))
			return True
		with patch.object(startup, 'time', clock), patch.object(startup, 'notify', notify), self.assertLogs(level='ERROR'):
			await incident.failed(ValueError())
		self.assertEqual(json.loads(incident.path.read_text()), dict(sent=True, next=5300.0))
		if os.name != 'nt':
			self.assertEqual(incident.path.parent.stat().st_mode & 0o077, 0)
		with patch.object(startup, 'notify', AsyncMock()) as notice:
			await incident.recovered()
			notice.assert_awaited_once_with(i18n.text(1, 'owner.recovered'))
			self.assertEqual((incident.sent, incident.next_try, incident.path.exists()), (False, 0, False))
			await incident.recovered()
			notice.assert_awaited_once()
			with patch.object(startup.Path, 'unlink', side_effect=OSError):
				await incident.recovered()
			self.assertEqual(json.loads(incident.path.read_text()), dict(sent=False, next=0))

	async def test_notification_answer(self):
		with patch.object(startup, 'post', side_effect=[True, False, OSError]), patch.object(startup.logging, 'warning'):
			self.assertEqual([await startup.notify('x') for _ in range(3)], [True, False, False])
		with patch.object(startup, 'post', return_value=False), patch.object(startup.logging, 'warning'):
			self.assertIs(await startup.notify('x'), False)

	async def test_direct_message_has_a_time_limit(self):
		with patch.multiple(config, OWNER_ID=1, BOT_TOKEN='x'), patch.object(startup, 'HTTPSConnection') as connect:
			connect.return_value.getresponse.return_value = Record(status=200, read=lambda: b'{"ok":true}')
			startup.post('text')
		self.assertEqual(connect.call_args.kwargs.get('timeout'), 5)

	async def test_damaged_upgrade_report_is_dropped(self):
		path = Path(config.DB_PATH).resolve().parent / '.upgrade-report.json'
		path.write_text('{')
		with patch.object(startup, 'notify', AsyncMock(return_value=False)) as notice:
			await startup.upgrade_report()
			notice.assert_not_awaited()
			self.assertFalse(path.exists())
			path.write_text('{}')
			await startup.upgrade_report()
			self.assertTrue(path.exists())
			notice.return_value = True
			await startup.upgrade_report()
			self.assertFalse(path.exists())

	async def test_retry_delay_is_bounded(self):
		pause = AsyncMock(side_effect=[None] * 8 + [asyncio.CancelledError])
		with patch.object(startup, 'restore_report', AsyncMock(side_effect=ConnectionError)), patch.object(startup, 'notify', AsyncMock(return_value=False)), \
				patch.object(startup.asyncio, 'sleep', pause), self.assertLogs(level='ERROR'), self.assertRaises(asyncio.CancelledError):
			await startup.initialize(Mock())
		self.assertEqual([item.args[0] for item in pause.await_args_list], [5, 10, 20, 40, 80, 160, 300, 300, 300])

	async def test_language_list_is_reloaded_not_merged(self):
		with patch.object(i18n, 'english_users', {99}):
			await models.update_settings(2, language='en')
			await i18n.load_preferences()
			self.assertEqual(i18n.english_users, {2})


class Guide(Case):
	def test_lines(self):
		for line, html in (('text', '<p>text</p>'), ('## Title', '<h3>Title</h3>'), ('**Bold**', '<h4>Bold</h4>'), ('**half', '<p>**half</p>'), ('half**', '<p>half**</p>'),
				('> note <b>', '<p>note &lt;b&gt;</p>'), ('use `x y` now', '<p>use <code>x y</code> now</p>')):
			self.assertEqual(guide.render_line(line, {}), html)
		self.assertEqual(guide.content('a\n\n> [!WARNING]\n> b\n', {}), '<p>a</p>\n<p>b</p>')

	async def test_length_limits_of_a_draft(self):
		labels = i18n.messages['ar']['guide']
		slug = next(iter(guide.originals('ar')))
		for text, limit in (('x' * 32768, False), ('x' * 32769, True), ('<p>' * 490, False), ('<p>' * 491, True), ('<h1>' * 491, True)):
			with patch.object(guide, 'document', return_value=text):
				if limit:
					with self.assertRaises(ValueError):
						await guide.render('ar', True, labels, (slug, 'body'))
				else:
					self.assertTrue((await guide.render('ar', True, labels, (slug, 'body'))).endswith('<p>body</p>'))

	async def test_owner_stop_title_is_for_the_owner_only(self):
		labels = i18n.messages['ar']['guide']
		for owner in (True, False):
			with patch.object(guide, 'document', return_value='') as document:
				await guide.render('ar', owner, labels)
			title = document.call_args.args[1]['stop'][0]
			self.assertEqual(title == i18n.messages['ar']['advanced']['mine'], owner)
		with patch.object(guide, 'pages', AsyncMock(return_value={})), patch.object(guide, 'document', return_value='') as document:
			await guide.render('ar', True, labels)
			self.assertEqual(document.call_args.args[1], {})

	def test_summary_steps_come_from_the_right_pages(self):
		for lang in ('ar', 'en'):
			body = guide.bodies(lang)
			self.assertEqual((body['interval'], body['mute_reply']), (guide.steps(lang, 'speed')[0], guide.steps(lang, 'mute')[0]))
			self.assertNotIn('\n# ', '\n' + guide.source(lang, 'choose'))


class Logs(unittest.TestCase):
	def test_repeat_order_and_clock_start(self):
		def record(line):
			return logging.LogRecord('app', logging.INFO, 'file', line, 'x', (), None)
		clock = Clock(0)
		filter_ = logger.Filter()
		with patch.object(logger, 'time', clock):
			self.assertTrue(filter_.filter(record(1)))
			filter_.filter(record(2))
			clock.now = 30
			self.assertTrue(filter_.filter(record(1)))
			self.assertEqual([key[2] for key in filter_.times], [2, 1])
		other = logging.LogRecord('other', logging.INFO, 'file', 1, 'x', (), None)
		self.assertTrue(filter_.filter(other))
		other = logging.LogRecord('app', logging.INFO, 'file', 7, 'x', (), (ValueError, ValueError('secret'), None))
		filter_.filter(other)
		self.assertEqual((other.getMessage(), other.exc_info, other.exc_text), ('ValueError', None, None))

	def test_file_rotation_limits_and_release(self):
		root, transport = logging.getLogger(), logging.getLogger('telethon')
		self.addCleanup(root.setLevel, root.level)
		self.addCleanup(transport.setLevel, transport.level)
		self.addCleanup(root.handlers.__setitem__, slice(None), root.handlers[:])
		folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
		self.addCleanup(logger.close)
		with patch.object(config, 'LOG_FILE', str(folder / 'bot.log')):
			logger.setup_logging()
			logger.setup_logging()
		current = logger.listener
		file = current.handlers[0]
		self.assertEqual((file.maxBytes, file.backupCount, file.encoding), (4194304, 7, 'utf-8'))
		self.assertEqual((current.queue.maxsize, len(root.handlers), transport.level), (2048, 1, logging.WARNING))
		with patch.object(current.input, 'close', wraps=current.input.close) as closed:
			logger.close()
			closed.assert_called_once_with()
		self.assertIsNone(file.stream)


class Notices(Case):
	async def test_failed_notice_can_be_repeated_at_once(self):
		bot = AsyncMock()
		with patch.object(sessions, 'bot_client', bot), patch.object(ui, 'recent', ui.OrderedDict()), patch.object(ui, 'time', Clock(0.0)):
			bot.send_message.side_effect = [OSError('private words'), 'sent', 'sent', 'sent']
			with self.assertLogs(level='ERROR') as log:
				self.assertIsNone(await ui.send_notification(2, 'x', topic='t'))
			self.assertIn('OSError', log.output[0])
			self.assertNotIn('private words', log.output[0])
			self.assertEqual(await ui.send_notification(2, 'x', topic='t'), 'sent')
			self.assertIsNone(await ui.send_notification(2, 'x', topic='t'))
			await ui.send_notification(3, 'x', topic='t')
			ui.time.now = 60
			await ui.send_notification(2, 'x', topic='t')
			self.assertEqual([key[0] for key in ui.recent], [3, 2])
			bot.send_message.side_effect = OSError
			with self.assertLogs(level='ERROR'):
				await ui.send_notification(3, 'x', urgent=True)
			self.assertEqual([key[0] for key in ui.recent], [3, 2])
		self.assertIs(await ui.remove_stale(AsyncMock(), 2, 5), True)


class Setup(test_setup_env.SetupTests):
	"""Uses the prepared folder and prompts of test_setup_env."""

	def database(self, path='database/account_manager.db'):
		Path(path).parent.mkdir(exist_ok=True)
		with closing(sqlite3.connect(path)) as conn:
			conn.execute('CREATE TABLE sessions (user_id INTEGER PRIMARY KEY, session_string TEXT NOT NULL, logout_pending BOOLEAN DEFAULT 0)')
			conn.commit()
		return Path(path)

	def test_answers_are_real_booleans(self):
		self.assertEqual(setup_env.contact_username(None), '')
		self.assertEqual(setup_env.contact_username('your_admin_username'), '')
		self.assertIs(setup_env.valid('OWNER_ID', 'x', ''), False)
		self.assertIs(setup_env.valid('OWNER_ID', '5', '[0-9]+'), True)
		setup_env.ENV.write_text('A=1\n')
		self.assertIs(setup_env.configure(), False)
		with patch.object(setup_env, 'missing_fields', return_value=set()):
			self.assertIs(setup_env.configure(automatic=True), False)
		setup_env.ENV.unlink()
		with patch.dict(os.environ, dict.fromkeys(setup_env.REQUIRED, 'x')):
			self.assertIs(setup_env.configure(automatic=True), False)
			os.environ.pop(next(iter(setup_env.REQUIRED)))
			with self.assertRaisesRegex(SystemExit, 'Incomplete environment'):
				setup_env.configure(automatic=True)
		vault.create_key()
		self.assertIs(install_storage.needs_key(False), False)

	def test_settings_reach_the_disk_before_the_swap(self):
		events = []
		with patch.object(setup_env.os, 'fsync', side_effect=lambda fd: events.append(os.fstat(fd).st_size)):
			setup_env.save({'A': '12345'}, None)
		self.assertEqual(events, [len('A=12345' + os.linesep)])

	def test_new_key_needs_every_check(self):
		with patch.object(install_storage, 'check_fresh_install', side_effect=SystemExit('old data')) as check:
			with self.assertRaisesRegex(SystemExit, 'old data'):
				install_storage.needs_key(True)
			with patch.object(install_storage, 'needs_key', return_value=True), self.assertRaisesRegex(SystemExit, 'old data'):
				install_storage.prepare_storage(True)
			self.assertEqual(check.call_count, 2)
		self.database()
		with patch.object(install_storage, 'verify_legacy') as verify:
			self.assertIs(install_storage.needs_key(False), True)
			verify.assert_called_once_with(Path('database/account_manager.db'))
		self.read.return_value = 'yes'
		Path('database/account_manager.db').unlink()
		self.assertIs(install_storage.needs_key(False), True)
		self.assertIn('تثبيت', self.read.call_args.args[0])

	def test_pending_marker_must_be_a_plain_file(self):
		if os.name == 'nt':
			self.skipTest('Links need extra rights on Windows')
		Path('database').mkdir()
		install_storage.SETUP_PENDING.symlink_to('elsewhere')
		with self.assertRaisesRegex(SystemExit, 'Invalid pending setup path'):
			install_storage.prepare_storage(True)
		self.assertFalse(Path('elsewhere').exists())
		self.assertFalse(vault.key_path().exists())

	def test_interrupted_setup_continues_with_the_same_database(self):
		vault.create_key()
		path = self.database()
		install_storage.SETUP_PENDING.write_text(str(vault.key_path().resolve()), encoding='utf-8')
		with patch.object(install_storage, 'copy_legacy') as copy, patch('prepare.prepare') as prepare:
			install_storage.prepare_storage(False)
			copy.assert_not_called()
			prepare.assert_not_called()
			self.assertFalse(install_storage.SETUP_PENDING.exists())
			path.unlink()
			path.touch()
			install_storage.SETUP_PENDING.write_text(str(vault.key_path().resolve()), encoding='utf-8')
			install_storage.prepare_storage(False)
			self.assertTrue(install_storage.SETUP_PENDING.exists())
			prepare.assert_not_called()

	def test_rollback_copy_is_kept_plain_and_the_original_is_untouched(self):
		path = self.database()
		with closing(sqlite3.connect(path)) as conn:
			conn.execute('PRAGMA journal_mode=WAL')
		before = path.read_bytes()
		copy = install_storage.copy_legacy(path)
		self.assertTrue(copy.exists())
		self.assertEqual(copy.read_bytes()[18:20], b'\x01\x01')
		self.assertEqual(path.read_bytes(), before)
		real = sqlite3.connect
		opened = []

		def connect(target, *args, **kwargs):
			opened.append(str(target))
			return real(target, *args, **kwargs)
		with patch('sqlite3.connect', side_effect=connect), patch('database.migration.fingerprint', side_effect=[1, 2]), self.assertRaisesRegex(SystemExit, 'Rollback copy'):
			install_storage.copy_legacy(path)
		self.assertTrue(opened[0].endswith('?mode=ro'))
		self.assertEqual(len(list(Path('database').glob('*.sqlite'))), 1)

	def test_guided_upgrade_verifies_before_asking(self):
		path = self.database()
		with patch.object(install_storage, 'verify_legacy') as verify, patch.object(install_storage, 'check_fresh_install') as fresh, patch.object(setup_env, 'collect', return_value={}), \
				patch.object(install_storage, 'confirm_install') as confirm, patch.object(setup_env, 'save') as save:
			self.read.return_value = '1'
			self.assertIs(setup_env.interactive(True, None, set()), False)
			verify.assert_called_once_with(path)
			fresh.assert_not_called()
			confirm.assert_not_called()
			vault.create_key()
			self.assertIs(setup_env.interactive(True, None, set()), True)
			fresh.assert_called_once_with()
			confirm.assert_called_once_with(True)
			self.assertEqual(save.call_count, 2)


for name in [name for name in dir(test_setup_env.SetupTests) if name.startswith('test_')]:
	setattr(Setup, name, None)
