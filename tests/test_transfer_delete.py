from datetime import datetime, timezone, timedelta
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch
from telethon import types, functions
from database import models
from handlers.user import block_transfer
from tests.test_events import notice
from tests.support import Case

class Client:
	def __init__(self, msg, group=False):
		self.msg = msg
		self.calls = []
		self.chat = types.Channel(90, 'تجربة', types.ChatPhotoEmpty(), msg.date, creator=True, access_hash=123, broadcast=not group, megagroup=group)
		self.chats = [self.chat]
		self.owner = types.ChannelParticipantCreator(2, types.ChatAdminRights())
		change = types.ChannelAdminLogEventActionParticipantToggleAdmin(types.ChannelParticipant(2, msg.date), self.owner)
		self.log = Record(date=msg.date, user_id=9, action=change)
		rights = types.ChatAdminRights()
		demotion = types.ChannelAdminLogEventActionParticipantToggleAdmin(
			types.ChannelParticipantCreator(9, rights), types.ChannelParticipantAdmin(9, 9, msg.date, rights))
		self.former = Record(date=msg.date, user_id=9, action=demotion)
		self.members = [2, 9]
		self.timeout = False

	async def iter_dialogs(self):
		for chat in self.chats:
			yield Record(entity=chat)

	async def get_entity(self, handle):
		return self.chat

	async def iter_admin_log(self, chat, **kwargs):
		if self.log:
			yield Record(original=self.log)
		if self.former:
			yield Record(original=self.former)

	async def get_participants(self, chat, limit=None, filter=None):
		class People(list):
			pass
		result = People(Record(id=uid) for uid in self.members[:limit])
		result.total = len(self.members)
		return result

	async def get_messages(self, peer, ids):
		return self.msg

	async def __call__(self, request):
		self.calls.append(request)
		if self.timeout:
			raise TimeoutError
		return Record(participant=self.owner, alert=False)

