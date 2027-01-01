"""Pause work at explicit boundaries and check the observable outcome."""

import asyncio
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, Mock, patch

from telethon import errors, events, types
from database import models, db
from handlers.owner import members, advanced
from handlers.owner import member_accounts
from handlers.owner import advanced_view, backup_job
from handlers.user import (
	mute_incoming as mute,
	interaction_reply as replies,
	lists,
	list_editor,
	sending_task,
)
from handlers.user import item_sender, list_items
from handlers.user import mute_confirm, mute_order
from handlers.user import list_media
from handlers.user.delete import commands, engine
from handlers.user.delete.progress import Progress
from managers import access, client_events, keep_online, permissions, process_manager as jobs, recovery
from managers import session_manager as sessions
from tests import test_functional_ui as screens
from utils import ui, localization as lang


class InFlight(screens.ScreenCase):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(mute, checking={}, pending={}, queues={}))
		self.enterContext(patch.object(sessions, 'bot_client', self.bot))
		self.enterContext(patch.object(ui, 'recent', OrderedDict()))
		self.event = Row(client=AsyncMock(), chat_id=7, sender_id=9, delete=AsyncMock(), id=30)
		self.event.client.get_entity.return_value = Row(first_name='Sam')
		await models.add_list(2, 'demo', ['A', 'B'])
		await models.update_settings(2, mute_reply=1, active_list_id=1, interval_ms=100)
		await models.add_muted_user(2, 7, 'test', 9, 'user')

	async def test_revoke_while_checking_mute(self):
		started, release = asyncio.Event(), asyncio.Event()

		async def checking(*args):
			started.set()
			await release.wait()
			return True

		with patch.object(models, 'is_user_muted', checking):
			task = asyncio.create_task(mute.process_mute_incoming(self.event, 2))
			await asyncio.wait_for(started.wait(), 2)
			mute.revoke('mute')
			release.set()
			self.assertTrue(await task)
		self.event.delete.assert_not_awaited()
		self.assertFalse(mute.checking)

	async def test_revoke_during_reply(self):
		started = asyncio.Event()

		async def lookup(uid):
			started.set()
			await asyncio.Event().wait()

		self.event.client.get_entity.side_effect = lookup
		task = asyncio.create_task(mute.process_mute_incoming(self.event, 2))
		await asyncio.wait_for(started.wait(), 2)
		mute.revoke('mute_reply')
		self.assertTrue(await asyncio.wait_for(task, 2))
		self.assertFalse(mute.queues)
		self.assertFalse(mute.pending)
		self.event.client.send_message.assert_not_awaited()

	async def test_missing_or_restricted_mute_content(self):
		for items in ([], [dict(type='media', file_path='data/media/2/missing')]):
			await models.update_list(1, 2, 'demo', items)
			self.assertTrue(await mute.process_mute_incoming(self.event, 2))
		await models.add_list(1, 'shared', ['shared'], is_ready=True)
		await models.update_settings(2, active_list_id=2)
		permissions.restricted.add('ready')
		self.assertTrue(await mute.process_mute_incoming(self.event, 2))
		self.event.client.send_message.assert_not_awaited()
		permissions.restricted.clear()
		# البند 45: فشل حذف الوارد يمنع الرد ويمنع استهلاك عنصر من القائمة.
		self.event.delete.side_effect = OSError
		with self.assertLogs(level='WARNING'):
			self.assertTrue(await mute.process_mute_incoming(self.event, 2))
		self.event.client.send_message.assert_not_awaited()
		self.assertFalse(mute.pending)
		self.assertFalse(mute.queues)

	async def test_revoke_reply_keeps_mute_check(self):
		ticket = object()
		mute.checking[ticket] = (2, 7, 5)
		mute.queues[(2, 7, 1)] = object()
		mute.revoke('mute_reply')
		self.assertIn(ticket, mute.checking)
		self.assertNotIn((2, 7, 1), mute.queues)
		mute.revoke('mute')
		self.assertNotIn(ticket, mute.checking)

	async def test_invalidated_anonymous_commands_never_persist(self):
		client = AsyncMock()
		event = Row(client=client, chat_id=7, message=Row(id=18))
		with patch.dict(sessions.clients, {2:client}), patch.object(mute_confirm, 'confirm', {}):
			await mute_confirm.ask_group(2, event, 7, ('chat','target'))
			first, = mute_confirm.confirm
			await mute_confirm.ask_group(2, event, 7, ('chat','target'))
			self.assertNotIn(first, mute_confirm.confirm)
			record, = mute_confirm.confirm.values()
			for item in (dict(record, client=None), dict(record, target_id=8), dict(record, expires=0)):
				await mute.confirm_group(item)
			with patch.object(access, 'membership', AsyncMock(return_value=None)):
				await mute.confirm_group(record)
			with patch.object(permissions, 'allowed', return_value=False):
				await mute.confirm_group(record)
			self.assertFalse(await models.is_user_muted(2, 7, 7))
			record['expires'] = 0
			self.bot.send_message.side_effect = OSError
			await mute_confirm.ask_group(2, event, 7, ('chat','target'))
			self.assertFalse(mute_confirm.confirm)
			with patch.object(sessions, 'bot_client', None):
				await mute_confirm.ask_group(2, event, 7, ('chat','target'))
			self.assertFalse(mute_confirm.confirm)

	async def test_anonymous_command_requires_consent_before_storage(self):
		from handlers.user import mute_cmd, mute as panel
		client = AsyncMock()
		event = Row(client=client, chat_id=7, chat=None, is_group=True, delete=AsyncMock(),
			message=Row(id=52, reply_to_msg_id=51), get_reply_message=AsyncMock(return_value=Row(sender_id=7, sender=None)))
		with patch.dict(sessions.clients, {2:client}), patch.multiple(mute_confirm, confirm={}), patch.multiple(mute_order, since={}):
			for yes in (False, True):
				await mute_cmd.process_mute_command(event, 2, 'm', 'm', 'u')
				self.assertFalse(await models.is_user_muted(2, 7, 7))
				token, = mute_confirm.confirm
				click = Row(sender_id=3, data=f'mute_group_yes_{token}'.encode(), delete=AsyncMock())
				await panel.group_confirm(click, self.bot, True)
				self.assertIn(token, mute_confirm.confirm)
				click.sender_id = 2
				await panel.group_confirm(click, self.bot, yes)
				self.assertFalse(mute_confirm.confirm)
				self.assertEqual(bool(await models.is_user_muted(2, 7, 7)), yes)
			client.delete_messages.assert_not_awaited()
			await mute.process_mute_incoming(Row(client=client, sender_id=7, chat_id=7, message=Row(id=60),
				is_group=True, delete=AsyncMock()), 2)
			self.assertFalse(mute_confirm.confirm)

	async def test_anonymous_group_mute_needs_confirmation(self):
		await models.add_muted_user(2, 7, 'test', 7, 'group')
		event = Row(client=AsyncMock(), chat_id=7, sender_id=7, is_group=True, delete=AsyncMock(), id=40, message=Row(date=None))
		with patch.multiple(mute, checking={}, pending={}, queues={}), patch.multiple(mute_order, since={}), patch.multiple(mute_confirm, confirm={}):
			self.assertTrue(await mute.process_mute_incoming(event, 2))
			self.assertTrue(await mute.process_mute_incoming(event, 2))
			self.bot.send_message.assert_awaited_once()
			call = self.bot.send_message.await_args
			token = call.kwargs['buttons'][0][0].type.data.decode().rsplit('_', 1)[-1]
			record = mute_confirm.take_confirm(token)
			self.assertEqual((record['chat_id'], record['target_id']), (7, 7))
			self.assertIsNone(mute_confirm.take_confirm(token))
		event.delete.assert_not_awaited()
		call = self.bot.send_message.await_args
		self.assertEqual(call.args[0], 2)
		self.assertEqual(len(call.kwargs['buttons'][0]), 2)
		# الخاص ليس مجموعة: الكتم الشخصي يبقى فورياً بلا تنبيه.
		await models.add_muted_user(2, 9, 'private', 9, 'person')
		private = Row(client=AsyncMock(), chat_id=9, sender_id=9, is_private=True, delete=AsyncMock(), id=41, message=Row(date=None))
		private.client.get_entity.return_value = Row(first_name='Name')
		with patch.multiple(mute, checking={}, pending={}, queues={}), patch.multiple(mute_order, since={}), patch.multiple(mute_confirm, confirm={}):
			self.assertTrue(await mute.process_mute_incoming(private, 2))
		private.delete.assert_awaited_once()
		self.assertFalse(mute_confirm.confirm)

	async def test_older_prompt_cannot_touch_newer_group(self):
		# R06: لكل حالة رمزها؛ ضغط التنبيه الأقدم ينفّذ حالته هو ولا يمسّ المجموعة الأحدث.
		from handlers.user import mute as mute_panel
		events_ = {}
		for chat_id in (7, 8):
			await models.add_muted_user(2, chat_id, 'g', chat_id, 'group')
			event = Row(client=AsyncMock(), chat_id=chat_id, sender_id=chat_id, is_group=True, delete=AsyncMock(), id=chat_id, message=Row(date=None, id=chat_id))
			with patch.multiple(mute, checking={}, pending={}, queues={}), patch.multiple(mute_order, since={}), patch.multiple(mute_confirm, confirm={}):
				self.assertTrue(await mute.process_mute_incoming(event, 2))
				events_[chat_id] = (event, dict(mute_confirm.confirm))
		confirm = {}
		for chat_id, (_, snapshot) in events_.items():
			confirm.update(snapshot)
		oldest = min(confirm, key=lambda token: confirm[token]['message_id'])
		with patch.multiple(mute, checking={}, pending={}, queues={}), patch.multiple(mute_order, since={}), patch.multiple(mute_confirm, confirm=confirm):
			callback = Row(sender_id=2, delete=AsyncMock(), data=f'mute_group_yes_{oldest}'.encode())
			await mute_panel.group_confirm(callback, self.bot, True)
			events_[7][0].client.delete_messages.assert_awaited_once_with(7, [7])
			events_[8][0].client.delete_messages.assert_not_awaited()
			self.assertEqual([record['chat_id'] for record in mute_confirm.confirm.values()], [8])

	async def test_expired_and_cleaned_confirmations(self):
		# R06: التأكيد ينتهي بوقته، ويُمسح عند إلغاء الكتم مع بقاء تأكيد حساب آخر.
		from handlers.user import mute_incoming as mute
		from handlers.user import mute_confirm
		record = dict(user_id=2, chat_id=7, target_id=7, expires=1.0)
		with patch.multiple(mute_confirm, confirm={'a': record, 'b': dict(record, user_id=3, expires=float('inf'))}):
			self.assertIsNone(mute_confirm.take_confirm('a'))
			await mute.unmuted(2)
			self.assertEqual(list(mute_confirm.confirm), ['b'])
			mute_confirm.clear_confirms(3)
			self.assertFalse(mute_confirm.confirm)

	async def test_group_confirmation_yes_and_no(self):
		from handlers.user import mute as mute_panel
		client = AsyncMock()
		record = dict(user_id=2, client=client, chat_id=7, target_id=7, message_id=40,
			settings=dict(mute_reply=1, active_list_id=1, random_send=0))
		with patch.multiple(mute, checking={}, pending={}, queues={}), patch.multiple(mute_order, since={}), patch.multiple(mute_confirm, confirm={}):
			await mute.confirm_group(record)
		client.delete_messages.assert_awaited_once_with(7, [40])
		client.send_message.assert_awaited_once()
		client.reset_mock()
		callback = Row(sender_id=2, delete=AsyncMock(), data=b'mute_group_no_tok1')
		with patch.multiple(mute, checking={}, pending={}, queues={}), patch.multiple(mute_order, since={}), patch.multiple(mute_confirm, confirm={'tok1': dict(record, expires=float('inf'))}):
			await mute_panel.group_confirm(callback, self.bot, False)
		callback.delete.assert_awaited_once()
		client.delete_messages.assert_not_awaited()
		self.assertFalse(mute_confirm.confirm)
		# R06: رمز قديم لحالة أخرى لا ينفّذ على الحالة الجديدة.
		other = dict(record, chat_id=8, message_id=50, expires=float('inf'))
		callback = Row(sender_id=2, delete=AsyncMock(), data=b'mute_group_yes_old')
		with patch.multiple(mute, checking={}, pending={}, queues={}), patch.multiple(mute_order, since={}), patch.multiple(mute_confirm, confirm={'new': other}):
			await mute_panel.group_confirm(callback, self.bot, True)
			self.assertIn('new', mute_confirm.confirm)
		client.delete_messages.assert_not_awaited()

	async def test_same_second_uses_message_order(self):
		# R06: داخل الثانية نفسها يفصل ترتيب الرسالة في المحادثة، فلا تُحذف رسالة أقدم من الكتم.
		from datetime import datetime, timezone
		command = datetime.now(timezone.utc)
		self.event.message = Row(date=command, id=99)
		with patch.multiple(mute, checking={}, pending={}, queues={}), patch.multiple(mute_order, since={}):
			mute_order.mark_muted(2, 7, 9, command, 100)
			self.assertTrue(await mute.process_mute_incoming(self.event, 2))
			self.event.delete.assert_not_awaited()
			self.event.message = Row(date=command, id=101)
			self.assertTrue(await mute.process_mute_incoming(self.event, 2))
		self.event.delete.assert_awaited_once()

	async def test_mute_starts_at_execution(self):
		from datetime import datetime, timedelta, timezone
		from handlers.user import mute_cmd
		command = datetime.now(timezone.utc)
		self.event.message = Row(date=command - timedelta(seconds=30))
		with patch.multiple(mute, checking={}, pending={}, queues={}), patch.multiple(mute_order, since={}):
			mute_order.mark_muted(2, 7, 9, command)
			self.assertTrue(await mute.process_mute_incoming(self.event, 2))
			self.event.message = Row(date=command + timedelta(seconds=1))
			self.assertTrue(await mute.process_mute_incoming(self.event, 2))
		self.event.delete.assert_awaited_once()
		self.event.client.send_message.assert_awaited_once()
		replied = Row(sender_id=None, sender_chat=Row(id=-1001234), sender=Row(title='قناة'))
		cmd = Row(chat_id=7, chat=Row(title='مجموعة'), delete=AsyncMock(), message=Row(reply_to_msg_id=5, date=command, id=42),
			get_reply_message=AsyncMock(return_value=replied))
		with patch.multiple(mute, checking={}, pending={}, queues={}), patch.multiple(mute_order, since={}):
			self.assertTrue(await mute_cmd.process_mute_command(cmd, 2, 'mute', 'mute', 'unmute'))
			# R06: البداية تحمل الوقت وترتيب الرسالة معاً.
			self.assertEqual(mute_order.since[(2, 7, -1001234)], (command, 42))
		self.assertTrue(await models.is_user_muted(2, 7, -1001234))

	async def test_channel_identity_muted_independently(self):
		from datetime import datetime, timezone
		event = Row(client=AsyncMock(), chat_id=7, sender_id=None, sender_chat=Row(id=-1001234),
			delete=AsyncMock(), id=31, message=Row(date=datetime.now(timezone.utc)))
		event.client.get_entity.return_value = Row(first_name='قناة')
		with patch.multiple(mute, checking={}, pending={}, queues={}), patch.multiple(mute_order, since={}):
			self.assertFalse(await mute.process_mute_incoming(event, 2))
			await models.add_muted_user(2, 7, 'test', -1001234, 'قناة')
			self.assertTrue(await mute.process_mute_incoming(event, 2))
		event.delete.assert_awaited_once()
		event.client.send_message.assert_awaited_once()
		self.assertNotIn('قناة ', str(event.client.send_message.await_args))

	async def test_replies_to_same_person_are_ordered(self):
		order = []
		async def send(client, chat_id, item, *args, **kwargs):
			if item == 'A':
				await asyncio.sleep(0.05)
			order.append(item)
		with patch.object(item_sender, 'send_item', send):
			first = asyncio.create_task(mute.process_mute_incoming(self.event, 2))
			await asyncio.sleep(0)
			second = asyncio.create_task(mute.process_mute_incoming(self.event, 2))
			await asyncio.gather(first, second)
		self.assertEqual(order, ['A', 'B'])
		self.assertFalse(mute.locks)

	async def test_lock_key_cleared_after_cancel(self):
		async def send(client, chat_id, item, *args, **kwargs):
			await asyncio.sleep(1)
		with patch.object(item_sender, 'send_item', send):
			task = asyncio.create_task(mute.process_mute_incoming(self.event, 2))
			await asyncio.sleep(0.05)
			self.assertTrue(mute.locks)
			task.cancel()
			with self.assertRaises(asyncio.CancelledError):
				await task
		self.assertFalse(mute.locks)

	async def test_deleting_active_list_cancels_only_that_list(self):
		for key in (1, 2):
			await jobs.start(2, key, 'interaction', replies.InteractionState(['A'], '', '', None, key))
		await lists.delete_list(screens.event(data=b'list_delete_1'), self.bot)
		self.assertFalse(jobs.is_running(2, 1))
		self.assertTrue(jobs.is_running(2, 2))
		self.assertIsNone((await models.get_settings(2))['active_list_id'])

	async def test_stop_waits_for_pending_interaction(self):
		state = replies.InteractionState(['one', 'two'], '', '', None, 1)
		await jobs.start(2, 7, 'interaction', state)
		started = asyncio.Event()

		async def wait(*args, **kwargs):
			started.set()
			await asyncio.Event().wait()

		self.event.client.send_message.side_effect = wait
		handler = asyncio.create_task(replies.process_interaction_reply(self.event, 2))
		await asyncio.wait_for(started.wait(), 2)
		self.assertEqual(await jobs.stop(2, 7, 'kick'), 0)
		self.assertEqual(await jobs.stop(2, 7), 1)
		await asyncio.gather(handler, return_exceptions=True)
		self.assertFalse(jobs.is_running(2, 7))
		self.assertFalse(state.pending)
		self.assertFalse(state.items)

	async def test_cancelled_preparation_never_starts_sender(self):
		async def cancelled():
			asyncio.current_task().cancel()
			try:
				await asyncio.sleep(0)
			except asyncio.CancelledError:
				return await jobs.start(2, 7, 'send', asyncio.sleep(0))

		self.assertFalse(await asyncio.create_task(cancelled()))
		self.assertFalse(jobs.is_running(2, 7))

	async def test_removing_file_during_send_advances_to_text(self):
		path = Path('data/media/2/voice.ogg')
		path.parent.mkdir(parents=True)
		path.write_bytes(b'voice')

		async def disappear(*args, **kwargs):
			path.unlink()
			raise OSError

		self.event.client.send_file.side_effect = disappear
		items = [dict(type='voice', file_path=str(path)), 'remaining']
		settings = await models.get_settings(2)
		await sending_task.start_sending_task(self.event, None, 2, settings, items)
		await jobs.active_processes[2][7]
		self.assertEqual(self.event.client.send_message.await_args.args[1], 'remaining')
		self.event.client.send_message.side_effect = OSError
		with self.assertLogs(level='ERROR'):
			await sending_task.start_sending_task(self.event, None, 2, settings, ['one', 'two'])
			await jobs.active_processes[2][7]
		self.assertEqual(self.event.client.send_message.await_count, 2)

	async def test_too_long_item_is_skipped_alone(self):
		from telethon import errors as tg_errors
		# البند 105: رفض الطول يتخطى العنصر وحده وتكمل القائمة، والعدّ يتجاهل الترقيم والتشكيل والمسافات.
		self.assertEqual(list_items.count_chars('مَرْحَبًا، بِك!'), 7)
		long_text = 'ا' * (list_items.MAX_ITEM_CHARS + 1)
		settings = await models.get_settings(2)
		self.assertFalse(await sending_task.try_item(self.event.client, 7, long_text))
		self.event.client.send_message.assert_not_awaited()
		self.event.client.send_message.side_effect = tg_errors.MessageTooLongError(request=None)
		self.assertFalse(await sending_task.try_item(self.event.client, 7, 'short'))
		self.event.client.send_message.side_effect = None
		await sending_task.start_sending_task(self.event, None, 2, settings, ['ok'])
		await jobs.active_processes[2][7]
		self.assertEqual(self.event.client.send_message.await_args.args[1], 'ok')

	async def test_entities_survive_mention_and_prefix(self):
		from telethon import types as tg_types
		from handlers.user import list_text
		# البند 164: الإزاحة تُبنى بعد المنشن والبادئة، والكيان خارج النص يُسقط الإرسال إلى نص صرف.
		item = dict(type='text', content='مرحبا بك', entities=[dict(type='bold', offset=0, length=5)])
		built = list_items.build_entities(item, 'سام ', '• ', 'مرحبا بك', '', mention_id=9)
		self.assertIsInstance(built[0], tg_types.MessageEntityMentionName)
		self.assertIsInstance(built[1], tg_types.MessageEntityBold)
		self.assertEqual(built[1].offset, 6)
		self.assertIsNone(list_items.build_entities(dict(item, entities=[dict(type='bold', offset=0, length=50)]), '', '', 'مرحبا بك', ''))
		message = Row(message='سطر أول' + chr(10) + 'مرحبا بك', entities=[tg_types.MessageEntityBold(8, 5)])
		rows = list_text.lines_with_entities(message)
		self.assertEqual([row['content'] for row in rows], ['سطر أول', 'مرحبا بك'])
		self.assertEqual(rows[1]['entities'][0], dict(type='bold', offset=0, length=5))
		self.assertNotIn('entities', rows[0])

	async def test_invalid_entities_fall_back_and_keep_the_mention(self):
		# R13: كيان مخالف يُسقط إلى النص الصرف مع الحفاظ على المنشن المولّد، وبلا إرسال ثانٍ.
		client = AsyncMock()
		client.get_entity.return_value = Row(first_name="سام")
		item = dict(type="text", content="مرحبا", entities=[dict(type="bold", offset=0, length=99)])
		await item_sender.send_item(client, 7, item, mention_id=9)
		client.send_message.assert_awaited_once()
		call = client.send_message.await_args
		text, entities = call.kwargs["parse_mode"](call.args[1])
		self.assertEqual(text, "سام مرحبا")
		self.assertEqual(entities[0].user_id, 9)
	async def test_pre_entity_keeps_language(self):
		# R13: لغة كتلة pre تُحفظ، والقديم بلا لغة يُبنى بلغة فارغة صالحة بلا انهيار.
		from telethon import types as tg_types
		item = dict(type='text', content='print(1)', entities=[dict(type='pre', offset=0, length=8, language='python')])
		built = list_items.build_entities(item, '', '', 'print(1)', '')
		self.assertIsInstance(built[0], tg_types.MessageEntityPre)
		self.assertEqual(built[0].language, 'python')
		legacy = dict(type='text', content='print(1)', entities=[dict(type='pre', offset=0, length=8)])
		built = list_items.build_entities(legacy, '', '', 'print(1)', '')
		self.assertEqual(built[0].language, '')

	async def test_missing_name_is_not_a_numeric_mention(self):
		# R12: غياب الاسم لا يصبح منشناً رقمياً؛ يُجرَّب اللقب ثم يتوقف الإرسال.
		client = AsyncMock()
		client.get_entity.return_value = Row(title='قناة بلا اسم')
		self.assertEqual(await item_sender.resolve_name(client, 9), 'قناة بلا اسم')
		client.get_entity.return_value = Row()
		with self.assertRaises(item_sender.MentionUnavailable):
			await item_sender.resolve_name(client, 9)

	async def test_media_rejection_keeps_name_cache(self):
		# R12: رفض الوسيط لا يمسح ذاكرة الأسماء كلها.
		client = AsyncMock()
		client.send_file.side_effect = errors.MediaEmptyError(None)
		entities = {9: 'سام'}
		item = dict(type='sticker', file_path='/tmp/x.webp')
		with patch.object(list_items.media, 'resolve', lambda path: path), patch.object(list_items, 'available', lambda item, client=None: True):
			self.assertFalse(await sending_task.try_item(client, 7, item, mention_id=9, entities=entities))
		self.assertEqual(entities, {9: 'سام'})

	async def test_keep_online_honours_flood_wait(self):
		from managers import health, keep_online
		# البند 146: الانتظار = المدة المطلوبة + هامش 4 ثوانٍ، وقابل للإلغاء.
		client = AsyncMock()
		client.is_connected = Mock(return_value=True)
		client.side_effect = [errors.FloodWaitError(None, capture=200), asyncio.CancelledError]
		waits = []
		async def sleep(seconds):
			waits.append(seconds)
			if len(waits) > 1:
				raise asyncio.CancelledError
		with patch.dict(sessions.clients, {2: client}), patch.object(keep_online.asyncio, 'sleep', sleep):
			await keep_online._keep_online_loop(2)
		self.assertEqual(waits[0], 204)
		# البند 125: الانقطاع يظهر في حالة النظام.
		health.faults.clear()
		health.note_disconnect(2, 'ConnectionError')
		self.assertIn('ConnectionError', health.last_fault(2))

	async def test_reply_returns_when_person_writes_again(self):
		from handlers.user import reply_target
		# البند 99 مع R12: العودة إلى الرد عند وصول مرجع جديد، بلا جلب لكل عنصر.
		reply_target.restored.clear()
		reply_target.fresh.clear()
		self.event.client.get_entity.return_value = Row(first_name='Sam')
		self.event.client.get_messages.side_effect = [None, None, Row(sender_id=9, chat_id=7, id=55)]

		async def send(chat, text, **kwargs):
			reply_target.arrived(2, 7, 9, 55)

		self.event.client.send_message.side_effect = send
		settings = await models.get_settings(2)
		await sending_task.start_sending_task(self.event, 10, 2, settings, ['one', 'two'], mention_id=9, fallback_mention_id=9)
		await jobs.active_processes[2][7]
		first, second = self.event.client.send_message.await_args_list
		self.assertIsNone(first.kwargs['reply_to'])
		self.assertEqual(second.kwargs['reply_to'], 55)
		self.assertEqual(self.event.client.get_messages.await_count, 3)

	async def test_fallback_does_not_poll_per_item(self):
		# R12: بعد السقوط إلى المنشن لا يُعاد الحل لكل عنصر؛ محاولة واحدة تكفي حتى يصل مرجع جديد.
		from handlers.user import reply_target
		reply_target.restored.clear()
		reply_target.fresh.clear()
		self.event.client.get_entity.return_value = Row(first_name='Sam')
		self.event.client.get_messages.side_effect = [None, None, None, None]
		settings = await models.get_settings(2)
		await sending_task.start_sending_task(self.event, 10, 2, settings, ['one', 'two'], mention_id=9, fallback_mention_id=9)
		await jobs.active_processes[2][7]
		self.assertEqual(self.event.client.get_messages.await_count, 2)
		for call in self.event.client.send_message.await_args_list:
			self.assertIsNone(call.kwargs['reply_to'])

	async def test_foreign_reply_keeps_mention(self):
		from handlers.user import reply_target
		# البند 102: الرد على شخص آخر لا يمنع الإرسال؛ المنشن هو المرجع والرد رابط بصري.
		reply_target.restored.clear()
		self.event.client.get_entity.return_value = Row(first_name='Sam')
		self.event.client.get_messages.return_value = Row(sender_id=5, chat_id=7, id=55)
		settings = await models.get_settings(2)
		await sending_task.start_sending_task(self.event, 55, 2, settings, ['one'], mention_id=9, fallback_mention_id=9)
		await jobs.active_processes[2][7]
		call = self.event.client.send_message.await_args
		self.assertIsNone(call.kwargs['reply_to'])
		self.assertIn('Sam', call.args[1])

	async def test_send_uses_formatting_entities(self):
		item = dict(type='text', content='مرحبا', entities=[dict(type='italic', offset=0, length=5)])
		await item_sender.send_item(self.event.client, 7, item, '• ')
		entities = self.event.client.send_message.await_args.kwargs['formatting_entities']
		self.assertEqual(entities[0].offset, 2)
		self.event.client.send_message.reset_mock()
		await item_sender.send_item(self.event.client, 7, 'عادي')
		self.assertNotIn('formatting_entities', self.event.client.send_message.await_args.kwargs)

		from handlers.user import list_editor
		data = dict(items=[], state='list_ask_content')
		long_line = 'ب' * (list_editor.MAX_ITEM_CHARS + 1)
		e = Row(sender_id=2, message=Row(media=None), delete=AsyncMock())
		with patch.object(list_editor, 'show_count', AsyncMock()) as show:
			await list_editor.add_content(e, AsyncMock(), data, long_line + chr(10) + 'قصير')
			self.assertEqual([item['content'] for item in data['items']], ['قصير'])
			self.assertEqual(show.await_args.args[3], 'too_long')

	async def test_reply_falls_back_to_same_speaker(self):
		self.event.client.get_messages.side_effect = [None, [Row(sender_id=9, chat_id=7, id=55)]]
		await sending_task.start_sending_task(
			self.event, 10, 2, await models.get_settings(2), ['ok'], fallback_mention_id=9
		)
		await jobs.active_processes[2][7]
		self.assertEqual(self.event.client.send_message.await_args.kwargs['reply_to'], 55)

	async def test_inflight_restore_gate(self):
		bot = access.OrderedBot(None, 1, 'offline')
		self.addAsyncCleanup(bot.disconnect)
		deliver = AsyncMock()
		with patch.object(recovery, 'maintenance', True):
			await bot.ordered(2, deliver, 1)
		await bot.deliver(2, deliver, 2, bot.generation - 1)
		deliver.assert_not_awaited()
		await bot.ordered(1, deliver, 3)
		deliver.assert_awaited_once_with(3)
		self.assertFalse(bot.active)
		with patch('telethon.TelegramClient._dispatch_update', new_callable=AsyncMock) as other:
			await bot._dispatch_update(types.UpdateDeleteMessages([], 1, 1))
			other.assert_awaited_once()

	async def test_access_denial_and_notification_close(self):
		event = screens.event()
		event.is_private = False
		with self.assertRaises(events.StopPropagation):
			await access.check(event)
		event.is_private = True
		event.respond = AsyncMock()
		with (
			patch.object(access, 'membership', side_effect=OSError),
			self.assertRaises(events.StopPropagation),
		):
			await access.check(event)
		event.respond.assert_awaited_once()
		event.data = b'close_notif'
		await models.remove_user(2)
		await access.check(event)
		event.answer.assert_not_awaited()

	async def test_failed_notification_cooldown_is_released(self):
		self.bot.send_message.side_effect = [OSError(), Row(id=7)]
		with self.assertLogs(level='ERROR'):
			await ui.send_notification(2, 'offline', topic='status')
		self.assertFalse(ui.recent)
		self.assertEqual((await ui.send_notification(2, 'retry', topic='status')).id, 7)
		await ui.send_notification(2, 'duplicate', topic='status')
		self.assertEqual(self.bot.send_message.await_count, 2)
		ui.recent.update((i, 1) for i in range(511))
		self.bot.send_message.side_effect = None
		await ui.send_notification(2, 'next', topic='other')
		self.assertEqual(len(ui.recent), 512)

	async def test_panel_survives_inaccessible_message(self):
		ui.last_messages[2] = 80
		self.bot.edit_message.side_effect = OSError
		self.bot.delete_messages.side_effect = OSError
		await ui.send_or_edit(Row(chat_id=2), self.bot, 'replacement')
		self.assertEqual(ui.last_messages[2], 123)
		# البند 153 مع R15: الحذف بالعميل المالك للمعرّف وحده، ولا تجربة عميل آخر بلا دليل.
		self.assertEqual(self.bot.delete_messages.await_count, 1)
		self.bot.delete_messages.assert_awaited_with(2, 80)

	async def test_stale_screen_is_removed_by_its_owner_only(self):
		# R15: معرّف شاشة البوت لا يُحذف بجلسة عضو، ومعرّف العضو لا يُحذف بالبوت.
		bot, member = AsyncMock(), AsyncMock()
		bot.send_message.return_value = Row(id=11)
		await ui.send_or_edit(Row(chat_id=2), bot, 'first')
		member.edit_message.side_effect = OSError('not in this namespace')
		member.send_message.return_value = Row(id=22)
		await ui.send_or_edit(Row(chat_id=2), member, 'second')
		bot.delete_messages.assert_awaited_once_with(2, 11)
		member.delete_messages.assert_not_awaited()

	async def test_keep_online_survives_one_ping_failure(self):
		client = AsyncMock(side_effect=[OSError(), None])
		client.is_connected = Mock(return_value=True)
		clock = Row(
			sleep=AsyncMock(side_effect=[None, asyncio.CancelledError]), CancelledError=asyncio.CancelledError
		)
		with patch.object(sessions, 'clients', {2: client}), patch.object(keep_online, 'asyncio', clock):
			await keep_online._keep_online_loop(2)
		self.assertEqual(client.await_count, 2)
		self.assertFalse(client.await_args.args[0].offline)

	async def test_partial_history_failure_keeps_unknown_count(self):
		async def history():
			yield Row(id=12)
			yield Row(id=12)
			yield Row(id=10)
			raise OSError

		progress = Progress('local', 7)
		client = Mock()
		client.delete_messages = AsyncMock()
		with patch.object(engine, 'send_notification') as notify, self.assertLogs(level='WARNING'):
			await engine.execute_delete_units(client, types.User(7), 7, 2, progress, history(), None, False)
		self.assertEqual(progress.reason, 'delete.incomplete')
		self.assertEqual(progress.deleted, 0)
		client.delete_messages.assert_not_awaited()
		notify.assert_awaited_once()

	async def test_external_reply_cannot_start_deletion(self):
		for peer in (types.PeerUser(6), object()):
			msg = Row(message='delete', reply_to_msg_id=11, reply_to=Row(reply_to_peer_id=peer))
			event = Row(message=msg, chat_id=7)
			with patch.object(commands, 'send_notification') as notify:
				await commands.process_delete_command(event, 2, {}, True)
				notify.assert_awaited_once_with(2, lang.text(2, 'delete.same'), group='delete')
			self.assertFalse(jobs.is_running(2, 7))


