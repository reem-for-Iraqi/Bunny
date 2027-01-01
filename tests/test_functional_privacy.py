"""No network. Verify isolation, undo and cancellation with synthetic messages."""
import asyncio
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, Mock, patch

from telethon import errors, functions
from database import db, models
from handlers.common import start
from handlers.owner import member_accounts
from handlers.user import auth, mute, mute_incoming as incoming, mute_cmd
from handlers.user import item_sender
from managers import client_events, linking, process_manager as jobs, session_manager as sessions
from managers import session_link
from tests.support import Case
from utils import localization as i18n


async def click_start_button(bot, event):
	bot.add_event_handler = Mock()
	start.register_start_handler(bot)
	handler, = [handler for (handler, builder), kwargs in bot.add_event_handler.call_args_list
		if getattr(builder, 'match', None) == event.data]
	await handler(event)


class Privacy(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.object(i18n, 'english_users', set()))
		await models.add_user(3, 'other')
		await models.save_session(2, 'temporary')
		await models.save_session(3, 'unrelated')
		await models.add_list(2, 'saved', ['content'])
		await models.add_list(3, 'other', ['private'])
		async def revoked(request):
			if isinstance(request, functions.auth.LogOutRequest):
				return True
			self.assertIsInstance(request, functions.updates.GetStateRequest)
			raise errors.AuthKeyUnregisteredError(None)
		self.enterContext(patch.object(session_link, 'make_client', return_value=AsyncMock(side_effect=revoked)))

	async def test_f07_logout_keeps_lists(self):
		self.assertTrue(await sessions.logout_client(2))
		self.assertIsNone(await models.get_session(2))
		self.assertTrue(await models.allowed(2))
		self.assertEqual((await models.get_lists(2))[0]['name'], 'saved')
		self.assertEqual(await models.get_session(3), 'unrelated')

	async def test_f08_unconfirmed_not_usable(self):
		with patch.object(session_link, 'make_client', return_value=AsyncMock(side_effect=TimeoutError)):
			with self.assertLogs(level='WARNING'), patch.object(auth, 'send_notification') as notice, \
					patch.object(start, 'start_handler') as refresh:
				actor = Record(sender_id=2)
				await auth.logout_handler(actor, None)
			notice.assert_awaited_once_with(2, i18n.text(2, 'start.unconfirmed'), urgent=True, group='account')
			refresh.assert_awaited_once_with(actor, None)
		self.assertIsNone(await models.get_session(2))
		self.assertTrue(await db.fetchone('SELECT 1 FROM sessions WHERE user_id=2 AND logout_pending=1'))
		with patch.object(start, 'send_or_edit') as screen:
			await start.start_handler(Record(sender_id=2), None)
		labels = [b.text for row in screen.await_args.args[3] for b in row]
		self.assertIn(i18n.text(2, 'start.recheck'), labels)
		self.assertNotIn(i18n.text(2, 'start.session_btn'), labels)
		self.assertTrue(await sessions.logout_client(2))
		self.assertFalse(await db.fetchone('SELECT 1 FROM sessions WHERE user_id=2'))

	async def test_f16_purge_after_revocation(self):
		self.assertTrue(await member_accounts.purge_member(2))
		self.assertIsNone(await models.get_user(2))
		self.assertFalse(await db.fetchone('SELECT 1 FROM sessions WHERE user_id=2'))
		self.assertFalse(await models.get_lists(2))
		self.assertEqual(await models.get_session(3), 'unrelated')
		self.assertEqual((await models.get_lists(3))[0]['name'], 'other')

	async def test_f49_f50_f51_independent_stop(self):
		with patch.object(jobs, 'send_notification'):
			for uid, chat in [(2, 7), (2, 8), (3, 7)]:
				self.assertTrue(await jobs.start(uid, chat, 'send', asyncio.Event().wait()))
			first = jobs.active_processes[2][7]
			self.assertFalse(await jobs.start(2, 7, 'send', asyncio.Event().wait()))
			self.assertIs(first, jobs.active_processes[2][7])
			self.assertEqual(len(jobs.active_processes[2]), 2)
			keyword = (await models.get_commands())['stop_keyword']
			event = Record(sender_id=2, out=True, chat_id=7, is_group=False, delete=AsyncMock(),
				message=Record(chat_id=7, message=keyword))
			await client_events._handle_message(event, 2)
			self.assertTrue(first.done())
			self.assertEqual(set(jobs.active_processes[2]), {8})
			bot = AsyncMock()
			actor = Record(sender_id=2, answer=AsyncMock())
			with patch.object(start, 'send_or_edit') as screen:
				await start.start_handler(actor, bot)
				rows = screen.await_args.args[3]
				button, = [b for row in rows for b in row if b.text == i18n.text(2, 'start.stop_all_btn')]
				actor.data = button.type.data
				await click_start_button(bot, actor)
				self.assertNotIn(actor.data, [b.type.data for row in screen.await_args.args[3] for b in row])
			self.assertNotIn(2, jobs.active_processes)
			self.assertTrue(jobs.is_running(3, 7))


