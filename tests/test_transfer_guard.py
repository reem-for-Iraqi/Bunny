"""Ownership transfer guard at its exact limits. A wrong answer here deletes a chat or loses evidence."""
import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, Mock, patch

from telethon import Button, errors, functions, types

import config
from database import db, models
from handlers.user import block_transfer, previous_owner, transfer_checks, transfer_delete
from managers import ownership, ownership_check, ownership_notice, ownership_store, session_manager
from tests.support import Case
from tests.test_events import notice
from tests.test_ownership import Bot, Telegram, person
from utils import localization as i18n

channels = functions.channels
START = datetime(2026, 1, 1, tzinfo=UTC)


class Now(datetime):
	@classmethod
	def now(cls, tz=None):
		return START


class Setup(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		await models.update_settings(2, block_transfer=1)
		self.enterContext(patch.object(transfer_delete, 'datetime', Now))
		self.pause = self.enterContext(patch.object(transfer_delete.asyncio, 'sleep', AsyncMock()))
		self.notice = self.enterContext(patch.object(block_transfer, 'send_notification', AsyncMock()))
		self.fault = self.enterContext(patch.object(block_transfer, 'critical', AsyncMock()))
		self.protect = self.enterContext(patch.object(transfer_delete, 'protect', AsyncMock()))
		self.make()

	def make(self, group=False, total=5, age=0):
		msg = notice('\u26a0\ufe0f تم نقل مجموعة: تجربة إليك.', 'رفض نقل المجموعة') if group else notice()
		msg.date = START - timedelta(seconds=age)
		self.client = Telegram(msg, group, total)
		self.match = transfer_checks.classify(msg)
		return self.client

	async def resolve(self, found=None):
		return await transfer_delete.resolve_transfer(self.client, 'peer', self.client.msg, 2, self.match, found)

	def deleted(self):
		return self.client.seen(channels.DeleteChannelRequest)


class Guard(Setup):
	async def test_delete_limit_needs_two_small_reads(self):
		for total, expected, reads in ((6, transfer_delete.DELETED, 2), ([1, 6], transfer_delete.DELETED, 2), (7, transfer_delete.CONTAINED, 1),
				([6, 7], transfer_delete.CONTAINED, 2), ([OSError(), 6, 6], transfer_delete.DELETED, 3), ([OSError(), OSError()], transfer_delete.CONTAINED, 2),
				([6, OSError(), 6], transfer_delete.DELETED, 3), ([6, OSError(), OSError()], transfer_delete.CONTAINED, 3), ([0, 6, 6], transfer_delete.DELETED, 3),
				([6, OSError(), 7], transfer_delete.CONTAINED, 3)):
			self.make(total=list(total) if isinstance(total, list) else total)
			self.protect.reset_mock()
			with self.subTest(total=total):
				self.assertEqual(await self.resolve(), expected)
				self.assertEqual(len(self.deleted()), int(expected == transfer_delete.DELETED))
				self.assertEqual(self.protect.await_count, int(expected == transfer_delete.CONTAINED))
				self.assertEqual(self.client.counts, reads)

	async def test_undeleted_chat_is_contained_only_when_still_owned(self):
		# البند 166: الرفض والمهلة لا يعيدان الحذف، وقراءة الملكية تحسم ما بعدهما.
		member = types.ChannelParticipant(2, START)
		for problem in (errors.ChatAdminRequiredError(None), errors.FloodWaitError(None, capture=90), TimeoutError(), ConnectionError()):
			for kept in (True, False):
				self.make()
				self.protect.reset_mock()
				self.client.fail[channels.DeleteChannelRequest] = problem
				if not kept:
					answer = self.client.answer

					def lost(request):
						return Record(participant=member) if self.deleted() else answer(request)
					self.client.answer = lost
				with self.subTest(problem=type(problem).__name__, kept=kept), self.assertLogs(level='WARNING'):
					self.assertEqual(await self.resolve(), transfer_delete.CONTAINED if kept else None)
					self.assertEqual((len(self.deleted()), self.protect.await_count), (1, int(kept)))

	async def test_ownership_read_after_a_failed_delete_is_retried_then_left_unknown(self):
		for failures, expected in ((2, transfer_delete.CONTAINED), (3, None)):
			self.make()
			self.protect.reset_mock()
			self.client.fail[channels.DeleteChannelRequest] = TimeoutError()
			self.client.fail[channels.GetParticipantRequest] = [None] + [ConnectionError()] * failures
			with patch.object(block_transfer, 'original', return_value=True), self.assertLogs(level='WARNING'):
				self.assertEqual(await block_transfer.verify(self.client, 'p', self.client.msg, 2, self.match), expected)
			self.assertEqual((len(self.deleted()), self.protect.await_count), (1, int(expected is not None)))

	async def test_silent_delete_request_does_not_block_protection(self):
		class Silent(Telegram):
			async def __call__(self, request):
				if isinstance(request, channels.DeleteChannelRequest):
					self.calls.append(request)
					await asyncio.Event().wait()
				return await super().__call__(request)
		self.client = Silent(self.client.msg, total=5)
		with patch.object(transfer_delete, 'REQUEST_TIMEOUT', .01), self.assertLogs(level='WARNING'):
			self.assertEqual(await self.resolve(), transfer_delete.CONTAINED)
		self.assertEqual(len(self.deleted()), 1)

	async def test_age_limit(self):
		for age, expected in ((180, transfer_delete.DELETED), (181, None), (-1, None)):
			self.make(age=age)
			self.assertEqual(await self.resolve(), expected, age)
			self.assertEqual(await transfer_delete.search(self.client, self.client.msg, 2, self.match) is None, expected is None)

	async def test_account_state_stops_every_action(self):
		for table, change in (('settings', 'is_active=0'), ('settings', 'block_transfer=0'), ('users', 'is_approved=0'), ('users', 'is_paused=1')):
			self.make()
			await db.execute(f'UPDATE {table} SET {change} WHERE user_id=2')
			self.assertIsNone(await self.resolve(), change)
			self.assertFalse(self.client.calls)
			name, value = change.split('=')
			await db.execute(f'UPDATE {table} SET {name}={1 - int(value)} WHERE user_id=2')
		self.assertEqual(await self.resolve(), transfer_delete.DELETED)

	async def test_only_the_exact_named_chat_is_chosen(self):
		async def chosen(kind='channel', name='تجربة'):
			found = await transfer_delete.locate(self.client, self.client.msg, 2, kind, name)
			return found and found[0]
		chat = self.client.chat
		self.assertIs(await chosen(), chat)
		for field, value in (('title', 'تجربة ثانية'), ('min', True), ('left', True), ('creator', False)):
			old = getattr(chat, field)
			setattr(chat, field, value)
			self.assertIsNone(await chosen(), field)
			setattr(chat, field, old)
		self.assertIsNone(await chosen('group'))
		self.assertIsNone(await chosen(name='تـجربة'))
		self.client.chats = [types.Channel(4, 'other', types.ChatPhotoEmpty(), None), person(3), chat]
		self.assertIs(await chosen(), chat)
		self.client.chats = [chat, chat]
		self.assertIsNone(await chosen())
		self.client.chats = []
		self.assertIsNone(await chosen())

	async def test_same_name_is_settled_by_ownership_and_proof(self):
		# البند 194: محادثة بالاسم نفسه لا توقف الحماية إلا إذا ثبت النقل لأكثر من واحدة.
		self.make(group=True)
		same = types.Chat(4, 'تجربة', types.ChatPhotoEmpty(), 3, START, 1)
		chat = self.client.chat

		def channel(uid, **values):
			return types.Channel(uid, 'تجربة', types.ChatPhotoEmpty(), START, megagroup=True, **{'creator': True, **values})
		read = self.client.iter_admin_log
		proven = {chat.id}

		async def log(target, **options):
			if target.id == 13:
				raise errors.ChatAdminRequiredError(None)
			if target.id in proven:
				async for entry in read(target, **options):
					yield entry
		self.client.iter_admin_log = log
		for others, expected in (([], chat), ([same], chat), ([channel(11, creator=False)], chat), ([channel(12)], chat), ([channel(13)], None)):
			for chats in ([chat, *others], [*others, chat]):
				self.client.chats = chats
				found = await transfer_delete.locate(self.client, self.client.msg, 2, 'group', 'تجربة')
				self.assertIs(found and found[0], expected, others)
		self.client.chats = [same]
		self.assertIsNone(await transfer_delete.locate(self.client, self.client.msg, 2, 'group', 'تجربة'))
		self.client.chats = [chat, channel(12)]
		proven.add(12)
		self.assertIsNone(await transfer_delete.locate(self.client, self.client.msg, 2, 'group', 'تجربة'))
		self.client.chats = [channel(13)]
		with self.assertRaises(errors.ChatAdminRequiredError):
			await transfer_delete.locate(self.client, self.client.msg, 2, 'group', 'تجربة')

	async def test_mention_selects_the_chat_directly(self):
		msg = self.client.msg

		def mention(*names):
			return patch.object(msg, 'get_entities_text', lambda: [(types.MessageEntityMention(0, 1), name) for name in names])
		chat = self.client.chat
		with patch.object(self.client, 'iter_dialogs') as dialogs, patch.object(self.client, 'get_entity', AsyncMock(return_value=chat)) as get:
			with mention('@Name'):
				self.assertEqual(await transfer_delete.candidates(self.client, msg, 'channel', 'تجربة'), [])
				chat.username = 'NAME'
				self.assertEqual(await transfer_delete.candidates(self.client, msg, 'channel', 'تجربة'), [chat])
				get.assert_awaited_with('@name')
			with mention('@a', '@b'):
				self.assertEqual(await transfer_delete.candidates(self.client, msg, 'channel', 'تجربة'), [])
			self.assertEqual(get.await_count, 2)
			dialogs.assert_not_called()

	def entry(self, before, after, actor=9, shift=0):
		action = types.ChannelAdminLogEventActionParticipantToggleAdmin(before, after)
		return Record(original=Record(date=START + timedelta(seconds=shift), user_id=actor, action=action), entities={9: 'former', 8: 'other'})

	async def test_log_evidence(self):
		rights = types.ChatAdminRights()

		def creator(uid):
			return types.ChannelParticipantCreator(uid, rights)

		def admin(uid):
			return types.ChannelParticipantAdmin(uid, 9, START, rights)

		def member(uid):
			return types.ChannelParticipant(uid, START)
		gain, loss = self.entry(member(2), creator(2)), self.entry(creator(9), admin(9))
		unrelated = Record(original=Record(date=START, user_id=9, action=types.ChannelAdminLogEventActionChangeTitle('a', 'b')))

		async def identify(*entries):
			async def log(chat, **options):
				self.assertEqual(options, dict(limit=50, promote=True, demote=True))
				for item in entries:
					yield item
			return await transfer_delete.identify(Record(iter_admin_log=log), 'chat', 2, START)
		for entries, expected in (((gain, loss), (9, 'former')), ((unrelated, gain, loss), (9, 'former')), ((gain,), None), ((loss,), None),
				((gain, loss, self.entry(creator(8), admin(8), 8)), None),
				((gain, loss, self.entry(member(2), creator(2), 8)), None),
				((self.entry(member(2), creator(2), shift=2), self.entry(creator(9), admin(9), shift=2)), (9, 'former')),
				((self.entry(member(2), creator(2), shift=-2), self.entry(creator(9), admin(9), shift=-2)), (9, 'former')),
				((self.entry(member(2), creator(2), shift=-3), self.entry(creator(9), admin(9), shift=-3)), None),
				((self.entry(member(2), creator(2), shift=-3), gain, loss), None),
				((self.entry(member(5), admin(5), 2, 3), gain, loss), (9, 'former')),
				((self.entry(member(5), creator(5), 2, 3), gain, loss), None),
				((self.entry(creator(2), admin(2), 2, 3), gain, loss), None),
				((self.entry(creator(2), creator(2)), loss), None),
				((self.entry(member(3), creator(2)), loss), None),
				((gain, self.entry(creator(9), member(9))), None),
				((gain, self.entry(admin(9), admin(9))), None),
				((gain, self.entry(creator(9), admin(9), 7)), None),
				((gain, self.entry(creator(9), admin(9), shift=1)), None)):
			self.assertEqual(await identify(*entries), expected)

	async def test_ownership_belongs_to_this_account(self):
		self.assertTrue(await transfer_delete.owns(self.client, 'c', 2))
		self.client.owner = types.ChannelParticipantCreator(3, types.ChatAdminRights())
		self.assertFalse(await transfer_delete.owns(self.client, 'c', 2))
		self.client.owner = types.ChannelParticipant(2, START)
		self.assertFalse(await transfer_delete.owns(self.client, 'c', 2))
		self.assertIsNone(await self.resolve())
		self.assertFalse(self.deleted())

	async def test_member_count_budget(self):
		for reads, attempts, expected, waits in (([4], 3, (4, 1), []), ([OSError(), 4], 3, (4, 2), [1]), ([OSError()] * 3, 3, (None, 3), [1, 2]), ([OSError()], 1, (None, 1), [])):
			self.make(total=list(reads))
			self.pause.reset_mock()
			self.assertEqual(await transfer_delete.verified_count(self.client, 'c', attempts), expected)
			self.assertEqual([call.args[0] for call in self.pause.await_args_list], waits)
		for people in (Record(total=True), Record(total=0), Record(total=None), Record()):
			client = Record(get_participants=AsyncMock(return_value=people))
			self.assertIsNone(await transfer_delete.member_count(client, 'c'))
			client.get_participants.assert_awaited_once_with('c', limit=0)

	async def test_changed_notice_before_the_last_step(self):
		msg = self.client.msg
		same = {name: getattr(msg, name) for name in ('id', 'chat_id', 'sender_id', 'out', 'fwd_from', 'date')}

		async def confirm(**change):
			seen = Record(**(same | change))
			with patch.object(self.client, 'get_messages', AsyncMock(return_value=seen)), patch.object(transfer_delete, 'reading', return_value=self.match), \
					patch.object(transfer_delete, 'verified_count', AsyncMock(return_value=(3, 1))):
				return await transfer_delete.confirm_transfer(self.client, 'p', msg, 2, self.match, self.client.chat, 'c', 3, 1, None)
		for change in (dict(id=0), dict(chat_id=1), dict(sender_id=1), dict(out=True), dict(fwd_from=object()), dict(date=START - timedelta(seconds=1))):
			self.assertIsNone(await confirm(**change), change)
		self.assertFalse(self.deleted())
		self.assertEqual(await confirm(), transfer_delete.DELETED)
		self.client.get_messages = AsyncMock(return_value=None)
		self.assertIsNone(await transfer_delete.confirm_transfer(self.client, 'p', msg, 2, self.match, self.client.chat, 'c', 3, 1, None))
		with patch.object(transfer_delete, 'reading', return_value=None):
			self.client.get_messages.return_value = msg
			self.assertIsNone(await transfer_delete.confirm_transfer(self.client, 'p', msg, 2, self.match, self.client.chat, 'c', 3, 1, None))
		self.assertEqual(len(self.deleted()), 1)

	# البلاغ الرسمي وتسجيل المحاولات

	async def receive(self, **options):
		event = Record(client=self.client, message=self.client.msg, get_input_chat=AsyncMock(return_value='peer', **options))
		return await block_transfer.check_block_transfer(event, 2)

	async def recorded(self):
		return json.loads((await models.get_settings(2))['recent_transfers'] or '{}')

	async def test_forged_notices_are_ignored(self):
		msg = self.client.msg
		self.assertTrue(block_transfer.original(msg))
		for change in (dict(chat_id=5), dict(sender_id=5), dict(out=True), dict(fwd_from=object())):
			values = dict(chat_id=msg.chat_id, sender_id=msg.sender_id, out=False, fwd_from=None) | change
			self.assertFalse(block_transfer.original(Record(**values)), change)
		self.client.msg = Record(chat_id=5, sender_id=777000, out=False, fwd_from=None)
		self.assertIs(await self.receive(), False)
		self.assertFalse(self.client.calls)

	async def test_switched_off_protection_never_presses_the_button(self):
		for table, change, restore in (('settings', 'block_transfer=0', 'block_transfer=1'), ('settings', 'is_active=0', 'is_active=1'),
				('users', 'is_approved=0', 'is_approved=1'), ('users', 'is_paused=1', 'is_paused=0')):
			await db.execute(f'UPDATE {table} SET {change} WHERE user_id=2')
			with patch.object(previous_owner, 'lookup', AsyncMock()) as lookup:
				self.assertIs(await self.receive(), True)
				lookup.assert_not_awaited()
			self.assertFalse(self.client.calls, change)
			self.assertFalse(await self.recorded(), change)
			await db.execute(f'UPDATE {table} SET {restore} WHERE user_id=2')
		with patch.object(previous_owner, 'lookup', AsyncMock(return_value=None)), patch.object(block_transfer, 'reject', AsyncMock(return_value=None)) as reject:
			await self.receive()
			reject.assert_awaited_once()

	async def test_reservation_state_reading(self):
		def state(name, at=None):
			return dict(state=name, at=at)
		for raw, expected in ((None, {}), ('{', {}), ('5', {}), ('[1, 2]', {'1': state('done'), '2': state('done')}), ('{"1": "running", "2": "bad"}', {'1': state('running')}),
				('{"1": {"state": "reserved", "at": 5}, "2": {"state": "x"}, "3": 7}', {'1': state('reserved', 5)}), ('{"1": {"state": "done", "at": "x"}}', {'1': state('done')})):
			self.assertEqual(block_transfer.load_states(raw), expected, raw)
		for current, allowed in ((state('running', 0), False), (state('done', 0), False), (state('reserved', 1000 - 299), False), (state('reserved', 1000 - 300), True),
				(state('reserved'), True), (None, True)):
			states = {'7': current} if current else {}
			self.assertIs(block_transfer.take_reservation(states, 7, 1000), allowed, current)
			self.assertEqual(states.get('7'), state('reserved', 1000) if allowed else current)

	async def test_only_the_newest_attempts_are_kept(self):
		states = {str(mid): dict(state='done', at=None) for mid in range(1, 131)} | {'x': dict(state='done', at=None)}
		await db.run(lambda conn: block_transfer.save_states(conn, 2, states))
		self.assertEqual(list(await self.recorded()), [str(mid) for mid in range(3, 131)])

	async def test_unreachable_chat_releases_its_reservation(self):
		await self.receive(side_effect=OSError)
		self.assertEqual(await self.recorded(), {})
		self.assertFalse(self.client.calls)
		self.notice.assert_awaited_once_with(2, i18n.text(2, 'block_transfer.inspect'), urgent=True)
		self.fault.assert_awaited_once_with('owner.transfer_fault', 2)
		running = {str(self.client.msg.id): dict(state='running', at=1)}
		await db.run(lambda conn: block_transfer.save_states(conn, 2, running))
		await block_transfer.unreachable(2, self.client.msg)
		self.assertEqual(await self.recorded(), running)

	async def test_final_state_and_messages_follow_the_result(self):
		key = str(self.client.msg.id)
		for settled, state, told in ((transfer_delete.REJECTED, 'done', 1), (transfer_delete.CONTAINED, 'done', 0), (transfer_delete.DELETED, 'done', 1), (None, 'done', 0)):
			await db.execute("UPDATE settings SET recent_transfers=NULL WHERE user_id=2")
			with patch.object(block_transfer, 'reject', AsyncMock(return_value=settled)), patch.object(previous_owner, 'lookup', AsyncMock(return_value=('chat', 'proof'))), \
					patch.object(previous_owner, 'notify', AsyncMock()) as notify, patch.object(session_manager, 'bot_client', 'bot'):
				self.assertIs(await self.receive(), True)
			self.assertEqual((await self.recorded())[key]['state'], state)
			self.assertEqual(notify.await_count, told, settled)
			if told:
				notify.assert_awaited_once_with('bot', self.client, 2, self.match, ('chat', 'proof'), settled == transfer_delete.DELETED)

	async def cut(self, **patches):
		"""The session stops while the patched step is waiting."""
		reached = asyncio.Event()

		async def wait(*args, **kwargs):
			reached.set()
			await asyncio.Event().wait()
		(module, name), = patches.items()
		with patch.object(dict(owner=previous_owner, guard=block_transfer, client=self.client)[module], name, wait):
			work = asyncio.create_task(self.receive())
			await reached.wait()
			work.cancel()
			await asyncio.gather(work, return_exceptions=True)
			self.assertTrue(work.cancelled())
		self.assertFalse(block_transfer.live)

	async def test_interrupted_before_pressing_is_open_again(self):
		await self.cut(owner='lookup')
		self.assertEqual(await self.recorded(), {})
		self.assertIs(await block_transfer.interrupted(2, self.client.msg.id), False)

	async def test_interrupted_after_pressing_is_remembered_only_then(self):
		key = self.client.msg.id
		await self.cut(guard='verify')
		self.assertEqual((await self.recorded())[str(key)]['state'], 'running')
		self.assertIs(await block_transfer.interrupted(2, key), True)
		self.notice.assert_not_awaited()
		with patch.object(block_transfer, 'live', {(2, key)}):
			self.assertIs(await block_transfer.interrupted(2, key), False)

	async def test_unverifiable_result_is_never_success(self):
		msg = self.client.msg
		for seen in (OSError(), Record(chat_id=5), None):
			with patch.object(self.client, 'get_messages', AsyncMock(side_effect=[seen])), patch.object(block_transfer, 'original', lambda item: item is msg):
				self.assertIsNone(await block_transfer.reject(self.client, 'p', msg, 2, self.match))
			self.notice.assert_awaited_with(2, i18n.text(2, 'block_transfer.unknown'), urgent=True)
			self.fault.assert_awaited_with('owner.transfer_fault', 2)
		self.assertEqual(self.notice.await_count, 3)
		with patch.object(block_transfer, 'resolve_transfer', AsyncMock(side_effect=OSError)):
			self.assertIsNone(await block_transfer.verify(self.client, 'p', msg, 2, self.match))
		with patch.object(block_transfer, 'reading', return_value=None):
			self.assertIsNone(await block_transfer.verify(self.client, 'p', msg, 2, self.match))
		with patch.object(block_transfer, 'reading', return_value=(self.match[0], self.match[1], None)):
			self.assertEqual(await block_transfer.verify(self.client, 'p', msg, 2, self.match), transfer_delete.REJECTED)
		self.assertFalse(self.deleted())

	# البند 186: لغة غير محفوظة

	def foreign(self, title='\u26a0\ufe0f Вам передан канал: تجربة', rows=1, size=46):
		msg = notice(title, 'Отклонить', size)
		msg.date = START
		if not rows:
			msg.reply_markup = None
		self.client.msg = msg
		return msg

	async def test_unknown_language_is_pressed_only_after_proof(self):
		self.foreign()
		self.enterContext(patch.object(block_transfer, 'warn', Mock()))
		pressed = functions.messages.GetBotCallbackAnswerRequest
		answer = self.client.answer

		def reject(request):
			if isinstance(request, pressed):
				self.foreign(rows=0)
				self.client.owner = types.ChannelParticipant(2, START)
			return answer(request)
		self.client.answer = reject
		with patch.object(session_manager, 'bot_client', 'bot'), patch.object(previous_owner, 'notify', AsyncMock()) as notify:
			self.assertIs(await self.receive(), True)
		self.assertEqual([call.data for call in self.client.seen(pressed)], [b'x' * 46])
		self.assertEqual(next(iter((await self.recorded()).values()))['state'], 'done')
		self.assertEqual(notify.await_args.args[3][:2], ('channel', 'تجربة'))
		self.assertFalse(self.deleted())
		block_transfer.warn.assert_not_called()
		self.notice.assert_not_awaited()

	async def test_unknown_language_without_every_condition_is_not_pressed(self):
		pressed = functions.messages.GetBotCallbackAnswerRequest
		warned = self.enterContext(patch.object(block_transfer, 'warn', Mock()))

		async def outcome():
			warned.reset_mock()
			await db.execute("UPDATE settings SET recent_transfers=NULL WHERE user_id=2")
			self.assertIs(await self.receive(), True)
			self.assertFalse(self.client.seen(pressed))
			return warned.call_count, len(await self.recorded())
		for shape in (dict(title='Вам передан канал: تجربة'), dict(size=45), dict(rows=0), dict(title='\u26a0 Channel Transferred to You: تجربة', size=45)):
			self.foreign(**shape)
			self.assertEqual(await outcome(), (0, 0), shape)
		msg = self.foreign()
		with patch.object(msg, 'get_entities_text', lambda: []):
			self.assertEqual(await outcome(), (0, 0))
		self.foreign(title='\u26a0\ufe0f Вам передан канал: другой')
		self.assertEqual(await outcome(), (1, 1))
		self.assertEqual(next(iter((await self.recorded()).values()))['state'], 'done')
		self.foreign()
		for field, value in (('log', None), ('former', None), ('chats', [])):
			with patch.object(self.client, field, value):
				self.assertEqual(await outcome(), (1, 1), field)
		self.foreign().date = START - timedelta(seconds=181)
		self.assertEqual(await outcome(), (1, 1))
		self.foreign()
		with patch.object(block_transfer, 'discover', AsyncMock(side_effect=OSError)), self.assertLogs(level='WARNING'):
			self.assertEqual(await outcome(), (1, 1))
		await models.update_settings(2, block_transfer=0)
		self.assertEqual(await outcome(), (0, 0))

	async def test_unknown_language_uses_the_same_fallback(self):
		for group, kind in ((False, 'channel'), (True, 'group')):
			for total, expected in ((6, transfer_delete.DELETED), (7, transfer_delete.CONTAINED)):
				self.make(group, total)
				msg = self.foreign()
				match, found = await block_transfer.translate(self.client, msg, 2, b'x' * 46)
				self.assertEqual(tuple(match), (kind, 'تجربة', b'x' * 46))
				self.assertEqual(await block_transfer.verify(self.client, 'p', msg, 2, match, found), expected)

	async def test_missing_button_is_not_proof_in_an_unknown_language(self):
		match, found = await block_transfer.translate(self.client, self.foreign(), 2, b'x' * 46)
		msg = self.foreign(rows=0)
		self.assertIsNone(await block_transfer.verify(self.client, 'p', msg, 2, match, found))
		for owner, expected in ((types.ChannelParticipant(2, START), transfer_delete.REJECTED), (errors.ChannelPrivateError(None), transfer_delete.REJECTED), (errors.UserNotParticipantError(None), transfer_delete.REJECTED)):
			self.client.owner = owner
			if isinstance(owner, Exception):
				self.client.fail[channels.GetParticipantRequest] = owner
			self.assertEqual(await block_transfer.verify(self.client, 'p', msg, 2, match, found), expected)
		self.client.fail[channels.GetParticipantRequest] = OSError()
		with self.assertLogs(level='WARNING'):
			self.assertIsNone(await block_transfer.verify(self.client, 'p', msg, 2, match, found))
		changed = notice('\u26a0\ufe0f Вам передан канал: تجربة', 'Отклонить')
		changed.reply_markup.rows[0].buttons[0].type.data = b'y' * 46
		self.assertIsNone(transfer_checks.reading(changed, match))

	# هوية المالك السابق

	async def test_previous_owner_contact(self):
		label = i18n.text(2, 'block_transfer.contact')
		client = AsyncMock()
		for user, url, shown in ((person(9, username='name'), 'https://t.me/name', 'user 9'), (person(9, deleted=True), None, ''), (person(9, bot=True), None, '')):
			text, button = await previous_owner.contact(client, 9, user, owner=2)
			self.assertEqual(text, shown)
			self.assertEqual(getattr(getattr(button, 'type', None), 'url', None), url)
		client.get_entity.side_effect = OSError
		for user in (None, person(8, username='wrong')):
			text, button = await previous_owner.contact(client, 9, user, owner=2)
			self.assertEqual(text, '')
			self.assertEqual((button.type.user_id.user_id, button.type.user_id.access_hash), (9, 0))
			self.assertEqual(button.text, label)

	async def test_previous_owner_notice_falls_back_without_the_button(self):
		bot = AsyncMock()
		button = Button.url('x', 'https://t.me/x')
		with patch.object(previous_owner, 'contact', AsyncMock(return_value=('info', button))) as contact:
			match, found = ('channel', 'name', b''), (None, (9, None))
			for nobody in (None, (None, None)):
				await previous_owner.notify(bot, 'client', 2, match, nobody)
				self.assertEqual(len(bot.send_message.await_args.kwargs['buttons']), 1)
			contact.assert_not_awaited()
			bot.send_message.reset_mock()
			bot.send_message.side_effect = [errors.BadRequestError(None, 'x'), None]
			await previous_owner.notify(bot, 'client', 2, match, found)
			first, second = bot.send_message.await_args_list
			text = 'تم رفض ملكية القناة «name».'
			self.assertEqual((first.args, len(first.kwargs['buttons'])), ((2, text), 2))
			self.assertEqual((second.args, len(second.kwargs['buttons'])), ((2, text + '\nالمالك السابق: info'), 1))
			for call in (first, second):
				self.assertEqual((call.kwargs['parse_mode'], call.kwargs['silent'], call.kwargs['buttons'][-1][0].type.data), (None, True, b'close_notif'))
			await models.update_settings(2, block_transfer=0)
			await previous_owner.notify(bot, 'client', 2, match, found)
			self.assertEqual(bot.send_message.await_count, 2)
			contact.side_effect = OSError
			with self.assertLogs(level='WARNING'):
				await previous_owner.notify(bot, 'client', 2, match, found)

	async def test_unknown_official_text_warns_the_owner_only(self):
		msg = Record(id=5)
		with patch.object(transfer_checks, 'unclassified', 0), patch.object(transfer_checks, 'send_notification', AsyncMock()) as notice_:
			with patch.object(config, 'OWNER_ID', 0):
				self.assertIsNone(transfer_checks.warn(msg))
			self.assertIsNone(transfer_checks.warn(msg))
			await asyncio.gather(*asyncio.all_tasks() - {asyncio.current_task()})
			notice_.assert_awaited_once_with(1, i18n.text(1, 'block_transfer.unclassified', count=2, id=5), urgent=True)

	def test_rejection_button_must_be_plain(self):
		def markup(*buttons, rows=1):
			return Record(reply_markup=types.ReplyInlineMarkup([types.KeyboardButtonRow(list(buttons))] * rows))
		good = self.client.msg.reply_markup.rows[0].buttons[0]
		self.assertEqual(transfer_checks.callback(self.client.msg)[1], self.match[2])
		self.assertEqual(len(self.match[2]), 46)
		for item in (Record(reply_markup=None), markup(good, good), markup(good, rows=2), markup(Button.url('x', 'https://t.me/x')),
				markup(Button.inline('x', b'1' * 45)), markup(Button.inline('x', b'1' * 47))):
			self.assertIsNone(transfer_checks.callback(item))
		self.assertEqual(transfer_checks.callback(markup(Button.inline(' A\u200fb ', b'1' * 46))), ('ab', b'1' * 46))
		locked = Button.inline('x', b'1' * 46)
		target = getattr(locked, 'type', locked)
		with patch.object(target, 'requires_password', True, create=True):
			self.assertIsNone(transfer_checks.callback(markup(locked)))

	def test_tips_link_is_exact(self):
		def shown(entity, text):
			return transfer_checks.tips(Record(get_entities_text=lambda: [(entity, text)]))
		plain = types.MessageEntityUrl(0, 1)
		for text, expected in (('https://t.me/TelegramTips', True), ('t.me/telegramtipsar/12', True), ('https://t.me/telegramtips/?x', True), ('http://t.me/telegramtips', False),
				('https://t.me/telegramtipsx', False), ('https://evil.com/t.me/telegramtips', False)):
			self.assertIs(shown(plain, text), expected, text)
		self.assertIs(shown(types.MessageEntityTextUrl(0, 1, 'https://t.me/telegramtips'), 'x'), True)
		self.assertIs(shown(types.MessageEntityTextUrl(0, 1, 'https://evil.com'), 't.me/telegramtips'), False)
		self.assertIs(shown(types.MessageEntityBold(0, 1), 't.me/telegramtips'), False)


class Reminders(Case):
	"""Reminder delivery edges, without background tasks."""
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.bot = Bot()
		self.enterContext(patch.multiple(ownership_store, users={}, views={}, loaded=None))
		self.enterContext(patch.multiple(ownership, tasks={}, wakes={}))
		self.enterContext(patch.multiple(ownership_check, quiet={}))
		self.enterContext(patch.multiple(ownership_notice, no_profile=set(), working=set()))
		self.enterContext(patch.object(session_manager, 'bot_client', self.bot))

	async def item(self, number, **values):
		chat = types.Channel(number, f'chat {number}', types.ChatPhotoEmpty(), None, creator=True, access_hash=number, broadcast=True)
		token = await ownership.add(2, chat, 9, None, START)
		ownership_notice.working.discard(token)
		ownership_store.users[2]['items'][token].update(values)
		return token

	async def test_store_is_loaded_once_by_parallel_callers(self):
		with patch.object(ownership_store, 'read', return_value={}) as read:
			await asyncio.gather(*(ownership_store.ready() for _ in range(5)))
		read.assert_called_once()

	async def test_result_of_an_erased_account_is_ignored(self):
		with patch.object(ownership, 'start') as start:
			await ownership.settle(2, 'gone', True, True)
		start.assert_not_called()
		self.assertFalse(ownership_store.users)

	async def test_each_chat_states_its_own_protection(self):
		tokens = [await self.item(501, acted=True, complete=True), await self.item(502, acted=False, complete=False)]
		ownership_store.views[2].pop(tokens[1])
		text, _ = ownership_notice.render(2)

		def say(key):
			return i18n.text(2, 'block_transfer.' + key)
		first, second = [block for block in text.split('\n\n') if block[:2] in ('1.', '2.')]
		self.assertTrue(say('protected_one') in first and say('yours_one') in first and say('incomplete') not in first)
		self.assertTrue(say('protected_one') not in second and say('unverified_one') in second and say('incomplete') in second)

	async def test_delivery_failures_keep_the_previous_reminder(self):
		await self.item(501, acted=True, complete=True)
		self.assertIs(await ownership_notice.deliver(2), True)
		notice_ = ownership_store.users[2]['notice']
		method = AsyncMock(side_effect=errors.MessageNotModifiedError(None))
		self.assertIsNone(await ownership_notice.post(2, method))
		method.assert_awaited_once()
		self.bot.fail = [errors.BadRequestError(None, 'x')] * 3
		with self.assertLogs(level='WARNING') as log:
			self.assertIs(await ownership_notice.deliver(2), True)
		self.assertEqual(len([line for line in log.output if 'refused' in line]), 3)
		self.assertEqual((ownership_store.users[2]['notice'], list(self.bot.sent)), (notice_, [notice_]))
		self.assertIn(2, ownership_notice.no_profile)

	async def test_cleanup_failure_and_empty_account(self):
		await self.item(501)
		await ownership_notice.deliver(2)
		old = ownership_store.users[2]['notice']
		with patch.object(self.bot, 'delete_messages', AsyncMock(side_effect=OSError)) as delete, self.assertLogs(level='WARNING'):
			await ownership_notice.deliver(2)
			delete.assert_awaited_once_with(2, old)
			await ownership_notice.erase(2, None)
			delete.assert_awaited_once()
		self.assertNotEqual(ownership_store.users[2]['notice'], old)
		ownership_store.users[2]['items'].clear()
		self.assertIs(await ownership_notice.deliver(2), False)
		self.assertNotIn(2, ownership_store.users)
		self.assertIs(await ownership_notice.deliver(2), False)
		with patch.object(session_manager, 'bot_client', None):
			await self.item(501)
			self.assertIs(await ownership_notice.deliver(2), True)
			self.assertIsNone(ownership_store.users[2]['notice'])
