"""البنود 117–123 و125: الاحتواء البديل عن الحذف وتذكيرات الملكية ببيانات اصطناعية."""
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch

from telethon import errors, functions, types

import config
from database import db, models
from handlers.owner import member_accounts
from handlers.user import block_transfer, transfer_contain, transfer_delete
from managers import ownership, ownership_check, ownership_notice, ownership_store, permissions, process_manager, session_link, session_manager
from tests.support import Case
from tests.test_events import notice
from tests.test_transfer_delete import Client
from utils import localization as i18n

channels, messages = functions.channels, functions.messages


def person(uid, **values):
	return types.User(uid, access_hash=uid * 7, first_name=f'user {uid}', **values)


class Telegram(Client):
	"""محادثة وهمية تطبق طلبات الاحتواء فعلًا، حتى يفحص الاختبار الحالة لا مجرد الطلب."""
	def __init__(self, msg, group=False, total=8):
		super().__init__(msg, group)
		self.total = total
		self.admins = {2: person(2), 5: person(5, bot=True), 9: person(9, username='former')}
		self.scheduled = [31, 32]
		self.default = None
		self.boosts = None
		self.fail = {}
		self.counts = 0
		self.online = True
		self.others = {}

	def is_connected(self):
		return self.online

	async def iter_admin_log(self, chat, **kwargs):
		yield Record(original=self.log)
		yield Record(original=self.former, entities={9: self.admins.get(9)})

	async def get_participants(self, chat, limit=None, filter=None):
		if limit == 0:
			self.counts += 1
			total = self.total.pop(0) if isinstance(self.total, list) else self.total
			if isinstance(total, Exception):
				raise total
			return Record(total=total)
		return list(self.admins.values())

	def seen(self, kind):
		return [call for call in self.calls if isinstance(call, kind)]

	async def __call__(self, request):
		self.calls.append(request)
		failure = self.fail.get(type(request))
		if isinstance(failure, list):
			failure = failure.pop(0) if failure else None
		if failure:
			raise failure
		return self.answer(request)

	def answer(self, request):
		if isinstance(request, channels.EditAdminRequest):
			self.admins.pop(request.user_id.user_id)
		elif isinstance(request, messages.GetScheduledHistoryRequest):
			return Record(messages=[Record(id=mid) for mid in self.scheduled])
		elif isinstance(request, messages.DeleteScheduledMessagesRequest):
			self.scheduled = [mid for mid in self.scheduled if mid not in request.id]
		elif isinstance(request, messages.EditChatDefaultBannedRightsRequest):
			self.chat.default_banned_rights = request.banned_rights
		elif isinstance(request, channels.GetFullChannelRequest):
			return Record(chats=[self.chat], full_chat=Record(boosts_unrestrict=self.boosts))
		elif isinstance(request, channels.GetChannelsRequest):
			known = {self.chat.id: self.chat, **self.others}
			return Record(chats=[known[item.channel_id] for item in request.id if item.channel_id in known])
		elif isinstance(request, functions.users.GetUsersRequest):
			return [person(item.user_id, username='former') for item in request.id]
		return Record(participant=self.owner)


class Bot:
	def __init__(self):
		self.sent = {}
		self.log = []
		self.next = 100
		self.fail = []

	async def send_message(self, uid, text, buttons=None, **kwargs):
		if self.fail:
			failure = self.fail.pop(0)
			if failure:
				raise failure
		self.next += 1
		self.sent[self.next] = Record(id=self.next, uid=uid, text=text, buttons=buttons or [], options=kwargs)
		self.log.append(self.sent[self.next])
		return self.sent[self.next]

	async def edit_message(self, uid, mid, text, buttons=None, **kwargs):
		self.sent[mid].text = text
		self.sent[mid].buttons = buttons
		return self.sent[mid]

	async def delete_messages(self, uid, mid):
		self.sent.pop(mid, None)


def labels(message):
	return [button.text for row in message.buttons for button in row]


def links(message):
	return [button.type.url for row in message.buttons for button in row if hasattr(button.type, 'url')]


