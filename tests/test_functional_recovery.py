"""Use the existing channel double, a controlled clock and real temporary archives."""
import asyncio
import json
import os
from contextlib import chdir
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch

from database import db, models, vault
from handlers.owner import advanced, advanced_view
from handlers.user import client_events
from managers import alerts, backups, health, permissions, recovery, session_link
from managers import session_manager as sessions
from tests.support import Case
from tests.test_backup_flow import Channel
from utils import localization as i18n


class BackupSchedule(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(chdir(self.root))
		self.enterContext(patch.dict(os.environ, BACKUP_PASSWORD=os.urandom(24).hex()))
		self.enterContext(patch.object(backups, 'lock', asyncio.Lock()))
		self.enterContext(patch.object(permissions, 'restricted', set()))
		self.enterContext(patch.object(client_events, 'refresh_hooks'))
		self.enterContext(patch.object(i18n, 'english_users', set()))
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
		await advanced.route(Record(sender_id=1), self.bot, 'cancel_restore_old')
		self.assertTrue(path.exists())
		with patch.object(advanced_view, 'show'):
			await advanced.route(Record(sender_id=1), self.bot, 'cancel')
			await advanced.route(Record(sender_id=1), self.bot, 'cancel_restore')
			self.assertEqual(recovery.pending['token'], token)
			await advanced.route(Record(sender_id=1), self.bot, 'cancel_restore_' + token)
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
		await models.add_list(2, 'saved', ['original'])
		await models.save_session(2, 'before')
		await backups.save(self.bot)
		await models.add_list(2, 'after', ['new'])
		await models.save_session(2, 'current')
		await db.execute('UPDATE users SET is_paused=1 WHERE user_id=2')
		await models.remove_user(3)
		await models.add_user(4)
		await db.execute("INSERT INTO restricted_features VALUES ('ready')")
		_, _, token = await recovery.preview(self.bot, item=backups.state()['entries'][0])
		with patch.object(recovery, 'resume'):
			await recovery.confirm(token)
		entry, = await models.get_lists(2)
		self.assertEqual((entry['name'], json.loads(entry['content'])), ('saved', ['original']))
		self.assertIn('ready', permissions.restricted)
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
		self.enterContext(patch.multiple(sessions, clients={}, stopped={}))
		self.enterContext(patch.multiple(health, faults={}, started=0, samples=[], previous=health.previous, disk=0.5,
			integrity=True, measure=lambda: (120, 0.3, 64.5, 0, 0, 13)))
		with patch.object(backups, 'state', return_value={'entries': [{'stamp': 100}]}), \
				patch.object(health, 'time', Record(time=lambda: 700, monotonic=lambda: 120)):
			for english in (False, True):
				i18n.remember(1, 'en' if english else 'ar')
				event = Record(sender_id=1, is_private=True, answer=AsyncMock(), data=b'advanced_menu')
				with patch.object(advanced.ui, 'send_or_edit') as screen:
					await advanced.handle(event, None)
					rows = screen.await_args.args[3]
					button, = [b for row in rows for b in row if b.text == i18n.text(1, 'advanced.health')]
					event.data = button.type.data
					await advanced.handle(event, None)
					self.assertEqual(screen.await_args.args[2], i18n.text(1, 'advanced.report', uptime=2, cpu=0.3,
						memory=64.5, peak=64.5, users=0, tasks=0, total=13, disk=0.5, age=10, status='OK', disconnect='-', stopped='-', peak_age='0'))

	async def test_health_reports_member_disconnect_only_to_owner(self):
		with patch.object(sessions, 'stopped', {5:'expired'}), patch.object(health, 'faults', {}):
			health.note_disconnect(5, 'TimeoutError')
			self.assertEqual(health.session_status(1), ('5 · TimeoutError · 0m', '5 · expired'))
			self.assertEqual(health.session_status(2), ('-', '-'))

	async def test_peak_age_is_a_minute_difference(self):
		# R14: قياس في الثانية 120 يُعرض عند الثانية 720 بعمر عشر دقائق.
		self.enterContext(patch.multiple(sessions, clients={}, stopped={}))
		self.enterContext(patch.multiple(health, faults={}, started=0, samples=[], previous=health.previous, disk=0.5,
			integrity=True, measure=lambda: (720, 0.3, 64.5, 0, 0, 13)))
		health.samples.append((120, 0.1, 70.0, 0, 0, 10))
		with patch.object(backups, 'state', return_value={'entries': [{'stamp': 700}]}), \
				patch.object(health, 'time', Record(time=lambda: 700, monotonic=lambda: 720)):
			text = health.report(1)
		self.assertEqual(text, i18n.text(1, 'advanced.report', uptime=12, cpu=0.3, memory=64.5, peak=70.0,
			users=0, tasks=0, total=13, disk=0.5, age=0, status='OK', disconnect='-', stopped='-', peak_age='10'))

	async def test_f154_alerts_count_affected(self):
		from managers import alerts
		# البند 154: تجميع 900 ثانية وعدّاد المتأثرين في الرسالة نفسها.
		sent = AsyncMock()
		self.enterContext(patch.object(alerts, 'next_alert', {}))
		self.enterContext(patch.object(alerts, 'affected_accounts', {}))
		self.enterContext(patch.object(alerts, 'messages', {}))
		with patch.object(alerts, 'send_notification', AsyncMock(return_value=sent)) as send:
			await alerts.critical('owner.session_fault', 2)
			await alerts.critical('owner.session_fault', 3)
			await alerts.critical('owner.session_fault', 4)
		send.assert_awaited_once()
		self.assertEqual(alerts.affected_accounts['owner.session_fault'], {2, 3, 4})
		sent.edit.assert_awaited()
		self.assertIn(i18n.text(1, 'alerts.count', count=3), sent.edit.await_args.args[0])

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

	async def test_new_alert_window_resets_the_count(self):
		# R15: نافذة 900 ثانية جديدة تبدأ بعدّاد جديد ولا ترث حسابات النافذة السابقة.
		from managers import alerts
		self.enterContext(patch.multiple(alerts, next_alert={}, affected_accounts={}, messages={}))
		sent = AsyncMock()
		with patch.object(alerts, 'time') as clock, patch.object(alerts, 'send_notification', AsyncMock(return_value=sent)) as send:
			clock.monotonic.return_value = 100
			await alerts.critical('owner.session_fault', 2)
			clock.monotonic.return_value = 120
			await alerts.critical('owner.session_fault', 3)
			clock.monotonic.return_value = 1100
			await alerts.critical('owner.session_fault', 4)
		self.assertEqual(send.await_count, 2)
		self.assertEqual(send.await_args_list[-1].args[1], i18n.text(1, 'owner.session_fault'))
		self.assertEqual(alerts.affected_accounts['owner.session_fault'], {4})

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

	async def test_f90_restart_service(self):
		from unittest.mock import Mock

		import main
		self.enterContext(chdir(self.root))
		self.addAsyncCleanup(db.close_pool)
		self.enterContext(patch.object(os, 'umask'))
		self.enterContext(patch.object(main.startup, 'initialize', return_value=AsyncMock()))
		self.enterContext(patch.object(i18n, 'english_users', set()))
		self.enterContext(patch.object(permissions, 'restricted', set()))
		self.enterContext(patch.object(client_events, 'refresh_hooks'))
		self.enterContext(patch.object(recovery, 'rescue', False))
		self.enterContext(patch.object(recovery, 'clean_staging'))
		self.enterContext(patch.object(main, 'register_access'))
		self.enterContext(patch.object(main, 'register'))
		self.enterContext(patch.object(advanced, 'register'))
		for module, name in [(recovery, 'janitor'), (health, 'monitor'), (health, 'network'),
				(backups, 'scheduler'), (main.profile, 'sync')]:
			self.enterContext(patch.object(module, name, AsyncMock(return_value=None)))
		await models.save_session(2, 'fixture')
		for cycle in range(2):
			bot = Record(start=AsyncMock(), disconnect=AsyncMock(), active={}, is_connected=Mock(return_value=True),
				get_me=AsyncMock(return_value=Record(id=99)))
			async def serve(current):
				self.assertIs(current, bot)
				self.assertEqual(await models.get_session(2), 'fixture')
				if not cycle:
					await models.add_list(2, 'persist', ['item'])
				else:
					entry, = await models.get_lists(2)
					self.assertEqual(json.loads(entry['content']), ['item'])
			with patch.object(main, 'TelegramClient', return_value=bot), patch.object(main, 'serve', serve), \
					patch.object(sessions, 'start_session') as resume:
				await main.main()
			resume.assert_any_await(2)
			bot.disconnect.assert_awaited_once()
			self.assertIsNone(db.pool)
			self.assertIsNone(sessions.bot_client)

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
		self.assertIsNone(session_link.network)

	async def test_f96_read_preupgrade_snapshot(self):
		import sqlite3
		from contextlib import closing

		from database import snapshots
		await models.add_list(2, 'legacy', ['first'])
		await models.save_session(2, 'local-fixture')
		await db.execute('ALTER TABLE commands DROP COLUMN delete_end_keyword')
		await db.init_db()
		before, = snapshots.folder().glob('before-*.sealed')
		rollback = self.root / 'rollback.db'
		with closing(sqlite3.connect(rollback)) as target, closing(sqlite3.connect(':memory:')) as source:
			source.deserialize(snapshots.read(before))
			source.backup(target)
		with closing(sqlite3.connect(rollback)) as previous:
			content, = previous.execute('SELECT content FROM lists WHERE user_id=2').fetchone()
			self.assertEqual(json.loads(content), ['first'])
			value, = previous.execute('SELECT session_string FROM sessions WHERE user_id=2').fetchone()
			self.assertEqual(vault.decrypt(2, value), 'local-fixture')
			self.assertEqual(previous.execute('SELECT name FROM lists WHERE user_id=2').fetchone()[0], 'legacy')
			self.assertNotIn('delete_end_keyword', {r[1] for r in previous.execute('PRAGMA table_info(commands)')})
			self.assertEqual(previous.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
		self.assertIn('delete_end_keyword', await models.get_commands())
		self.assertEqual(await models.get_session(2), 'local-fixture')
		self.assertEqual((await models.get_lists(2))[0]['name'], 'legacy')
