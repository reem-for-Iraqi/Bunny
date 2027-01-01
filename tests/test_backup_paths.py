"""Exercise recovery using real temporary archives, including failures after commit."""

import asyncio
import os
import sqlite3
from contextlib import closing
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, Mock, patch

from telethon import events, types

import config
from database import archive, db, models, snapshots
from handlers.owner import advanced, advanced_view, backup_job, restore_screen
from managers import backups, recovery, session_manager
from tests import test_field_review as panels
from tests.support import Case
from utils import ui


class BackupPaths(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.dict(os.environ, BACKUP_PASSWORD=os.urandom(20).hex()))
		self.enterContext(patch.multiple(ui, last_messages={1: 30}, user_states={}, user_data={}, touched={}))
		self.enterContext(patch.object(backups, 'lock', asyncio.Lock()))
		self.bot = panels.Channel()
		self.bot.edit_message = AsyncMock(return_value=Row(id=30))
		self.bot.gate = lambda uid: asyncio.Lock()
		self.action = panels.event()
		self.action.raw_text = 'https://t.me/c/123/1'
		self.addCleanup(recovery.discard)

	async def test_rebind_and_channel_validation(self):
		self.action.raw_text = '-1001234567890'
		await backups.bind(self.bot, self.action)
		await backups.save(self.bot)
		before = backups.state()
		self.bot.entity.title = 'renamed'
		self.action.message.fwd_from = Row(from_id=types.PeerChannel(123))
		await backups.bind(self.bot, self.action)
		self.assertEqual(backups.state()['entries'], before['entries'])
		self.assertEqual(backups.state()['title'], 'renamed')
		for key, value in [
			('username', 'public'),
			('left', True),
			('broadcast', False),
			('access_hash', None),
		]:
			with patch.object(self.bot.entity, key, value), self.assertRaises(ValueError):
				await backups.bind(self.bot, self.action)
		self.action.message.fwd_from = None
		self.action.raw_text = 'not a channel'
		with self.assertRaises(ValueError):
			await backups.bind(self.bot, self.action)
		self.assertEqual(backups.state()['entries'], before['entries'])

	async def test_parallel_requests_do_not_replace_preview(self):
		await backups.bind(self.bot, self.action)
		await backups.save(self.bot)
		entry = backups.state()['entries'][0]
		_, _, token = await recovery.preview(self.bot, item=entry)
		async with backups.lock:
			for request in (
				backups.bind(self.bot, self.action),
				backups.save(self.bot),
				recovery.preview(self.bot, item=entry),
			):
				with self.assertRaises(RuntimeError):
					await request
			await advanced.route(self.action, self.bot, 'save')
			self.assertEqual(self.last(), advanced_view.label('busy'))
		self.assertEqual(recovery.pending['token'], token)
		self.bot.closing = True
		await advanced.route(self.action, self.bot, 'save')
		self.assertEqual(self.last(), advanced_view.label('closing'))
		with self.assertRaises(RuntimeError):
			await backups.save(self.bot)

	def last(self):
		return self.bot.edit_message.await_args.args[2]

	async def test_uploaded_archive_and_confirmed_restore(self):
		await backups.bind(self.bot, self.action)
		await models.add_list(2, 'kept', ['saved'])
		await backups.save(self.bot)
		post = self.bot.posts[1][0]
		post.delete = AsyncMock(side_effect=OSError)
		self.action.message = post
		ui.set_state(1, 'backup_upload')
		with self.assertRaises(events.StopPropagation), self.assertLogs(level='WARNING'):
			await advanced.receive(self.action, self.bot)
		post.delete.assert_awaited_once()
		token = recovery.pending['token']
		await models.add_list(2, 'later', ['after'])
		ui.set_state(2, 'list_ask_name')
		client = AsyncMock()
		self.addAsyncCleanup(db.close_pool)
		with patch.object(session_manager, 'bot_client', client), patch.object(recovery, 'resume'):
			await recovery.confirm(token)
		client.drain_members.assert_awaited_once()
		self.assertIsNone(ui.get_state(2))
		self.assertEqual([r['name'] for r in await models.get_lists(2)], ['kept'])
		self.assertFalse(recovery.pending)
		self.assertFalse(recovery.maintenance)

	async def test_bad_upload_and_expired_selection(self):
		await advanced.receive(self.action, self.bot)
		ui.set_state(1, 'backup_upload')
		self.action.message.document = None
		with self.assertRaises(events.StopPropagation):
			await advanced.receive(self.action, self.bot)
		self.assertEqual(self.last(), advanced_view.label('failure'))
		self.assertFalse(recovery.pending)
		await advanced.handle(panels.event(b'advanced_pick_404'), self.bot)
		self.assertEqual(self.last(), advanced_view.label('failure'))
		with patch.object(backups, 'state', side_effect=ValueError):
			await advanced.route(self.action, self.bot, 'restore')
		self.assertEqual(self.last(), advanced_view.label('choose'))

	async def test_panel_navigation_during_rescue(self):
		with patch.object(recovery, 'rescue', True):
			await advanced.route(self.action, self.bot, 'health')
			self.assertEqual(self.last(), advanced_view.label('rescue'))
			await advanced.handle(panels.event(b'advanced_menu', 2), self.bot)
			self.assertEqual(self.bot.edit_message.await_count, 1)
		await advanced.route(self.action, self.bot, 'halt_invalid')
		self.assertIn(advanced_view.label('title'), self.last())
		count = self.bot.edit_message.await_count
		await advanced.policy_panel(panels.event(uid=2), self.bot, 'permissions')
		await advanced.policy_panel(self.action, self.bot, 'restrict_unknown')
		for panel in (advanced.stop_panel, restore_screen.restore_panel):
			self.assertIsNone(await panel(self.action, self.bot, 'unknown'))
		self.assertEqual(self.bot.edit_message.await_count, count)

	async def test_backup_feedback_fallback(self):
		ui.set_state(1, 'backup_progress')
		ui.last_messages.clear()
		self.assertFalse(await backup_job.backup_status(self.bot, 'waiting'))
		ui.last_messages[1] = 30
		self.bot.edit_message.side_effect = OSError

		async def fail(bot, verifying):
			await verifying()
			raise OSError

		with patch.object(backups, 'save', fail), patch.object(ui, 'send_notification') as notify:
			await backup_job.background(self.bot)
			notify.assert_awaited_once_with(1, advanced_view.label('failure'), urgent=True)
		self.assertIsNone(ui.get_state(1))

	async def test_committed_restore_warnings(self):
		with patch.object(recovery, 'confirm', return_value=False):
			await restore_screen.apply_restore(self.action, self.bot, 'fixture')
			self.assertIn(advanced_view.label('cleanup_warning'), self.last())
			self.assertIn(advanced_view.label('restored'), self.last())
		self.bot.disconnect = AsyncMock()
		with patch.object(recovery, 'confirm', side_effect=recovery.RestartRequired):
			await restore_screen.apply_restore(self.action, self.bot, 'fixture')
			await asyncio.sleep(0)
		self.assertEqual(self.last(), advanced_view.label('restart_warning'))
		self.bot.disconnect.assert_awaited_once()

	async def test_staging_expiry_and_startup_cleanup(self):
		folder = backups.directory()
		folder.mkdir(exist_ok=True)
		temporary = folder / 'bunny-save-12345678'
		temporary.mkdir()
		stable = folder / 'bunny-save-archive'
		stable.mkdir()
		with patch('shutil.rmtree', side_effect=OSError), self.assertLogs(level='WARNING'):
			recovery.clean_staging()
		recovery.clean_staging()
		self.assertFalse(temporary.exists())
		self.assertTrue(stable.exists())
		cleanup = Mock()
		recovery.pending.update(expires=0, folder=Row(cleanup=cleanup))
		clock = Row(sleep=AsyncMock(side_effect=[None, asyncio.CancelledError]))
		with patch.object(recovery, 'asyncio', clock), self.assertRaises(asyncio.CancelledError):
			await recovery.janitor()
		cleanup.assert_called_once()
		self.assertFalse(recovery.pending)

	async def test_restart_distinguishes_committed_and_uncommitted(self):
		bot = AsyncMock()
		with (
			patch.object(recovery, 'load_state', side_effect=OSError),
			patch.object(session_manager, 'bot_client', bot),
		):
			with self.assertRaises(recovery.RestartRequired):
				await recovery.reopen(True)
			bot.disconnect.assert_not_awaited()
			with self.assertRaises(OSError):
				await recovery.reopen(False)
			await asyncio.sleep(0)
			bot.disconnect.assert_awaited_once()

	async def test_retention_rejects_changed_post(self):
		await backups.bind(self.bot, self.action)
		await backups.save(self.bot)
		data = backups.state()
		entry = data['entries'][0]
		data['entries'].extend(dict(entry, id=i) for i in range(2, 6))
		self.bot.posts[1][0].document.id += 1
		with self.assertRaisesRegex(ValueError, 'Wrong document'):
			await backups.rotate(self.bot, self.bot.entity, data)
		self.assertIn(1, self.bot.posts)
		self.bot.posts[1][0].document.id -= 1
		with (
			patch.object(self.bot, 'delete_messages', AsyncMock()),
			self.assertRaisesRegex(RuntimeError, 'unconfirmed'),
		):
			await backups.rotate(self.bot, self.bot.entity, data)
		self.assertEqual(len(data['entries']), 5)

	async def test_scheduler_retries_then_warns(self):
		await backups.bind(self.bot, self.action)
		data = backups.state()
		data['entries'] = [dict(id=i, doc=i) for i in range(5)]
		backups.store(data)
		sleep = AsyncMock(side_effect=[None, None, None, None, asyncio.CancelledError])
		with patch.object(backups, 'asyncio', Row(sleep=sleep)), patch.object(backups, 'critical') as alert:
			with (
				patch.object(backups, 'target', side_effect=OSError),
				self.assertRaises(asyncio.CancelledError),
			):
				await backups.scheduler(self.bot)
			alert.assert_awaited_once_with('owner.backup_fault', None)
			sleep.side_effect = [None, asyncio.CancelledError]
			with self.assertRaises(asyncio.CancelledError):
				await backups.scheduler(self.bot)
		self.assertEqual(len(backups.state()['entries']), 4)
		self.assertEqual(self.bot.counter, 0)

	async def test_invalid_download_never_offers_confirmation(self):
		await backups.bind(self.bot, self.action)
		await backups.save(self.bot)
		entry = backups.state()['entries'][0]
		with patch.object(self.bot, 'download_media', return_value=None), self.assertRaises(OSError):
			await recovery.preview(self.bot, item=entry)
		post, content = self.bot.posts[1]
		self.bot.posts[1] = (post, content[:-1])
		with self.assertRaises(backups.InvalidBackup):
			await recovery.preview(self.bot, item=entry)
		self.assertFalse(recovery.pending)
		self.assertTrue(await models.allowed(2))


