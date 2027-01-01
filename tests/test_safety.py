import asyncio
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch

from telethon import TelegramClient, types
from telethon.sessions import StringSession

import main
from database import db, models
from handlers.owner import backup_job, member_accounts
from managers import access, recovery
from managers import process_manager as pm
from managers import session_manager as sessions
from tests.support import Case


class Safety(Case):
	async def test_ordering_and_reserved_owner_slot(self):
		bot = access.OrderedBot(StringSession(), 1, 'test')
		bot.members = asyncio.Semaphore(1)
		waiting, release = asyncio.Event(), asyncio.Event()
		trace = []

		async def callback(value):
			trace.append(value)
			if value == 'upload':
				waiting.set()
				await release.wait()

		first = asyncio.create_task(bot.ordered(2, callback, 'upload'))
		await waiting.wait()
		second = asyncio.create_task(bot.ordered(2, callback, 'save'))
		await asyncio.wait_for(bot.ordered(1, callback, 'owner'), 1)
		self.assertEqual(trace, ['upload', 'owner'])
		release.set()
		await asyncio.gather(first, second)
		self.assertEqual(trace, ['upload', 'owner', 'save'])
		self.assertFalse(bot.active)
		self.assertFalse(bot.gates)

	async def test_routing_real_update_types(self):
		bot = access.OrderedBot(StringSession(), 1, 'test')
		msg = types.Message(id=42, peer_id=types.PeerUser(2), from_id=types.PeerUser(2), message='demo')
		updates = [types.UpdateNewMessage(msg, 1, 1),
			types.UpdateBotCallbackQuery(1, 2, types.PeerUser(2), 42, 77, data=b'main_menu')]
		async def deliver(update):
			self.assertIn(2, bot.active)
		with patch.object(TelegramClient, '_dispatch_update', AsyncMock(side_effect=deliver)) as callback:
			for update in updates:
				await bot._dispatch_update(update)
			self.assertEqual(callback.await_count, 2)

	async def test_shutdown_cancels_hung_backup(self):
		upload = asyncio.create_task(asyncio.sleep(60))
		bot = Record(active={}, disconnect=AsyncMock())
		with patch.object(backup_job, 'jobs', {upload}), patch.object(db, 'close_pool', AsyncMock()) as close:
			await asyncio.wait_for(main.shutdown(bot, [], grace=.01, budget=1), 2)
			close.assert_awaited_once()
			bot.disconnect.assert_awaited_once()
			self.assertTrue(upload.cancelled())

	async def test_read_retries_and_explicit_stop(self):
		self.enterContext(patch.object(sessions, 'stalled', set()))
		with patch.object(models, 'get_settings', side_effect=OSError), patch.object(asyncio,'sleep',AsyncMock()) as wait:
			self.assertIsNone(await sessions.read_settings(2))
			self.assertEqual([args.args[0] for args in wait.await_args_list], [1,2,4])
		self.assertIn(2, sessions.stalled)
		await sessions.stop_session(2)
		with patch.object(sessions, 'spawn_worker') as spawn:
			await sessions.retry_stalled()
			spawn.assert_not_called()
		self.assertNotIn(2, sessions.stalled)

	async def test_one_worker_after_retry(self):
		self.enterContext(patch.object(sessions,'stalled',{2}))
		with patch.object(sessions,'watch',AsyncMock()) as watch:
			await asyncio.gather(sessions.retry_stalled(), sessions.retry_stalled())
			await asyncio.sleep(0)
			watch.assert_awaited_once_with(2)
		await sessions.stop_session(2)

	async def test_unconfirmed_purge_retains_records(self):
		await models.save_session(2, 'example')
		with patch.object(sessions,'logout_client',return_value=False):
			self.assertFalse(await member_accounts.purge_member(2))
			self.assertFalse(await models.allowed(2))
			self.assertTrue(await db.fetchone('SELECT 1 FROM sessions WHERE user_id=2'))
		async def confirmed(uid):
			await db.execute('DELETE FROM sessions WHERE user_id=?', (uid,))
			return True
		with patch.object(sessions,'logout_client',side_effect=confirmed):
			self.assertTrue(await member_accounts.purge_member(2))
		self.assertIsNone(await models.get_user(2))
		self.assertNotIn(2, pm.blocked)

	async def test_loading_and_close_before_restore(self):
		order = []
		async def close():
			order.append('close')
		async def restore(*args):
			order.append('restore')
			return True
		self.enterContext(patch.object(recovery, 'pending', dict(token='a', expires=float('inf'),
			folder=Record(cleanup=lambda: None), path=None, digest=None)))
		self.enterContext(patch.object(recovery.linking, 'close', side_effect=close))
		self.enterContext(patch.object(db, 'archive_job', side_effect=restore))
		load = self.enterContext(patch.object(recovery.permissions, 'load', AsyncMock()))
		prefs = self.enterContext(patch.object(recovery.i18n, 'load_preferences', AsyncMock()))
		self.enterContext(patch.object(sessions,'start_session',AsyncMock()))
		self.addAsyncCleanup(db.close_pool)
		await recovery.load_state()
		await recovery.resume()
		self.assertEqual((load.await_count,prefs.await_count),(1,1))
		await recovery.confirm('a')
		self.assertEqual(order, ['close','restore'])
		self.assertEqual((load.await_count,prefs.await_count),(2,2))

	async def test_restore_drain_timeout_does_not_cancel_member(self):
		bot = access.OrderedBot(StringSession(), 1, 'test')
		release = asyncio.Event()
		task = asyncio.create_task(bot.ordered(2, lambda _: release.wait(), None))
		await asyncio.sleep(0)
		try:
			with self.assertRaises(TimeoutError):
				await bot.drain_members(timeout=.01)
			self.assertFalse(task.done())
		finally:
			release.set()
			await task

	async def test_cancelled_list_save_protects_committed_media(self):
		from handlers.user import list_editor
		from utils import ui
		started, resume = asyncio.Event(), asyncio.Event()
		data = dict(name='test', items=['item'], drafts=['example'], save_button=b'list_save_current')
		ui.set_state(2, 'list_ask_content', data)
		self.addCleanup(ui.set_state, 2, None)
		original = models.add_list
		async def delayed(*args, **kwargs):
			started.set()
			await resume.wait()
			await original(*args, **kwargs)
		with patch.object(models, 'add_list', delayed):
			task = asyncio.create_task(list_editor.save_list(Record(sender_id=2, data=data['save_button']), None))
			await started.wait()
			task.cancel()
			resume.set()
			with self.assertRaises(asyncio.CancelledError):
				await task
		self.assertTrue(await db.fetchone('SELECT 1 FROM lists WHERE user_id=2'))
		self.assertNotIn('drafts', data)

	async def test_restricted_form_does_not_accept_fake_start(self):
		from managers import button_features
		from utils import ui
		ui.set_state(2, 'monitor_add')
		self.addCleanup(ui.set_state, 2, None)
		self.assertEqual(button_features.bot_feature(Record(sender_id=2, raw_text='/starter')), 'monitor')
		self.assertIsNone(button_features.bot_feature(Record(sender_id=2, raw_text='/start key')))