class Ownership(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		i18n.remember(2, 'ar')
		await models.update_settings(2, block_transfer=1)
		await models.save_session(2, 'demo')
		self.bot = Bot()
		self.idle = set()
		self.real_pause = ownership.pause
		self.enterContext(patch.object(ownership, 'pause', self.pause))
		self.enterContext(patch.multiple(ownership_store, users={}, views={}, loaded=None))
		self.enterContext(patch.multiple(ownership, tasks={}, wakes={}, PERIOD=3600, CONFIRM_SECONDS=0))
		self.enterContext(patch.multiple(ownership_check, quiet={}))
		self.enterContext(patch.multiple(ownership_notice, no_profile=set(), working=set()))
		self.enterContext(patch.multiple(session_manager, bot_client=self.bot, clients={}, workers={}))
		self.enterContext(patch.multiple(session_link, ready={}))
		self.enterContext(patch.object(session_manager, 'spawn_worker'))
		self.enterContext(patch.multiple(permissions, restricted=set(), member_restricted=set()))
		self.enterContext(patch.object(block_transfer, 'critical', AsyncMock()))
		self.addAsyncCleanup(self.finish)

	async def finish(self):
		for uid in list(ownership.tasks):
			await ownership.halt(uid)
		await asyncio.gather(*ownership.confirmations)

	def telegram(self, group=False, total=8):
		title, label = ('\u26a0\ufe0f تم نقل مجموعة: تجربة إليك.', 'رفض نقل المجموعة') if group else (
			'\u26a0\ufe0f تم نقل قناة: تجربة إليك.', 'رفض نقل القناة')
		msg = notice(title, label)
		msg.date = datetime.now(UTC)
		client = Telegram(msg, group, total)
		session_manager.clients[2] = client
		return client

	async def receive(self, client):
		event = Record(client=client, message=client.msg, get_input_chat=AsyncMock(return_value=types.InputPeerSelf()))
		with patch('handlers.user.transfer_delete.asyncio.sleep', AsyncMock()):
			await block_transfer.check_block_transfer(event, 2)
		await self.settle()

	async def pause(self, uid):
		self.idle.add(uid)
		try:
			return await self.real_pause(uid)
		finally:
			self.idle.discard(uid)

	async def settle(self):
		"""Wait until every reminder task finished its work and is back to waiting."""
		for _ in range(2000):
			if all(uid in self.idle and not ownership.wakes[uid].is_set() for uid in ownership.tasks):
				return
			await asyncio.sleep(.005)
		self.fail('A reminder task never became idle')

	async def tick(self):
		"""دورة تذكير كاملة كما تنفذها المهمة بعد انقضاء المدة."""
		if await ownership.eligible(2):
			await ownership_check.inspect(2)
			return await ownership_notice.deliver(2)

	async def incident(self, number, group=False, person_=None):
		client = session_manager.clients.get(2) or self.telegram()
		chat = types.Channel(number, f'chat {number}', types.ChatPhotoEmpty(), None, creator=True, access_hash=number,
			broadcast=not group, megagroup=group)
		client.others[number] = chat
		token = await ownership.add(2, chat, 9, person_, datetime.now(UTC))
		await ownership.settle(2, token, True, True)
		await self.settle()
		return token

	def current(self):
		self.assertEqual(len(self.bot.sent), 1, [m.text for m in self.bot.sent.values()])
		return next(iter(self.bot.sent.values()))

	def stored(self):
		return json.loads(Path(config.TRANSFER_REMINDERS).read_text(encoding='utf-8'))['users']

	async def press(self, token, message_id, uid=2):
		event = Record(sender_id=uid, message_id=message_id, data=f'transfer_ok_{token}'.encode(), answer=AsyncMock())
		await ownership.acknowledge(event, self.bot)
		await asyncio.gather(*ownership.confirmations)

	# الاحتواء

	async def test_refused_deletion_protects_and_reminds(self):
		client = self.telegram(total=5)
		client.fail[channels.DeleteChannelRequest] = errors.ChatAdminRequiredError(None)
		await self.receive(client)
		self.assertEqual(len(client.seen(channels.DeleteChannelRequest)), 1)
		self.assertEqual(set(client.admins), {2})
		self.assertIn('فعّلت الحماية الوقائية', self.current().text)
		self.assertEqual(len(self.stored()['2']['items']), 1)
		await self.receive(client)
		self.assertEqual(len(client.seen(channels.DeleteChannelRequest)), 1)

	async def test_large_chat_is_contained_not_deleted(self):
		client = self.telegram(total=8)
		await self.receive(client)
		self.assertFalse(client.seen(channels.DeleteChannelRequest))
		self.assertEqual(set(client.admins), {2})
		self.assertFalse(client.scheduled)
		self.assertFalse(client.seen(messages.EditChatDefaultBannedRightsRequest))
		# المالك السابق أول من يُنزَّل.
		self.assertEqual([call.user_id.user_id for call in client.seen(channels.EditAdminRequest)], [9, 5])
		notice_ = self.current()
		self.assertEqual(notice_.text, '\n\n'.join(['\u26a0\ufe0f تنبيه أمني', 'انتقلت لك ملكية «تجربة».',
			'عشان أحافظ على محتوى المحادثة وما أحذفها بالغلط، فعّلت الحماية الوقائية.',
			'الملكية للحين بحسابك، افتح المحادثة وتأكد من محتواها بأسرع وقت.',
			'بذكّرك كل 30 ثانية لين تأكد لي إنك تحققت.']))
		self.assertEqual(labels(notice_), ['فتح المحادثة مع المالك السابق', 'فتح القناة', '\u2705 تحققت'])
		self.assertEqual(links(notice_), ['https://t.me/former', 'https://t.me/c/90/1'])
		self.assertEqual([mark.url for mark in notice_.options['formatting_entities']], ['https://t.me/c/90/1'])
		self.assertFalse(notice_.options['silent'])
		await self.receive(client)
		self.assertEqual(len(client.seen(messages.GetBotCallbackAnswerRequest)), 1)

	async def test_group_locks_general_permissions_only(self):
		client = self.telegram(group=True)
		await self.receive(client)
		rights = client.chat.default_banned_rights
		self.assertTrue(all(getattr(rights, name) for name in transfer_contain.LOCKED))
		self.assertFalse(rights.view_messages)
		self.assertFalse(client.seen(channels.EditBannedRequest))
		self.assertIn('فتح المجموعة', labels(self.current()))
		self.assertNotIn('ما قدرت أكمّل', self.current().text)

	async def test_boost_exception_reported_as_incomplete(self):
		client = self.telegram(group=True)
		client.boosts = 1
		await self.receive(client)
		self.assertIn('فعّلت الحماية الوقائية', self.current().text)
		self.assertIn('انتبه، ما قدرت أكمّل كل إجراءات الحماية.', self.current().text)

	async def test_unmodified_lock_is_verified_not_assumed(self):
		client = self.telegram(group=True)
		client.chat.default_banned_rights = types.ChatBannedRights(None, send_messages=True, change_info=True, invite_users=True, pin_messages=True)
		client.fail[messages.EditChatDefaultBannedRightsRequest] = errors.ChatNotModifiedError(None)
		await self.receive(client)
		self.assertNotIn('ما قدرت أكمّل', self.current().text)
		client.chat.forum = True
		self.assertFalse(await transfer_contain.lock_members(client, client.chat, 2, 9, []))

	async def test_partial_failure_continues_other_steps(self):
		client = self.telegram(group=True)
		client.fail[channels.EditAdminRequest] = [errors.UserAdminInvalidError(None)]
		client.fail[messages.DeleteScheduledMessagesRequest] = TimeoutError()
		await self.receive(client)
		self.assertEqual(set(client.admins), {2, 9})
		self.assertTrue(client.chat.default_banned_rights.send_messages)
		self.assertEqual(len(client.seen(messages.DeleteScheduledMessagesRequest)), 1)
		self.assertFalse(client.seen(channels.DeleteChannelRequest))
		self.assertIn('ما قدرت أكمّل', self.current().text)

	async def test_nothing_done_never_claims_protection(self):
		client = self.telegram()
		client.fail[channels.EditAdminRequest] = TimeoutError()
		client.fail[messages.GetScheduledHistoryRequest] = errors.ChatAdminRequiredError(None)
		await self.receive(client)
		self.assertNotIn('فعّلت الحماية', self.current().text)
		self.assertIn('ما قدرت أكمّل', self.current().text)

	async def test_short_flood_wait_is_respected_and_long_one_is_not_retried(self):
		call = AsyncMock(side_effect=[errors.FloodWaitError(None, capture=3), 'ok'])
		with patch.object(transfer_contain.asyncio, 'sleep', AsyncMock()) as sleep:
			self.assertEqual(await transfer_contain.patient(call), 'ok')
			sleep.assert_awaited_once_with(4)
			call = AsyncMock(side_effect=errors.FloodWaitError(None, capture=900))
			with self.assertRaises(errors.FloodWaitError):
				await transfer_contain.patient(call)
		call.assert_awaited_once()

	# العدد

	async def test_count_sequences(self):
		lost = TimeoutError()
		for total, deleted, reads in (([5, 5], True, 2), ([5, lost, 6], True, 3), ([lost, 5, 6], True, 3), ([5, lost, lost], False, 3),
				([5, 7], False, 2), ([7], False, 1), ([lost, lost], False, 2), ([lost, 5, lost], False, 3)):
			with self.subTest(total=total):
				client = self.telegram(total=list(total))
				client.msg.id = 1000 + len(self.bot.log) + reads * 10 + len(total) * 100 + deleted
				with patch.object(transfer_delete, 'protect', AsyncMock()) as protect:
					await self.receive(client)
				self.assertEqual(len(client.seen(channels.DeleteChannelRequest)), int(deleted))
				self.assertEqual(protect.await_count, int(not deleted))
				self.assertEqual(client.counts, reads)
				await db.execute("UPDATE settings SET recent_transfers = '[]' WHERE user_id = 2")

	async def test_ownership_lost_before_containment_stops_everything(self):
		client = self.telegram()
		reads = 0
		async def role(request):
			nonlocal reads
			if isinstance(request, channels.GetParticipantRequest):
				reads += 1
				if reads == 2:
					client.owner = types.ChannelParticipant(2, client.msg.date)
			return await Telegram.__call__(client, request)
		with patch.object(block_transfer, 'send_notification', AsyncMock()) as notify:
			event = Record(client=role_client(client, role), message=client.msg, get_input_chat=AsyncMock())
			await block_transfer.check_block_transfer(event, 2)
		self.assertEqual(set(client.admins), {2, 5, 9})
		self.assertFalse(client.seen(channels.DeleteChannelRequest))
		self.assertFalse(ownership_store.users)
		notify.assert_awaited_once()

	async def test_contained_never_announced_as_rejected(self):
		client = self.telegram()
		with patch.object(block_transfer.previous_owner, 'notify', AsyncMock()) as announce:
			await self.receive(client)
		announce.assert_not_awaited()
		states = json.loads((await db.fetchone('SELECT recent_transfers FROM settings WHERE user_id=2'))[0])
		self.assertEqual([item['state'] for item in states.values()], [block_transfer.DONE])

	# التذكير

	async def test_repeat_replaces_previous_and_never_recontains(self):
		client = self.telegram()
		await self.receive(client)
		first = self.current().id
		client.calls.clear()
		client.chat.title = 'اسم جديد'
		client.chat.username = 'newname'
		self.assertTrue(await self.tick())
		self.assertNotEqual(self.current().id, first)
		self.assertIn('«اسم جديد»', self.current().text)
		self.assertIn('https://t.me/newname', links(self.current()))
		self.assertEqual([type(call) for call in client.calls], [channels.GetChannelsRequest, functions.users.GetUsersRequest])
		self.assertEqual(self.stored()['2']['notice'], self.current().id)

	async def test_failed_send_keeps_previous_notice(self):
		client = self.telegram()
		await self.receive(client)
		first = self.current().id
		self.bot.fail = [OSError()]
		await self.tick()
		self.assertEqual(self.current().id, first)

	async def test_offline_session_keeps_reminding_without_claiming_ownership(self):
		client = self.telegram()
		await self.receive(client)
		client.online = False
		await self.tick()
		self.assertNotIn('الملكية للحين بحسابك', self.current().text)
		self.assertIn('ما قدرت أتأكد من الملكية', self.current().text)
		# رابط الاسم العام يغيب، ويبقى زر المحادثة بلا معرّف في النص.
		self.assertIn('فتح المحادثة مع المالك السابق', labels(self.current()))
		self.assertNotIn('ID', self.current().text)
		self.assertEqual(links(self.current()), ['https://t.me/c/90/1'])

	async def test_flood_wait_pauses_checks_not_reminders(self):
		client = self.telegram()
		await self.receive(client)
		client.fail[channels.GetChannelsRequest] = errors.FloodWaitError(None, capture=500)
		await self.tick()
		client.calls.clear()
		await self.tick()
		self.assertFalse(client.calls)
		self.assertIn('ما قدرت أتأكد', self.current().text)

	async def test_lost_ownership_closes_only_that_incident(self):
		first = await self.incident(501)
		second = await self.incident(502)
		self.assertEqual(len(ownership.tasks), 1)
		session_manager.clients[2].others[501].creator = False
		await self.tick()
		self.assertEqual(list(self.stored()['2']['items']), [second])
		self.assertNotIn(first, str(self.stored()))
		self.assertIn('«chat 502»', self.current().text)
		self.assertNotIn('chat 501', self.current().text)
		session_manager.clients[2].others[502].creator = False
		self.assertFalse(await self.tick())
		self.assertFalse(self.bot.sent)
		self.assertEqual(self.stored(), {})

	async def test_inaccessible_chat_needs_two_explicit_refusals(self):
		await self.incident(501)
		client = session_manager.clients[2]
		client.others[501] = types.ChannelForbidden(501, 501, 'chat 501')
		client.fail[channels.GetParticipantRequest] = [TimeoutError(), errors.ChatAdminRequiredError(None)]
		for _ in range(2):
			self.assertTrue(await self.tick())
			self.assertIn('ما قدرت أتأكد', self.current().text)
		client.others.clear()
		self.assertTrue(await self.tick())
		client.others[501] = types.ChannelForbidden(501, 501, 'chat 501')
		client.fail[channels.GetParticipantRequest] = errors.ChannelPrivateError(None)
		self.assertFalse(await self.tick())
		self.assertFalse(self.bot.sent)

	async def test_one_refused_chat_does_not_hide_the_rest(self):
		await self.incident(501)
		await self.incident(502)
		client = session_manager.clients[2]
		plain = client.answer
		def answer(request):
			if isinstance(request, channels.GetChannelsRequest) and 501 in [item.channel_id for item in request.id]:
				raise errors.ChannelPrivateError(None)
			return plain(request)
		client.answer = answer
		client.fail[channels.GetParticipantRequest] = errors.UserNotParticipantError(None)
		self.assertTrue(await self.tick())
		self.assertIn('«chat 502»', self.current().text)
		client.answer = plain
		client.fail[channels.GetChannelsRequest] = errors.ChannelInvalidError(None)
		client.fail[functions.users.GetUsersRequest] = errors.UserIdInvalidError(None)
		self.assertTrue(await self.tick())
		self.assertIn('ما قدرت أتأكد', self.current().text)

	async def test_former_contact_refresh_failure_keeps_the_button(self):
		await self.incident(501, person_=person(9, username='former'))
		client = session_manager.clients[2]
		client.fail[functions.users.GetUsersRequest] = errors.UserIdInvalidError(None)
		await self.tick()
		self.assertIn('فتح المحادثة مع المالك السابق', labels(self.current()))
		self.assertNotIn('المالك السابق:', self.current().text)
		client.fail.clear()
		await self.tick()
		self.assertIn('https://t.me/former', links(self.current()))
		self.assertIsNone(ownership_check.contact_name(person(9, deleted=True)))

	async def test_refused_buttons_leave_the_name_without_identifiers(self):
		await self.incident(501)
		self.bot.fail = [errors.BadRequestError(None, 'BUTTON_USER_INVALID')]
		await self.tick()
		self.assertEqual(labels(self.current()), ['فتح القناة', '\u2705 تحققت'])
		self.bot.fail = [errors.BadRequestError(None, 'BUTTON_URL_INVALID')]
		await self.tick()
		self.assertEqual(labels(self.current()), ['\u2705 تحققت'])
		self.assertNotIn('501\n', self.current().text.replace('«chat 501»', ''))
		self.assertEqual(self.current().options, dict(parse_mode=None, link_preview=False, silent=False))
		await self.tick()
		self.assertEqual(labels(self.current()), ['فتح القناة', '\u2705 تحققت'])

	async def test_repeated_transfer_replaces_same_chat(self):
		old = await self.incident(501)
		new = await self.incident(501)
		self.assertEqual(list(self.stored()['2']['items']), [new])
		await self.press(old, self.current().id)
		self.assertEqual(list(self.stored()['2']['items']), [new])

	async def test_long_queue_shows_the_rest_after_acknowledging(self):
		tokens = [await self.incident(600 + number) for number in range(ownership_notice.SHOWN + 2)]
		self.assertIn('باقي 2 غيرها', self.current().text)
		self.assertLess(len(self.current().text), 4096)
		await self.press(tokens[0], self.current().id)
		self.assertIn('باقي 1 غيرها', self.current().text)
		self.assertIn('«chat 610»', self.current().text)

	# التأكيد

	async def test_acknowledge_one_of_many(self):
		first = await self.incident(501)
		second = await self.incident(502, group=True)
		self.assertIn('2 · \u2705 تحققت', labels(self.current()))
		session_manager.clients[2].calls.clear()
		await self.press(first, self.current().id)
		self.assertEqual(list(self.stored()['2']['items']), [second])
		# يعود النص الفردي تلقائيًا، وتبقى المهمة نفسها.
		self.assertIn('انتقلت لك ملكية «chat 502».', self.current().text)
		self.assertEqual(labels(self.current())[-2:], ['فتح المجموعة', '\u2705 تحققت'])
		self.assertEqual(len(ownership.tasks), 1)
		self.assertEqual(self.bot.log[-1].text, 'تمام، وقفت التذكير.')
		await self.press(second, self.current().id)
		self.assertFalse(self.bot.sent)
		self.assertFalse(ownership.tasks)
		self.assertEqual(self.stored(), {})
		# لا تراجع عن إجراءات الحماية.
		self.assertFalse(session_manager.clients[2].calls)

	async def test_acknowledge_is_bound_to_account_and_incident(self):
		token = await self.incident(501)
		shown = self.current().id
		await self.press(token, 999, uid=3)
		await self.press('0' * 16, shown)
		self.assertEqual(list(self.stored()['2']['items']), [token])
		self.assertEqual(self.current().id, shown)

	async def test_acknowledge_during_send_leaves_no_notice(self):
		token = await self.incident(501)
		release = asyncio.Event()
		plain = self.bot.send_message
		async def slow(*args, **kwargs):
			if kwargs.get('silent') is False:
				await release.wait()
			return await plain(*args, **kwargs)
		with patch.object(self.bot, 'send_message', slow):
			sending = asyncio.create_task(ownership_notice.deliver(2))
			await asyncio.sleep(0)
			pressing = asyncio.create_task(self.press(token, self.current().id))
			await asyncio.sleep(.01)
			release.set()
			await asyncio.gather(sending, pressing)
		self.assertFalse(self.bot.sent)
		self.assertFalse(ownership_store.users)

	async def test_acknowledge_survives_telegram_errors(self):
		token = await self.incident(501)
		event = Record(sender_id=2, message_id=self.current().id, data=f'transfer_ok_{token}'.encode(), answer=AsyncMock(side_effect=OSError))
		self.bot.fail = [OSError()]
		with patch.object(self.bot, 'delete_messages', AsyncMock(side_effect=OSError)), self.assertLogs(level='WARNING'):
			await ownership.acknowledge(event, self.bot)
			await asyncio.gather(*ownership.confirmations)
		self.assertEqual(self.stored(), {})

	# دورة الحياة

	async def test_restart_resumes_without_containment(self):
		client = self.telegram()
		await self.receive(client)
		old = self.current().id
		await ownership.halt(2)
		ownership_store.users.clear()
		ownership_store.loaded = None
		client.calls.clear()
		await session_manager.start_session(2)
		self.assertIn(2, ownership.tasks)
		await self.tick()
		self.assertNotEqual(self.current().id, old)
		self.assertFalse(client.seen(channels.EditAdminRequest))
		self.assertFalse(client.seen(messages.GetScheduledHistoryRequest))

	async def test_crash_during_containment_leaves_reminder_only(self):
		client = self.telegram()
		started = asyncio.Event()
		async def hang(*args):
			started.set()
			await asyncio.Event().wait()
		event = Record(client=client, message=client.msg, get_input_chat=AsyncMock(return_value=types.InputPeerSelf()))
		with patch.object(transfer_contain, 'contain', hang):
			task = asyncio.create_task(block_transfer.check_block_transfer(event, 2))
			await started.wait()
			item, = self.stored()['2']['items'].values()
			self.assertEqual((item['acted'], item['complete']), (False, False))
			# لا يُعرض وصف غير نهائي أثناء التنفيذ.
			self.assertIsNone(ownership_notice.render(2))
			task.cancel()
			await asyncio.gather(task, return_exceptions=True)
		await self.settle()
		self.assertIn('ما قدرت أكمّل', self.current().text)

	async def test_member_opt_out_keeps_existing_reminder(self):
		await self.incident(501)
		await models.update_settings(2, block_transfer=0)
		self.assertTrue(await self.tick())
		self.assertEqual(len(self.bot.sent), 1)

	async def test_session_pause_suspends_and_resumes(self):
		await self.incident(501)
		await models.update_settings(2, is_active=0)
		await session_manager.stop_session(2)
		self.assertFalse(ownership.tasks)
		self.assertFalse(await ownership.eligible(2))
		self.assertEqual(len(self.stored()['2']['items']), 1)
		await models.update_settings(2, is_active=1)
		await session_manager.start_session(2)
		self.assertIn(2, ownership.tasks)
		self.assertTrue(await ownership.eligible(2))
		self.assertFalse(next(iter(self.stored()['2']['items'].values()))['hold'])

	async def test_removal_requires_verified_ownership_before_resuming(self):
		await self.incident(501)
		client = session_manager.clients[2]
		await db.execute('UPDATE users SET is_approved=0 WHERE user_id=2')
		await session_manager.stop_session(2)
		self.assertTrue(next(iter(self.stored()['2']['items'].values()))['hold'])
		await models.add_user(2, 'member')
		await session_manager.start_session(2)
		count = len(self.bot.log)
		await self.tick()
		self.assertEqual(len(self.bot.log), count)
		session_manager.clients[2] = client
		client.disconnect = AsyncMock()
		await self.tick()
		self.assertEqual(len(self.bot.log), count + 1)
		self.assertIn('الملكية للحين بحسابك', self.current().text)

	async def test_logout_erases_state(self):
		await self.incident(501)
		with patch.object(session_link, 'make_client', return_value=AsyncMock(side_effect=errors.AuthKeyUnregisteredError(None))):
			self.assertTrue(await session_manager.logout_client(2))
		self.assertEqual(self.stored(), {})
		self.assertFalse(ownership.tasks)
		self.assertFalse(self.bot.sent)

	async def test_purge_waits_for_reminder_erasure(self):
		await self.incident(501)
		client = AsyncMock(side_effect=errors.AuthKeyUnregisteredError(None))
		with patch.object(session_link, 'make_client', return_value=client):
			with patch.object(ownership_store.snapshots, 'atomic', side_effect=OSError), self.assertLogs(level='ERROR'):
				self.assertFalse(await member_accounts.purge_member(2))
			self.assertTrue(await models.get_user(2))
			self.assertTrue(await member_accounts.purge_member(2))
		self.assertEqual(self.stored(), {})

	async def test_permission_denial_suspends_and_lifting_resumes(self):
		await self.incident(501)
		await permissions.set_member(2, 'transfer', True)
		await self.reach(lambda: not ownership.tasks)
		self.assertFalse(await ownership.eligible(2))
		self.assertEqual(len(self.stored()['2']['items']), 1)
		await permissions.set_member(2, 'transfer', False)
		self.assertIn(2, ownership.tasks)
		await permissions.toggle('transfer')
		await self.reach(lambda: not ownership.tasks)
		await permissions.toggle('transfer')
		self.assertIn(2, ownership.tasks)

	async def test_loop_repeats_until_account_is_ineligible(self):
		await self.incident(501)
		await ownership.halt(2)
		count = len(self.bot.log)
		with patch.object(ownership, 'PERIOD', .01):
			ownership.start(2)
			for _ in range(500):
				await asyncio.sleep(.005)
				if len(self.bot.log) >= count + 2:
					break
			self.assertGreaterEqual(len(self.bot.log), count + 2)
			with patch.object(ownership_check, 'inspect', AsyncMock(side_effect=ValueError)) as broken, self.assertLogs(level='WARNING'):
				while broken.await_count < 2:
					await asyncio.sleep(.005)
			await db.execute('DELETE FROM sessions WHERE user_id=2')
			await asyncio.wait_for(ownership.tasks[2], 3)
		self.assertFalse(ownership.tasks)
		self.assertEqual(len(self.stored()['2']['items']), 1)

	async def test_stop_is_not_lost_behind_a_storage_error(self):
		await self.incident(501)
		await ownership.halt(2)
		entered = asyncio.Event()
		async def broken(uid):
			entered.set()
			try:
				await asyncio.Event().wait()
			except asyncio.CancelledError:
				raise OSError from None
		with patch.multiple(ownership, PERIOD=.01, eligible=broken), self.assertLogs(level='WARNING'):
			ownership.start(2)
			await entered.wait()
			task = ownership.tasks[2]
			task.cancel()
			done, _ = await asyncio.wait([task], timeout=1)
			self.assertTrue(done)
			await asyncio.sleep(0)
		self.assertFalse(ownership.tasks)

	async def test_partial_channel_data_is_not_proof_of_loss(self):
		await self.incident(501)
		chat = session_manager.clients[2].others[501]
		chat.min, chat.creator = True, False
		self.assertTrue(await self.tick())
		self.assertIn('ما قدرت أتأكد', self.current().text)

	async def test_shutdown_tracks_accounts_without_worker(self):
		await self.incident(501)
		self.assertIn(2, session_manager.tracked_users())

	# الملف الدائم

	async def test_damaged_file_is_kept_aside(self):
		path = Path(config.TRANSFER_REMINDERS)
		for raw in ('{', '{"users":{"2":{"notice":null,"items":{"a":{"chat":"x"}}}}}'):
			path.write_text(raw)
			ownership_store.loaded = None
			with self.assertLogs(level='ERROR'):
				await ownership_store.ready()
			self.assertFalse(ownership_store.users)
			self.assertFalse(path.exists())
		self.assertEqual(len(list(self.root.glob('reminders.json.damaged-*'))), 2)

	async def test_unreadable_file_is_never_overwritten(self):
		with patch.object(ownership_store, 'read', side_effect=PermissionError), self.assertLogs(level='ERROR'):
			await ownership_store.ready()
		await self.incident(501)
		self.assertFalse(Path(config.TRANSFER_REMINDERS).exists())
		self.assertEqual(len(self.bot.sent), 1)
		self.assertFalse(await ownership.forget(2))

	async def test_membership_read_failure_holds_reminder(self):
		await self.incident(501)
		with patch.object(models, 'get_user', AsyncMock(side_effect=OSError)), self.assertLogs(level='WARNING'):
			await ownership.suspend(2)
		self.assertTrue(next(iter(self.stored()['2']['items'].values()))['hold'])

	async def test_store_stays_outside_archive(self):
		from database import archive
		await self.incident(501)
		self.assertNotIn('transfer_reminders', Path(archive.__file__).read_text(encoding='utf-8'))
		tables = [row[0] for row in await db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")]
		self.assertFalse([name for name in tables if 'remind' in name])

	async def test_english_texts(self):
		i18n.remember(2, 'en')
		self.addCleanup(i18n.remember, 2, 'ar')
		await self.incident(501)
		self.assertIn('Ownership of “chat 501” was transferred to you.', self.current().text)
		await self.incident(502)
		self.assertIn('Ownership of more than one chat', self.current().text)


def role_client(client, call):
	"""غلاف يغيّر الملكية بين فحصين دون تعديل العميل الوهمي نفسه."""
	class Wrapped:
		def __getattr__(self, name):
			return getattr(client, name)

		async def __call__(self, request):
			return await call(request)
	return Wrapped()


class Registration(Case):
	async def test_button_pattern(self):
		class Holder:
			def add_event_handler(self, handler, event):
				self.handler, self.event = handler, event
		holder = Holder()
		ownership.register(holder)
		self.assertTrue(holder.event.match(b'transfer_ok_' + b'a' * 16))
		self.assertFalse(holder.event.match(b'transfer_ok_' + b'a' * 15))
		self.assertFalse(process_manager.blocked)
		with patch.object(ownership, 'acknowledge', AsyncMock()) as press:
			await holder.handler('event')
		press.assert_awaited_once_with('event', holder)