class Fallback(Case):
	async def prepare(self, group=False):
		await models.update_settings(2, block_transfer=1)
		msg = notice('\u26a0\ufe0f تم نقل مجموعة: تجربة إليك.', 'رفض نقل المجموعة') if group else notice()
		msg.date = datetime.now(timezone.utc)
		self.client = Client(msg, group)
		self.event = Record(client=self.client, message=msg, get_input_chat=AsyncMock(return_value=types.InputPeerSelf()))

	def age(self, seconds):
		when = datetime.now(timezone.utc) - timedelta(seconds=seconds)
		self.client.msg.date = when
		self.client.log.date = when
		self.client.former.date = when

	async def run_event(self):
		with patch.object(block_transfer, 'send_notification', AsyncMock()):
			await block_transfer.check_block_transfer(self.event, 2)
		return [type(call) for call in self.client.calls]

	async def test_missing_former(self):
		await self.prepare()
		self.client.former = None
		self.assertNotIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_unrelated_owner(self):
		await self.prepare()
		self.client.log.user_id = 7
		self.assertNotIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_other_members(self):
		await self.prepare()
		self.client.members.extend([3, 4, 5, 6])
		self.assertIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_seven_refused(self):
		await self.prepare()
		self.client.members.extend([3, 4, 5, 6, 7])
		self.assertNotIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_former_left(self):
		await self.prepare()
		self.client.members = [2, 7]
		self.assertIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_group(self):
		await self.prepare(True)
		self.assertEqual(await self.run_event(), [functions.messages.GetBotCallbackAnswerRequest, functions.channels.GetParticipantRequest, functions.channels.DeleteChannelRequest])
		self.assertEqual(self.client.calls[-1].channel.channel_id, 90)
		await self.run_event()
		self.assertEqual(len(self.client.calls), 3)

	async def test_public(self):
		await self.prepare()
		self.client.chat.username = 'sample'
		entities = self.client.msg.get_entities_text()
		self.client.msg.get_entities_text = lambda: entities + [(types.MessageEntityMention(0, 7), '@sample')]
		self.assertIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_no_evidence(self):
		await self.prepare()
		self.client.log = None
		self.assertNotIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_previous_transfer(self):
		await self.prepare()
		self.client.log.date -= timedelta(seconds=10)
		self.assertNotIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_duplicate(self):
		await self.prepare()
		self.client.chats.append(self.client.chat)
		self.assertNotIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_not_owner(self):
		await self.prepare()
		self.client.owner = types.ChannelParticipant(2, self.client.msg.date)
		self.assertNotIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_disabled(self):
		await self.prepare()
		await models.update_settings(2, block_transfer=0)
		self.assertNotIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_unknown_response(self):
		await self.prepare()
		self.client.timeout = True
		self.assertNotIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_late_success(self):
		await self.prepare()
		after = notice()
		after.date = self.client.msg.date
		after.reply_markup = None
		after.message += '\n\u274c تم رفض النقل'
		self.client.get_messages = AsyncMock(side_effect=[self.client.msg, after])
		self.assertNotIn(functions.channels.DeleteChannelRequest, await self.run_event())
		self.assertEqual(self.client.get_messages.await_count, 2)

	async def test_disabled_during_check(self):
		await self.prepare()
		async def read(peer, ids):
			if len(self.client.calls) > 1:
				await models.update_settings(2, block_transfer=0)
			return self.client.msg
		self.client.get_messages = read
		self.assertNotIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_fast_success(self):
		await self.prepare()
		after = notice()
		after.date = self.client.msg.date
		after.reply_markup = None
		after.message += '\n\u274c تم رفض النقل'
		async def read(peer, ids):
			return after if self.client.calls else None
		self.client.get_messages = AsyncMock(side_effect=read)
		self.assertEqual(await self.run_event(), [functions.messages.GetBotCallbackAnswerRequest])
		self.client.get_messages.assert_awaited_once()

	async def test_single_switch(self):
		from handlers.user import settings
		from utils import localization
		localization.load_messages()
		event = Record(sender_id=2)
		with patch.object(settings, 'send_or_edit', AsyncMock()) as screen:
			for value in (0, 1):
				await settings.settings_dashboard(event, None)
				rows = screen.await_args.args[3]
				names = [b.text for row in rows for b in row if b'transfer' in (getattr(b, 'type', b).data or b'')]
				self.assertEqual(len(names), 1)
				self.assertTrue(names[0].startswith('رفض نقل الملكية'))
				self.assertEqual((await models.get_settings(2))['block_transfer'], value)
				await block_transfer.toggle_block_transfer(event, None)

	async def test_five(self):
		await self.prepare()
		self.client.members.extend([3, 4, 5])
		self.assertIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_six_after_snapshot(self):
		await self.prepare()
		n = 0
		async def get(peer, ids):
			nonlocal n
			n += 1
			if n == 2:
				self.client.members.extend([3, 4, 5, 6])
			return self.client.msg
		self.client.get_messages = get
		self.assertIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_reservation_blocks_concurrent_and_recovers_abandoned(self):
		# R07: الحجز الحيّ يمنع محاولة ثانية، والمهجور قبل الإرسال يُستعاد بعد المهلة.
		from handlers.user import block_transfer as guard
		states = {}
		self.assertTrue(guard.take_reservation(states, 11, 1000.0))
		self.assertEqual(states['11']['state'], guard.RESERVED)
		self.assertFalse(guard.take_reservation(states, 11, 1001.0))
		self.assertTrue(guard.take_reservation(states, 11, 1000.0 + guard.RESERVATION_TTL + 1))
		states['11'] = dict(state=guard.RUNNING, at=1000.0)
		self.assertFalse(guard.take_reservation(states, 11, 99999.0))
		states['11'] = dict(state=guard.DONE, at=1000.0)
		self.assertFalse(guard.take_reservation(states, 11, 99999.0))
		self.assertEqual(guard.load_states('["11"]'), {'11': dict(state=guard.DONE, at=None)})

	async def test_count_unavailable(self):
		await self.prepare()
		self.client.get_participants = AsyncMock(side_effect=TimeoutError)
		with patch('handlers.user.transfer_delete.asyncio.sleep', new_callable=AsyncMock) as sleep:
			calls = await self.run_event()
		# 117–118: العدد المجهول لا يجيز الحذف. قراءتان متعذرتان لا تبقيان ما يكفي للتأكيد.
		self.assertNotIn(functions.channels.DeleteChannelRequest, calls)
		counts = [call for call in self.client.get_participants.await_args_list if call.kwargs.get('limit') == 0]
		self.assertEqual(len(counts), 2)
		self.assertEqual([args.args[0] for args in sleep.await_args_list], [1])

	async def test_final_unknown_blocks_delete(self):
		# 117–118: عدد صغير سابق لا يكفي إذا تعذّر تأكيده في القراءتين الباقيتين.
		await self.prepare()
		self.client.get_participants = AsyncMock(side_effect=[Record(total=2), TimeoutError, TimeoutError, TimeoutError])
		with patch('handlers.user.transfer_delete.asyncio.sleep', new_callable=AsyncMock):
			self.assertNotIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_final_retry(self):
		await self.prepare()
		count = AsyncMock(side_effect=[Record(total=2), TimeoutError, Record(total=6)])
		self.client.get_participants = count
		with patch('handlers.user.transfer_delete.asyncio.sleep', new_callable=AsyncMock):
			self.assertIn(functions.channels.DeleteChannelRequest, await self.run_event())
		self.assertEqual(count.await_count, 3)

	async def test_final_seven_refused(self):
		await self.prepare()
		self.client.get_participants = AsyncMock(side_effect=[Record(total=2), Record(total=7)])
		self.assertNotIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_no_second_press_after_timeout(self):
		await self.prepare()
		self.client.timeout = True
		await self.run_event()
		presses = [call for call in self.client.calls if isinstance(call, functions.messages.GetBotCallbackAnswerRequest)]
		self.assertEqual(len(presses), 1)
		self.client.timeout = False
		self.client.calls.clear()
		await self.run_event()
		self.assertEqual([call for call in self.client.calls if isinstance(call, functions.messages.GetBotCallbackAnswerRequest)], [])

	async def test_resume_after_failure_before_send(self):
		await self.prepare()
		self.event.get_input_chat = AsyncMock(side_effect=RuntimeError)
		with patch.object(block_transfer, 'critical', AsyncMock()):
			self.assertNotIn(functions.messages.GetBotCallbackAnswerRequest, await self.run_event())
		self.client.calls.clear()
		self.event.get_input_chat = AsyncMock(return_value=types.InputPeerSelf())
		self.assertIn(functions.messages.GetBotCallbackAnswerRequest, await self.run_event())

	async def test_failure_message_hides_notice_id(self):
		await self.prepare()
		self.event.get_input_chat = AsyncMock(side_effect=RuntimeError)
		with patch.object(block_transfer, 'send_notification', AsyncMock()) as send, patch.object(block_transfer, 'critical', AsyncMock()):
			await block_transfer.check_block_transfer(self.event, 2)
		text = send.await_args.args[1]
		self.assertNotIn(str(self.client.msg.id), text)

	async def test_notice_inside_extended_window(self):
		await self.prepare()
		self.age(120)
		self.assertIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_notice_outside_window(self):
		await self.prepare()
		self.age(200)
		self.assertNotIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_success_message_names_channel(self):
		from handlers.user import previous_owner
		bot, client = AsyncMock(), AsyncMock()
		with patch.object(previous_owner, 'contact', AsyncMock(return_value=('سابق', None))), patch.object(previous_owner, 'enabled', AsyncMock(return_value=True)):
			await previous_owner.notify(bot, client, 2, 'تجربة', (9, Record()))
		text = bot.send_message.await_args.args[1]
		self.assertIn('تجربة', text)
		self.assertIn('تم رفض الملكية تلقائياً', text)

	async def test_search_runs_once(self):
		await self.prepare()
		dialogs, log = self.client.iter_dialogs, self.client.iter_admin_log
		seen = {'dialogs': 0, 'log': 0}
		async def counted_dialogs():
			seen['dialogs'] += 1
			async for item in dialogs():
				yield item
		async def counted_log(*args, **kwargs):
			seen['log'] += 1
			async for item in log(*args, **kwargs):
				yield item
		self.client.iter_dialogs = counted_dialogs
		self.client.iter_admin_log = counted_log
		self.assertIn(functions.channels.DeleteChannelRequest, await self.run_event())
		self.assertEqual(seen, {'dialogs': 1, 'log': 1})

	async def test_count_without_evidence(self):
		await self.prepare()
		self.client.log = None
		self.client.get_participants = AsyncMock(side_effect=TimeoutError)
		self.assertNotIn(functions.channels.DeleteChannelRequest, await self.run_event())

	async def test_cross_in_title(self):
		await self.prepare()
		self.client.msg.message = '\u26a0\ufe0f تم نقل قناة: تجربة \u274c إليك.\nقام المالك السابق لقناة: تجربة \u274c بنقل القناة إليك.'
		self.client.chat.title = 'تجربة \u274c'
		self.assertIn(functions.messages.GetBotCallbackAnswerRequest, await self.run_event())