class MuteIsolation(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(incoming, queues={}, pending={}, checking={}))
		self.screen = self.enterContext(patch.object(mute, 'send_or_edit'))
		await models.add_user(3)
		await models.add_muted_user(2, 7, 'lab', 5, 'test')
		await models.add_muted_user(3, 7, 'lab', 5, 'test')
		self.msg = Record(sender_id=5, chat_id=7, delete=AsyncMock(), client=AsyncMock())
		self.send = self.enterContext(patch.object(item_sender, 'send_item'))

	async def asyncTearDown(self):
		self.assertFalse(incoming.pending or incoming.checking)
		await super().asyncTearDown()

	async def test_f53_only_selected_peer(self):
		for uid, chat, sender in [(2, 8, 5), (2, 7, 6), (1, 7, 5)]:
			with self.subTest(uid=uid, chat=chat, sender=sender):
				self.msg.chat_id, self.msg.sender_id = chat, sender
				self.assertFalse(await incoming.process_mute_incoming(self.msg, uid))
				self.msg.delete.assert_not_awaited()
				self.send.assert_not_awaited()

	async def test_f53_dashboard(self):
		await mute.mute_dashboard(Record(sender_id=2), None)
		rows = self.screen.await_args.args[3]
		entry, = await models.get_muted_users(2)
		self.assertEqual([(b.text, b.type.data) for row in rows for b in row if b.type.data.startswith(b'mute_remove_')],
			[('test | lab', f"mute_remove_{entry['id']}".encode())])

	async def test_f54_panel_keeps_other_rows(self):
		await models.add_muted_user(2, 8, 'other', 5, 'test')
		await mute.mute_dashboard(Record(sender_id=2), None)
		rows = self.screen.await_args.args[3]
		button, = [b for row in rows for b in row if b.text == 'test | lab']
		with patch.object(asyncio, 'sleep', AsyncMock()):
			await mute.remove_muted(Record(sender_id=2, data=button.type.data), None)
		self.assertFalse(await models.is_user_muted(2, 7, 5))
		self.assertTrue(await models.is_user_muted(2, 8, 5))
		self.assertTrue(await models.is_user_muted(3, 7, 5))

	async def test_f54_undo_one_chat_only(self):
		await models.add_muted_user(2, 8, 'other', 5, 'test')
		cmd = Record(chat_id=7, chat=None, message=Record(reply_to_msg_id=4), delete=AsyncMock(),
			get_reply_message=AsyncMock(return_value=Record(sender_id=5, sender=None)))
		await mute_cmd.process_mute_command(cmd, 2, 'undo', 'block', 'undo')
		self.assertFalse(await incoming.process_mute_incoming(self.msg, 2))
		self.msg.delete.assert_not_awaited()
		self.assertTrue(await models.is_user_muted(2, 8, 5))
		self.assertTrue(await models.is_user_muted(3, 7, 5))

	async def test_f54_foreign_row_unchanged(self):
		key = (await models.get_muted_users(3))[0]['id']
		self.assertIsNone(await models.remove_muted_user_by_id(2, key))
		self.assertTrue(await models.is_user_muted(3, 7, 5))
		self.assertTrue(await models.is_user_muted(2, 7, 5))

	async def test_f55_clear_is_scoped(self):
		await models.add_muted_user(2, 8, 'other', 6, 'other')
		with patch.object(asyncio, 'sleep', AsyncMock()):
			await mute.clear_all_muted(Record(sender_id=2), None)
		self.assertFalse(await models.get_muted_users(2))
		self.assertEqual(self.screen.await_args.args[2], i18n.text(2, 'mute.no_muted'))
		self.assertTrue(await models.is_user_muted(3, 7, 5))

	async def test_f56_no_reply_when_disabled(self):
		await models.add_list(2, 'test', ['example'])
		key = (await models.get_lists(2))[0]['list_id']
		for setting, allowed, active in [(0, True, key), (1, False, key), (1, True, None)]:
			with self.subTest(setting=setting, allowed=allowed, active=active):
				await models.update_settings(2, mute_reply=setting, active_list_id=active)
				self.msg.delete.reset_mock()
				await incoming.process_mute_incoming(self.msg, 2, reply_enabled=allowed)
				self.msg.delete.assert_awaited_once()
				self.send.assert_not_awaited()
				self.msg.client.send_message.assert_not_awaited()

	async def test_f53_unmute_during_lookup_protects_message(self):
		async def stale_read(*args):
			await incoming.unmuted(2, 7, 5)
			return True
		with patch.object(models, 'is_user_muted', side_effect=stale_read):
			await incoming.process_mute_incoming(self.msg, 2)
		self.msg.delete.assert_not_awaited()
		self.send.assert_not_awaited()


