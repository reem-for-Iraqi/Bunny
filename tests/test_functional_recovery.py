"""Use the existing channel double, a controlled clock and real temporary archives."""
import asyncio
import os
from contextlib import chdir
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch

from database import db, models, restore
from handlers.owner import advanced
from managers import alerts, backups, health, recovery, session_manager as sessions
from tests.support import Case
from tests.test_backup_flow import Channel
from utils import localization as i18n


class BackupSchedule(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(chdir(self.root))
		self.enterContext(patch.dict(os.environ, BACKUP_PASSWORD=os.urandom(24).hex()))
		self.enterContext(patch.object(backups, 'lock', asyncio.Lock()))
		self.addCleanup(recovery.discard)
		self.addAsyncCleanup(db.close_pool)
		await db.open_pool()
		self.bot = Channel()
		self.event = Record(message=Record(fwd_from=None), raw_text='https://t.me/c/123/1')
		await backups.bind(self.bot, self.event)

	async def tick(self, now):
		# Advance just this scheduler. SQLite and asyncio retain their real clocks.
		sleep = AsyncMock(side_effect=[None, asyncio.CancelledError()])
		with patch.object(backups, 'asyncio', Record(sleep=sleep)), patch.object(backups, 'time') as clock:
			clock.time.return_value = now
			clock.time_ns.return_value = int(now * 10**9)
			with self.assertRaises(asyncio.CancelledError):
				await asyncio.wait_for(backups.scheduler(self.bot), 10)

	async def test_f72_missing_password(self):
		with patch.dict(os.environ, BACKUP_PASSWORD=''):
			for action in ('save', 'restore', 'upload'):
				with self.subTest(action=action), self.assertRaises(ValueError):
					await advanced.route(Record(sender_id=1), self.bot, action)
			await self.tick(backups.state()['next'] + 1)
		self.assertFalse(self.bot.posts)
		self.assertFalse(backups.state()['entries'])

	async def test_f74_cancel_preview(self):
		await backups.save(self.bot)
		await models.update_settings(2, language='en')
		_, _, token = await recovery.preview(self.bot, backups.state()['entries'][0])
		path = recovery.pending['path']
		with patch.object(advanced, 'panel'):
			await advanced.route(Record(sender_id=1), self.bot, 'cancel')
		self.assertFalse(path.exists())
		with self.assertRaises(ValueError):
			await recovery.confirm(token)
		self.assertEqual((await models.get_settings(2))['language'], 'en')

	async def test_f77_due_once(self):
		due = backups.state()['next']
		await self.tick(due - 1)
		self.assertFalse(self.bot.posts)
		await self.tick(due)
		item, = backups.state()['entries']
		self.assertIn(item['id'], self.bot.posts)
		self.assertNotIn('pending', backups.state())
		self.assertEqual(backups.state()['next'], int(due) + 21600)
		await self.tick(due + 30)
		self.assertEqual(self.bot.counter, 1)

	async def test_f77_busy_then_available(self):
		due = backups.state()['next']
		async with backups.lock:
			await self.tick(due)
			self.assertFalse(self.bot.posts)
			self.assertEqual(backups.state()['next'], due)
		await self.tick(due + 30)
		self.assertEqual(len(backups.state()['entries']), 1)

	async def test_f79_restore_preserves_current_access(self):
		await models.add_user(3)
		await models.save_session(2, 'before')
		await backups.save(self.bot)
		await models.save_session(2, 'current')
		await db.execute('UPDATE users SET is_paused=1 WHERE user_id=2')
		await models.remove_user(3)
		await models.add_user(4)
		await db.execute("INSERT INTO restricted_features VALUES ('ready')")
		await recovery.preview(self.bot, item=backups.state()['entries'][0])
		await db.close_pool()
		await db.archive_job(restore.apply, recovery.pending['path'], recovery.pending['digest'])
		self.assertFalse(await models.allowed(2))
		self.assertEqual(await models.get_session(2), 'current')
		self.assertIsNone(await models.get_user(3))
		self.assertTrue(await models.allowed(4))
		self.assertFalse((await models.get_settings(4))['is_active'])
		self.assertTrue(await db.fetchone("SELECT 1 FROM restricted_features WHERE feature='ready'"))


	async def test_f71_reopen_binding(self):
		data = backups.state()
		self.assertEqual(data['channel'], self.bot.entity.id)
		await db.close_pool()
		await db.open_pool()
		self.assertEqual(await backups.target(self.bot, backups.state()), self.bot.entity)
		self.assertEqual(backups.state(), data)

	async def test_f75_selected_archive_restores_list_and_language(self):
		await models.add_list(2, 'original', ['value'])
		await backups.save(self.bot)
		await models.add_list(2, 'after', ['late'])
		await models.update_settings(2, language='en')
		_, _, token = await recovery.preview(self.bot, item=backups.state()['entries'][0])
		with patch.object(recovery, 'resume'), patch.object(i18n, 'english_users', set()):
			await recovery.confirm(token)
		self.assertEqual([row['name'] for row in await models.get_lists(2)], ['original'])
		self.assertEqual((await models.get_settings(2))['language'], 'ar')

	async def test_f76_invalid_upload_never_offers_restore(self):
		msg = await self.fake_document()
		with self.assertRaises(ValueError):
			await recovery.preview(self.bot, message=msg)
		self.assertFalse(recovery.pending)
		self.assertTrue(await models.allowed(2))

	async def fake_document(self):
		path = self.root / 'invalid.bunny'
		path.write_bytes(b'not an archive')
		return await self.bot.send_file(self.bot.entity, path, True, True)


class Diagnostics(Case):
	async def test_f89_health_in_both_languages(self):
		self.enterContext(patch.object(i18n, 'english_users', {2}))
		self.enterContext(patch.object(sessions, 'clients', {}))
		self.enterContext(patch.multiple(health, samples=[], previous=health.previous, disk=0.5,
			integrity=True, measure=lambda: (120, 0.3, 64.5, 0, 0, 13)))
		with patch.object(backups, 'state', return_value={'entries': [{'stamp': 100}]}), \
				patch.object(health, 'time', Record(time=lambda: 700, monotonic=lambda: health.started+120)):
			for uid in (1, 2):
				self.assertEqual(health.report(uid), i18n.text(uid, 'advanced.report', uptime=2, cpu=0.3,
					memory=64.5, peak=64.5, users=0, tasks=0, total=13, disk=0.5, age=10, status='OK'))

	async def test_f92_failed_alert_retries_then_cools_down(self):
		self.enterContext(patch.object(alerts, 'next_alert', {}))
		with patch.object(alerts, 'time') as clock, patch.object(alerts, 'send_notification',
				side_effect=[False, True, True]) as send:
			for now, count in [(100, 1), (129, 1), (130, 2), (1029, 2), (1030, 3)]:
				clock.monotonic.return_value = now
				await alerts.critical('owner.integrity_fault', None)
				self.assertEqual(send.await_count, count)
			for call in send.await_args_list:
				self.assertEqual(call.args[0], 1)
				self.assertTrue(call.kwargs['urgent'])

	async def test_f05_resume_active_only(self):
		await models.add_user(3)
		await models.add_user(4)
		await models.save_session(2, 'synthetic')
		await db.execute('UPDATE users SET is_paused=1 WHERE user_id=3')
		await db.execute('UPDATE users SET is_approved=0 WHERE user_id=4')
		await db.init_db()
		with patch.object(sessions, 'start_session') as start:
			await recovery.resume()
		seen = [call.args[0] for call in start.await_args_list]
		self.assertEqual(seen.count(2), 1)
		self.assertNotIn(3, seen)
		self.assertNotIn(4, seen)
		self.assertEqual(await models.get_session(2), 'synthetic')

	async def test_f90_clean_shutdown_restart(self):
		import main
		await db.open_pool()
		self.addAsyncCleanup(db.close_pool)
		await models.update_settings(2, language='en')
		await models.add_list(2, 'persistent', ['example'])
		job = asyncio.create_task(asyncio.Event().wait())
		bot = Record(active={}, disconnect=AsyncMock())
		await main.shutdown(bot, [job])
		bot.disconnect.assert_awaited_once()
		self.assertTrue(job.cancelled())
		self.assertIsNone(db.pool)
		await db.init_db()
		await db.open_pool()
		self.assertEqual((await models.get_settings(2))['language'], 'en')
		self.assertEqual((await models.get_lists(2))[0]['name'], 'persistent')

	async def test_f91_reconnect_wakes_waiters_once(self):
		from unittest.mock import Mock
		bot = Record(is_connected=Mock(side_effect=[False, False, True, True]))
		wake = asyncio.Event()
		with patch.object(wake, 'set', wraps=wake.set) as notify:
			sleep = AsyncMock(side_effect=[None, None, None, asyncio.CancelledError()])
			with patch.object(health, 'asyncio', Record(sleep=sleep, Event=lambda: wake)):
				with self.assertRaises(asyncio.CancelledError):
					await health.network(bot)
			notify.assert_called_once()
		self.assertFalse(wake.is_set())
		self.assertIsNone(sessions.network)

	async def test_f96_read_preupgrade_snapshot(self):
		from contextlib import closing
		import sqlite3
		from database import snapshots
		await models.add_list(2, 'legacy', ['first'])
		await models.save_session(2, 'local-fixture')
		await db.execute('ALTER TABLE commands DROP COLUMN delete_end_keyword')
		await db.init_db()
		before, = snapshots.folder().glob('before-*.sealed')
		with closing(sqlite3.connect(':memory:')) as previous:
			previous.deserialize(snapshots.read(before))
			self.assertEqual(previous.execute('SELECT name FROM lists WHERE user_id=2').fetchone()[0], 'legacy')
			self.assertNotIn('delete_end_keyword', {r[1] for r in previous.execute('PRAGMA table_info(commands)')})
			self.assertEqual(previous.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
		self.assertIn('delete_end_keyword', await models.get_commands())
		self.assertEqual(await models.get_session(2), 'local-fixture')
		self.assertEqual((await models.get_lists(2))[0]['name'], 'legacy')