class FormFailures(screens.ScreenCase):
	async def test_text_import_and_missing_attachment(self):
		msg = Row(file=Row(ext='.txt'), document=True)
		client = AsyncMock()
		event = Row(client=client, message=msg, sender_id=2)
		client.download_media.return_value = 'one\n\n two \n'.encode()
		self.assertEqual([r['content'] for r in await list_media.download(event, {})], ['one', 'two'])
		msg.file.ext = '.jpg'
		client.download_media.return_value = None
		with self.assertRaises(ValueError):
			await list_media.download(event, {})
		self.assertFalse(list(Path('data/media/2').iterdir()))

	async def test_invalid_name_and_invalid_stored_content(self):
		await list_editor.create_list_process(screens.event(text='ignored'), self.bot)
		self.bot.send_message.assert_not_awaited()
		await list_editor.create_list_start(screens.event(), self.bot)
		await list_editor.create_list_process(screens.event(text='   '), self.bot)
		self.assertEqual(ui.get_state(2), 'list_ask_name')
		await lists.view_custom_lists(screens.event(), self.bot)
		for _ in range(2):
			await models.add_list(2, 'same', ['x'])
		await db.execute("UPDATE lists SET content='invalid' WHERE list_id=1")
		await lists.view_custom_lists(screens.event(), self.bot)
		self.assertIn('?', self.buttons()[b'list_manage_1'])
		await lists.append_to_list_start(screens.event(data=b'list_append_1'), self.bot)
		self.assertIsNone(ui.get_state(2))

	async def test_failed_member_lookup_and_logout(self):
		event = screens.event(1, text='candidate')
		await members.add_member_process(event, self.bot)
		event.delete.assert_not_awaited()
		for entity in (
			types.User(3, bot=True),
			types.User(3, deleted=True),
			types.User(3, username='candidate'),
		):
			await members.add_member_start(event, self.bot)
			self.bot.get_entity.return_value = entity
			await members.add_member_process(event, self.bot)
			self.assertEqual(bool(await models.get_user(3)), bool(entity.username))
		await members.add_member_start(event, self.bot)
		self.bot.get_entity.side_effect = OSError
		await members.add_member_process(event, self.bot)
		self.assertEqual(ui.get_state(1), None)
		with patch.object(sessions, 'logout_client', side_effect=OSError):
			self.assertFalse(await member_accounts.purge_member(3))
		self.assertTrue((await models.get_user(3))['is_paused'])

	async def test_busy_backup_does_not_duplicate_work(self):
		with (
			patch.object(backup_job, 'jobs', {asyncio.current_task()}),
			patch.object(backup_job, 'launch') as launch,
		):
			await advanced.save_panel(screens.event(1), self.bot, 'save')
			self.assertEqual(ui.get_state(1), 'backup_progress')
			launch.assert_not_called()
		await advanced.stop_panel(screens.event(1), self.bot, 'stop')
		self.assertEqual(self.bot.edit_message.await_args.args[2], advanced_view.label('none'))

	async def test_duplicate_session_key_stops_only_affected_worker(self):
		client = Mock()
		event = Row(client=client, chat_id=7, out=False)
		worker, other = Mock(), Mock()
		with (
			patch.object(sessions, 'clients', {2: client}),
			patch.object(sessions, 'workers', {2: worker, 3: other}),
		):
			with patch.object(
				client_events, '_handle_message', side_effect=errors.AuthKeyDuplicatedError(None)
			):
				await client_events.handle_session_event(event, 2)
			with (
				patch.object(client_events, '_handle_message', side_effect=ValueError),
				self.assertLogs(level='ERROR'),
			):
				await client_events.handle_session_event(event, 2)
		worker.cancel.assert_called_once()
		other.cancel.assert_not_called()