class Boundaries(Case):
	async def test_f04_timeout_disconnects_only_expired_attempt(self):
		client = AsyncMock()
		other = Record()
		attempts = {2: {'timer': asyncio.current_task(), 'client': client}, 3: other}
		delay = AsyncMock()
		with patch.object(linking, 'attempts', attempts), patch.object(asyncio, 'sleep', delay):
			await linking.expire(2)
		delay.assert_awaited_once_with(600)
		client.disconnect.assert_awaited_once()
		self.assertEqual(attempts, {3: other})


	async def test_f52_cancel_then_confirm(self):
		from handlers.owner import advanced
		from handlers.owner import advanced_view
		self.enterContext(patch.object(advanced, 'confirmation', {}))
		self.enterContext(patch.object(advanced_view, 'show'))
		self.enterContext(patch.object(advanced, 'panel'))
		actor = Record(sender_id=1)
		for uid in (1, 2):
			await jobs.start(uid, 7, 'send', asyncio.Event().wait())
		await advanced.route(actor, None, 'stop')
		stale = 'halt_' + advanced.confirmation['token']
		await advanced.route(actor, None, 'cancel')
		await advanced.route(actor, None, stale)
		self.assertTrue(jobs.is_running(2, 7))
		await advanced.route(actor, None, 'stop')
		await advanced.route(actor, None, 'halt_' + advanced.confirmation['token'])
		self.assertFalse(jobs.is_running(2, 7))
		self.assertTrue(jobs.is_running(1, 7))

	async def test_f57_private_records_do_not_cross_accounts(self):
		await models.add_user(3)
		for uid in (2, 3):
			await models.add_monitored_user(uid, 42, 'fixture')
		for paused in (True, False):
			await models.update_monitor_status(2, 42, paused)
			self.assertEqual((await models.get_monitored_user(2, 42))['is_paused'], paused)
			self.assertFalse((await models.get_monitored_user(3, 42))['is_paused'])
		await models.remove_monitored_user(2, 42)
		self.assertIsNone(await models.get_monitored_user(2, 42))
		self.assertIsNotNone(await models.get_monitored_user(3, 42))

	async def test_f60_exception_is_local_to_chat(self):
		from database import exclusions
		for chat in (7, 8):
			self.assertEqual(await models.toggle_excluded_messages(chat, [11, 11]), (True, 1))
		async with exclusions.shared(7) as first, exclusions.shared(8) as second:
			self.assertEqual(first[1], {11})
			self.assertEqual(await models.toggle_excluded_messages(7, [11]), (False, 0))
			self.assertFalse(first[1])
			self.assertEqual(second[1], {11})

	async def test_f53_mute_registration_scoped_to_one_chat(self):
		cmd = Record(chat_id=7, chat=Record(title='lab'), message=Record(reply_to_msg_id=9),
			delete=AsyncMock(), get_reply_message=AsyncMock(return_value=Record(sender_id=5, sender=None)))
		await mute_cmd.process_mute_command(cmd, 2, 'block', 'block', 'undo')
		self.assertTrue(await models.is_user_muted(2, 7, 5))
		self.assertFalse(await models.is_user_muted(2, 8, 5))
		self.assertFalse(await models.is_user_muted(1, 7, 5))


class DefensiveChecks(Case):
	async def test_f58_private_notifications(self):
		from collections import OrderedDict
		from utils import ui
		bot = AsyncMock()
		with patch.object(sessions, 'bot_client', bot), patch.object(ui, 'recent', OrderedDict()):
			for uid in (2, 2, 3):
				await ui.send_notification(uid, f'private-{uid}', topic='fixture')
		self.assertEqual([call.args for call in bot.send_message.await_args_list], [(2, 'private-2'), (3, 'private-3')])
		button = bot.send_message.await_args_list[0].kwargs['buttons'][-1][0]
		self.assertEqual(button.type.data, b'close_notif')
		message = Record(sender_id=2, data=button.type.data, delete=AsyncMock())
		await click_start_button(bot, message)
		message.delete.assert_awaited_once()
		bot.delete_messages.assert_not_awaited()

	async def test_f59_shutdown_stops_only_this_account(self):
		from managers import keep_online
		with patch.object(keep_online, '_tasks', {}):
			work = {uid: asyncio.create_task(asyncio.Event().wait()) for uid in (2, 3)}
			keep_online._tasks.update(work)
			try:
				await sessions.stop_session(2)
				self.assertTrue(work[2].cancelled())
				self.assertFalse(keep_online.is_running(2))
				self.assertTrue(keep_online.is_running(3))
			finally:
				for job in work.values():
					job.cancel()
				await asyncio.gather(*work.values(), return_exceptions=True)

	async def test_f70_log_privacy(self):
		from handlers.user.report import task
		bot = AsyncMock()
		marker = 'private-fixture-739'
		with patch.object(task, 'rounds', side_effect=RuntimeError(marker)), self.assertLogs(level='ERROR') as log:
			await task.run_report_task(bot, 2, {'ids': [1]}, 99)
		self.assertNotIn(marker, str(log.output))
		self.assertNotIn(marker, bot.edit_message.await_args.args[2])
		self.assertIn('RuntimeError', str(log.output))
