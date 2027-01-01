"""Follow actual registered callbacks with local SQLite and a recording transport."""

import asyncio
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, Mock, patch

from telethon import events, types, errors
import main
from database import models
from handlers.common import guide
from handlers.owner import advanced
from handlers.owner import member_accounts
from handlers.user import monitor
from handlers.user import monitor_notices
from managers import client_events, access, session_manager as sessions, recovery, keep_online
from tests import test_functional_ui as screens
from utils import ui, localization as lang


class Routes(screens.ScreenCase):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.handlers = []
		self.bot.add_event_handler = Mock(side_effect=lambda cb, builder: self.handlers.append((cb, builder)))
		self.bot.build_reply_markup = Mock(return_value=None)
		self.bot.gate = lambda uid: asyncio.Lock()
		self.enterContext(patch.object(recovery, 'rescue', False))
		self.enterContext(patch.object(sessions, 'bot_client', self.bot))
		self.client = AsyncMock()
		self.client.is_connected = Mock(return_value=True)
		self.enterContext(patch.object(sessions, 'clients', {2: self.client}))
		await models.save_session(2, 'fixture')
		access.register_access(self.bot)
		advanced.register(self.bot)
		main.register(self.bot)

	async def click(self, data, uid=2):
		e = screens.event(uid, data)
		e.query = Row(data=data)
		e.client, e.is_private, e.message_id = self.bot, True, 123
		e.get_input_chat = AsyncMock(return_value=types.InputPeerSelf())
		matches = []
		for callback, builder in self.handlers:
			if isinstance(builder, events.CallbackQuery) and builder.filter(e):
				matches.append(callback)
				try:
					await callback(e)
				except events.StopPropagation:
					break
		self.assertEqual(len(matches), 2, data)
		return e

	async def test_monitor_person_lifecycle(self):
		await self.click(b'user_settings')
		self.assertIn(b'monitor_dashboard', self.buttons())
		await self.click(b'monitor_dashboard')
		await self.click(b'monitor_add')
		self.assertEqual(ui.get_state(2), 'monitor_add')
		self.bot.get_entity.return_value = types.User(42, first_name='Dana')
		await monitor.add_monitor_process(screens.event(text='42'), self.bot)
		self.assertIn(b'monitor_manage_42', self.buttons())
		await self.click(b'monitor_manage_42')
		self.assertIn(b'monitor_toggle_42', self.buttons())
		for paused in (True, False):
			await self.click(b'monitor_toggle_42')
			self.assertEqual((await models.get_monitored_user(2, 42))['is_paused'], paused)
		await self.click(b'monitor_delete_42')
		await self.click(b'monitor_manage_42')
		self.assertNotIn(b'monitor_manage_42', self.buttons())
		self.assertFalse(await models.get_monitored_users(2))
		e = await self.click(b'delnotif')
		e.delete.assert_awaited_once()
		e.delete.side_effect = OSError
		await monitor_notices.delete_notification(e, self.bot)
		self.assertEqual(e.delete.await_count, 2)

	async def test_notification_text_rules(self):
		from handlers.user import monitor_notices
		# البند 55: 350 حرفاً كحد أقصى مع إشارة واضحة.
		long_text = 'ا' * 4096
		shown = monitor_notices.excerpt(2, Row(message=Row(id=1, message=long_text)))
		self.assertTrue(shown.startswith('ا' * 350))
		self.assertIn(lang.text(2, 'monitor.too_long'), shown)
		self.assertEqual(monitor_notices.excerpt(2, Row(message=Row(id=1, message='قصير'))), 'قصير')
		# البند 53: وسيط بلا وصف يظهر بنوعه.
		self.assertEqual(monitor_notices.excerpt(2, Row(message=Row(id=1, message='', photo=object()))), lang.text(2, 'monitor.media_photo'))
		self.assertEqual(monitor_notices.excerpt(2, Row(message=Row(id=1, message='', voice=object()))), lang.text(2, 'monitor.media_voice'))
		self.assertEqual(monitor_notices.excerpt(2, Row(message=Row(id=1, message='', document=object()))), lang.text(2, 'monitor.media_document'))
		# البند 54: الرابط فقط لقناة باسم أو معرّف -100.
		self.assertEqual(monitor_notices.message_link(Row(username='team'), -1001234567890, 55), 'https://t.me/team/55')
		self.assertEqual(monitor_notices.message_link(types.Channel(id=-1001234567890, title='T', photo=None, date=None), -1001234567890, 55), 'https://t.me/c/1234567890/55')
		self.assertIsNone(monitor_notices.message_link(types.Chat(id=12345, title='Old', photo=None, participants_count=3, date=None, version=1), 12345, 55))

	async def test_monitor_saved_without_panel(self):
		from handlers.user import monitor
		e = Row(sender_id=2, chat_id=7, delete=AsyncMock(), message=Row(text='@dana'), answer=AsyncMock())
		client = AsyncMock()
		client.get_entity.return_value = types.User(id=42, first_name='Dana', photo=None, access_hash=1)
		with patch.object(monitor, 'get_state', Mock(return_value='monitor_add')), \
			patch.object(monitor.models, 'add_monitored_user', AsyncMock()), \
			patch.object(monitor, 'monitor_dashboard', AsyncMock(side_effect=OSError)), \
			patch.object(monitor, 'send_or_edit', AsyncMock()) as show:
			await monitor.add_monitor_process(e, client)
		# البند 52: لا رسالة «لم يتم العثور» بعد حفظ ناجح.
		self.assertEqual(show.await_args.args[2], lang.text(2, 'monitor.saved_no_panel'))

	async def test_group_notifications_and_suppression(self):
		await models.add_monitored_user(2, 42, 'Dana')
		chat = types.Channel(id=-1001234567890, title='Team', username='team_public', photo=None, date=None)
		e = Row(
			client=self.client,
			chat_id=-1001234567890,
			is_group=True,
			sender_id=42,
			out=False,
			message=Row(id=55, message='meeting', fwd_from=None),
			get_sender=AsyncMock(return_value=Row(first_name='Dana')),
			get_chat=AsyncMock(return_value=chat),
		)
		for name, path in [('team_public', 'team_public'), (None, 'c/1234567890')]:
			client_events.seen.clear()
			chat.username = name
			await client_events.user_message_handler(e, 2)
			# البند 88: الإشعار مهمة مستقلة، فننتظرها قبل الفحص.
			if monitor_notices.notify_tasks:
				await asyncio.gather(*monitor_notices.notify_tasks)
			call = self.bot.send_message.await_args
			self.assertEqual(call.args[0], 2)
			for word in ('Dana', 'Team', 'meeting'):
				self.assertIn(word, call.args[1])
			self.assertEqual(call.kwargs['buttons'][0][0].type.url, f'https://t.me/{path}/55')
		# البند 54: مجموعة أساسية قديمة بلا رابط صالح → لا زر قراءة، ويبقى زر الإغلاق.
		chat = types.Chat(id=12345, title='Old', photo=None, participants_count=3, date=None, version=1)
		e.get_chat = AsyncMock(return_value=chat)
		client_events.seen.clear()
		await client_events.user_message_handler(e, 2)
		if monitor_notices.notify_tasks:
			await asyncio.gather(*monitor_notices.notify_tasks)
		call = self.bot.send_message.await_args
		self.assertEqual(len(call.kwargs['buttons'][0]), 1)
		self.assertEqual(call.kwargs['buttons'][0][0].type.data, b'delnotif')
		self.bot.send_message.reset_mock()
		for obj, attr, value in [
			(e, 'out', True),
			(e, 'is_group', False),
			(e.message, 'fwd_from', True),
			(e, 'client', None),
			(e, 'sender_id', 45),
		]:
			with patch.object(obj, attr, value):
				await monitor_notices.check_and_notify_monitored_message(e, 2)
			if monitor_notices.notify_tasks:
				await asyncio.gather(*monitor_notices.notify_tasks)
		await models.update_monitor_status(2, 42, True)
		await monitor_notices.check_and_notify_monitored_message(e, 2)
		if monitor_notices.notify_tasks:
			await asyncio.gather(*monitor_notices.notify_tasks)
		self.bot.send_message.assert_not_awaited()
		await models.update_monitor_status(2, 42, False)
		self.bot.send_message.side_effect = OSError
		with self.assertLogs(level='WARNING'):
			await monitor_notices.check_and_notify_monitored_message(e, 2)
			if monitor_notices.notify_tasks:
				await asyncio.gather(*monitor_notices.notify_tasks)
		self.assertTrue(await models.get_monitored_user(2, 42))

	async def test_monitor_notification_is_detached(self):
		from managers import process_manager as jobs
		await models.add_monitored_user(2, 42, 'Dana')
		chat = types.Channel(id=-1001234567890, title='Team', photo=None, date=None)
		e = Row(client=self.client, chat_id=-1001234567890, is_group=True, sender_id=42, out=False,
			message=Row(id=56, message='hi', fwd_from=None), get_sender=AsyncMock(return_value=Row(first_name='Dana')),
			get_chat=AsyncMock(return_value=chat))
		monitor_notices.notify_tasks.clear()
		await monitor_notices.check_and_notify_monitored_message(e, 2)
		# البند 88: الإشعار مهمة مستقلة، وسحب صلاحية المراقبة يلغيها وحدها.
		self.assertEqual(len(monitor_notices.notify_tasks), 1)
		jobs.cancel_feature('monitor')
		await asyncio.gather(*list(monitor_notices.notify_tasks), return_exceptions=True)
		self.bot.send_message.assert_not_awaited()
		monitor_notices.notify_tasks.clear()

	async def test_monitor_names_refresh(self):
		from managers import session_manager
		client = AsyncMock()
		client.get_entity.return_value = Row(first_name='New')
		rounds = []
		async def stop(_):
			rounds.append(1)
			if len(rounds) > 1:
				raise asyncio.CancelledError
		with patch.dict(session_manager.clients, {2: client}), \
			patch.object(monitor.models, 'all_monitored_users', AsyncMock(return_value=[dict(db_user_id=2, target_id=42, target_name='Old')])), \
			patch.object(monitor.models, 'update_monitor_name', AsyncMock()) as update, \
			patch.object(monitor.asyncio, 'sleep', stop):
			with self.assertRaises(asyncio.CancelledError):
				await monitor.names(None)
		# البند 58: الاسم يُحدَّث بصمت عند تغيّره.
		update.assert_awaited_once_with(2, 42, 'New')

	async def test_monitor_names_survive_one_failed_row(self):
		# R15: فشل كتابة صف لا يمنع الصف التالي ولا يُسقط المهمة.
		from managers import session_manager
		first, second = AsyncMock(), AsyncMock()
		first.get_entity.return_value = Row(first_name='A')
		second.get_entity.return_value = Row(first_name='B')
		rows = [dict(db_user_id=2, target_id=42, target_name='Old'), dict(db_user_id=3, target_id=43, target_name='Old')]
		update = AsyncMock(side_effect=[OSError('disk'), None])
		with patch.dict(session_manager.clients, {2: first, 3: second}), \
			patch.object(monitor.models, 'all_monitored_users', AsyncMock(return_value=rows)), \
			patch.object(monitor.models, 'update_monitor_name', update):
			await monitor.check_names()
		self.assertEqual(update.await_count, 2)
		update.assert_awaited_with(3, 43, 'B')

	async def test_logger_counts_dropped_records(self):
		import logging, queue
		from utils import logger
		q = queue.Queue(maxsize=2)
		handler = logger.Background(q)
		logger.Background.dropped = 0
		record = logging.LogRecord('t', logging.INFO, __file__, 1, 'x', (), None)
		q.put_nowait(record)
		q.put_nowait(record)
		handler.enqueue(record)
		self.assertEqual(logger.Background.dropped, 1)
		q.get_nowait()
		q.get_nowait()
		handler.enqueue(record)
		summary = q.get_nowait()
		# البند 158: عدّاد واحد للسجلات الساقطة بدل سجل لكل إسقاط.
		self.assertEqual(summary.msg, 'Log records dropped: %d')
		self.assertEqual(summary.args, (1,))

	async def test_online_setting_and_report_cancel(self):
		with patch.object(keep_online, 'start') as start, patch.object(keep_online, 'stop') as stop:
			await self.click(b'settings_keep_online')
			start.assert_called_once_with(2)
			await self.click(b'settings_keep_online')
			stop.assert_awaited_once_with(2)
			self.client.is_connected.return_value = False
			await self.click(b'settings_keep_online')
			self.start.assert_awaited_once_with(2)
		await self.click(b'main_menu')
		self.assertIn(b'report_start', self.buttons())
		await self.click(b'report_start')
		self.assertEqual(ui.get_state(2), 'report_links')
		await self.click(b'main_menu')
		self.assertIsNone(ui.get_state(2))
		self.client.assert_not_awaited()

	async def test_private_and_shared_list_navigation(self):
		await self.click(b'user_lists')
		await self.click(b'lists_custom')
		await self.click(b'lists_custom_create')
		self.assertEqual(ui.get_state(2), 'list_ask_name')
		await self.click(b'lists_custom')
		self.assertIsNone(ui.get_state(2))
		await self.click(b'lists_ready', 1)
		self.assertIn(b'lists_create_ready', self.buttons())
		await self.click(b'lists_create_ready', 1)
		self.assertTrue(ui.get_data(1)['is_ready'])
		await self.click(b'list_select_999')
		self.assertIn(b'lists_ready', self.buttons())

	async def test_member_confirmation_through_filters(self):
		await self.click(b'owner_members', 1)
		await self.click(b'member_show_2', 1)
		await self.click(b'member_purge_2', 1)
		key = next(k for k in self.buttons() if k.startswith(b'member_confirm_'))
		with patch.object(member_accounts, 'purge_member', return_value=False) as remove:
			await self.click(key, 1)
			self.assertIn(b'owner_members', self.buttons())
			await self.click(key, 1)
			remove.assert_awaited_once_with(2)
		self.assertTrue(await models.get_user(2))

	async def test_guide_access_errors_and_language(self):
		await self.click(b'guide:manage')
		self.assertIsNone(ui.get_state(2))
		await self.click(b'guide:manage', 1)
		self.assertIn(b'guide:sections:ar', self.buttons())
		await self.click(b'guide:sections:ar', 1)
		await self.click(b'guide:group:ar:settings', 1)
		await self.click(b'guide:edit:ar:transfer_warning', 1)
		self.assertIn(lang.text(1, 'settings.warning_note'), self.bot.edit_message.await_args.args[2])
		for value in ('', 'x' * 3201):
			with self.assertRaises(events.StopPropagation):
				await guide.receive(Row(sender_id=1, is_private=True, raw_text=value), self.bot)
			self.assertEqual(ui.get_state(1), 'guide_edit')
		self.bot.side_effect = errors.MessageNotModifiedError(None)
		await self.click(b'guide:open')
		self.assertEqual(ui.last_messages[2], 123)
		self.bot.side_effect = errors.BadRequestError(None, 'offline')
		with self.assertLogs(level='WARNING'):
			await self.click(b'guide:open')
		self.assertEqual(self.bot.edit_message.await_args.args[2], lang.text(2, 'guide.failure'))
		await guide.preview(Row(sender_id=1, get_input_chat=AsyncMock()), self.bot, 'ar', 'online', 'sample')
		self.assertNotEqual(ui.get_state(1), 'guide_preview')

	async def test_owner_only_callbacks_do_not_write(self):
		await self.click(b'owner_members')
		await self.click(b'member_add')
		await self.click(b'member_remove_2')
		await self.click(b'owner_commands')
		await self.click(b'advanced_menu')
		self.bot.send_message.assert_not_awaited()
		self.assertTrue(await models.allowed(2))
		self.assertIsNone(ui.get_state(2))