class Storage(Case):
	async def test_protect_legacy_and_prune_only_after_verification(self):
		await models.save_session(2, 'fixture')
		folder = snapshots.folder()
		folder.mkdir(exist_ok=True)
		old = folder / 'before-old.sqlite'
		with closing(db.get_connection()) as source, closing(sqlite3.connect(old)) as target:
			source.backup(target)
		(folder / 'before-folder.sqlite').mkdir()
		snapshots.protect_old()
		self.assertFalse(old.exists())
		(protected,) = folder.glob('*.sealed')
		with closing(sqlite3.connect(':memory:')) as restored:
			restored.deserialize(snapshots.read(protected))
			self.assertEqual(restored.execute('select user_id from sessions').fetchone()[0], 2)
		for i in range(4):
			snapshots.save(folder, b'data', i)
		with patch.object(snapshots, 'read', side_effect=OSError), self.assertRaises(OSError):
			snapshots.prune()
		self.assertEqual(len(list(folder.glob('*.sealed'))), 5)
		snapshots.prune()
		self.assertEqual(len(list(folder.glob('*.sealed'))), 3)
		with patch.object(snapshots, 'read', return_value=b'wrong'), self.assertRaises(ValueError):
			snapshots.save(folder, b'data', 7)

	async def test_invalid_media_and_owner_block_archive(self):
		with closing(db.get_connection()) as conn:
			with patch.object(config, 'OWNER_ID', 999), self.assertRaisesRegex(ValueError, 'Owner mismatch'):
				archive.validate(conn)
			await models.add_list(2, 'bad', [dict(type='media', file_path='data/media/invalid')])
			with self.assertRaisesRegex(ValueError, 'media path'):
				archive.validate(conn)
			conn.execute('DROP TABLE settings')
			with self.assertRaises((ValueError, sqlite3.DatabaseError)):
				archive.validate(conn)

	async def test_truncated_archive_and_reader_boundaries(self):
		with patch.dict(os.environ, BACKUP_PASSWORD=os.urandom(20).hex()):
			path = self.root / 'test.bunny'
			archive.create(path)
			with path.open('rb') as f:
				reader = archive.Reader(f)
				with self.assertRaises(OSError):
					reader.seek(-1)
				reader.seek(0, 2)
				self.assertEqual(reader.readinto(bytearray(8)), 0)
			path.write_bytes(path.read_bytes()[: archive.header])
			with self.assertRaisesRegex(ValueError, 'Incomplete'):
				archive.verify(path)

	async def test_connection_failure_rolls_back_and_reopens(self):
		self.addAsyncCleanup(db.close_pool)
		await db.open_pool()
		await db.complete(db.pool.close)
		with self.assertRaises(sqlite3.ProgrammingError):
			await models.add_user(3)
		self.assertIsNone(await models.get_user(3))
		await models.add_user(3)
		self.assertTrue(await models.allowed(3))
		with self.assertRaises(sqlite3.ProgrammingError):
			await db.cached('SELECT ?', (1, 2))
		with patch.object(db, 'get_connection', return_value=sqlite3.connect(':memory:')) as connection:
			with self.assertRaisesRegex(RuntimeError, 'WAL'):
				db.connect()
			with self.assertRaises(sqlite3.ProgrammingError):
				connection.return_value.execute('select 1')
