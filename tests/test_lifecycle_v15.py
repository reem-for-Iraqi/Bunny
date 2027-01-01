import asyncio
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, Mock, patch
from database import models
from managers import session_manager, process_manager, keep_online, list_notices
from managers import session_link
from handlers.user import mute_incoming as mute, lists
from tests.support import Case

class Lifecycle(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		await models.add_user(3)
		await models.add_list(1, 'public', ['first','second'], True)
		await models.add_list(2, 'private', ['next'])
		for uid in (2,3):
			await models.add_muted_user(uid, 6, 'demo', 5, 'user')
			await models.update_settings(uid, mute_reply=1, active_list_id=1)
		self.owner = Record(sender_id=1, data=b'list_delete_1')
		self.client = AsyncMock()
		self.event = Record(chat_id=6, sender_id=5, delete=AsyncMock(), client=self.client)
		self.enterContext(patch.object(lists,'lists_dashboard',AsyncMock()))
		self.enterContext(patch.object(lists,'view_ready_lists',AsyncMock()))
		self.enterContext(patch.object(list_notices,'send_notification',AsyncMock()))

	async def asyncTearDown(self):
		await mute.clear_queues()
		await list_notices.close()
		self.assertFalse(mute.pending)
		await super().asyncTearDown()

	async def hold(self, uid):
		inside = asyncio.Event()
		release = asyncio.Event()
		async def slow(*args):
			inside.set()
			try:
				await release.wait()
			except asyncio.CancelledError:
				pass
			return Record(first_name='name')
		self.client.get_entity.side_effect = slow
		task = asyncio.create_task(mute.process_mute_incoming(self.event, uid))
		await asyncio.wait_for(inside.wait(), 1)
		return task, release

	async def test_old_worker_cleanup_keeps_replacement_state(self):
		# R14: تنظيف عامل قديم لا يمحو حالة العامل البديل ولا يسجّل سببه.
		from managers import session_manager as sessions
		from managers import session_link
		self.enterContext(patch.multiple(sessions, workers={}, stopped={}))
		self.enterContext(patch.multiple(session_link, offline={}))
		replacement = asyncio.get_running_loop().create_task(asyncio.sleep(5))
		self.addCleanup(replacement.cancel)
		sessions.workers[2] = replacement
		old = asyncio.get_running_loop().create_task(asyncio.sleep(0))
		await old
		with patch.object(old, 'exception', return_value=RuntimeError('stale')):
			sessions.cleanup(2, old)
		self.assertIs(sessions.workers[2], replacement)
		self.assertNotIn(2, sessions.stopped)

	async def test_switch(self):
		old, _ = await self.hold(2)
		other, gate = await self.hold(3)
		await lists.select_list(Record(sender_id=2,data=b'list_select_2'),None)
		await old
		self.client.send_message.assert_not_awaited()
		self.assertFalse(other.done())
		gate.set()
		await other
		await mute.process_mute_incoming(self.event, 2)
		self.assertEqual(self.client.send_message.await_count, 2)
		self.assertIn('next',self.client.send_message.await_args.args[1])

	async def test_drop_pending(self):
		one, _ = await self.hold(2)
		two, _ = await self.hold(3)
		await lists.delete_list(self.owner,None)
		await asyncio.gather(one,two)
		self.client.send_message.assert_not_awaited()
		self.assertFalse(mute.queues)

	async def test_stop_waits(self):
		task, _ = await self.hold(2)
		stopped = asyncio.Event()
		async def background():
			try:
				await asyncio.sleep(60)
			finally:
				await asyncio.sleep(0)
				stopped.set()
		keep_online._tasks[2] = asyncio.create_task(background())
		await process_manager.start(3, 7, 'send', asyncio.sleep(60))
		await asyncio.sleep(0)
		await session_manager.stop_session(2)
		self.assertTrue(stopped.is_set())
		self.assertTrue(process_manager.is_running(3,7))
		self.assertFalse(await process_manager.start(2, 7, 'send', asyncio.sleep(60)))
		await task
		self.client.send_message.assert_not_awaited()

	async def test_logout_cancels(self):
		task, _ = await self.hold(2)
		await models.save_session(2,'demo')
		with patch.object(session_link,'make_client',return_value=AsyncMock(side_effect=TimeoutError)):
			self.assertFalse(await session_manager.logout_client(2))
		await task
		self.client.send_message.assert_not_awaited()
		self.assertFalse(await session_manager.start_session(2))

	async def test_panel_error(self):
		await models.update_settings(3, active_list_id=None)
		lists.view_ready_lists.side_effect = RuntimeError
		with self.assertRaises(RuntimeError):
			await lists.delete_list(self.owner,None)
		await list_notices.close()
		list_notices.send_notification.assert_awaited_once_with(2, 'تم حذف القائمة «public» من قبل المالك', group='list')
		self.assertIsNone((await models.get_settings(2))['active_list_id'])

	async def test_slow_send_and_failure(self):
		wait = asyncio.Event()
		async def send(uid, text):
			if uid == 2:
				await wait.wait()
				raise OSError
		list_notices.send_notification.side_effect = send
		try:
			await asyncio.wait_for(lists.delete_list(self.owner,None),1)
			lists.view_ready_lists.assert_awaited_once()
		finally:
			wait.set()
		await list_notices.close()
		self.assertEqual({x.args[0] for x in list_notices.send_notification.await_args_list}, {2,3})

	async def test_failed_transaction(self):
		with patch.object(models.media,'drop_lists',Mock(side_effect=ValueError)), self.assertRaises(ValueError):
			await lists.delete_list(self.owner,None)
		list_notices.send_notification.assert_not_called()
		self.assertIsNotNone(await models.get_list(1,1))

	async def test_pending_handler(self):
		from managers import client_events
		entered = asyncio.Event()
		finished = asyncio.Event()
		async def watch(event, uid):
			entered.set()
			try:
				await asyncio.Event().wait()
			finally:
				await asyncio.sleep(0)
				finished.set()
		with patch.dict(session_manager.clients, {2:self.client}), patch.object(client_events, '_handle_message', watch):
			task = asyncio.create_task(client_events.user_message_handler(self.event, 2))
			await asyncio.wait_for(entered.wait(),1)
			await session_manager.stop_session(2)
			self.assertTrue(finished.is_set())
			self.assertTrue(task.done())
			self.assertNotIn(2, client_events.handlers)

	async def test_name_from_transaction(self):
		old = await models.get_list(1, 1)
		await models.update_list(1, 1, 'new', ['item'])
		with patch.object(models, 'get_list', AsyncMock(return_value=old)):
			await lists.delete_list(self.owner,None)
		await list_notices.close()
		self.assertIn('«new»', list_notices.send_notification.await_args.args[1])

	async def test_private_no_alert(self):
		with patch.object(lists,'view_custom_lists',AsyncMock()):
			await lists.delete_list(Record(sender_id=2,data=b'list_delete_2'),None)
		await list_notices.close()
		list_notices.send_notification.assert_not_called()


class Screens(Case):
	async def test_missing_active_list_cleared_on_screen(self):
		from utils import localization
		localization.load_messages()
		await models.update_settings(2, active_list_id=999999)
		with patch.object(lists, 'send_or_edit', AsyncMock()) as screen:
			await lists.lists_dashboard(Record(sender_id=2), None)
		self.assertIsNone((await models.get_settings(2))['active_list_id'])
		screen.assert_awaited_once()
