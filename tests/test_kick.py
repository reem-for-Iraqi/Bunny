"""البنود 181–183 و195: الطرد بعميل وهمي يطبّق الطلبات فعلًا، دون شبكة."""
import asyncio
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, Mock, patch

from telethon import TelegramClient, errors, functions, types
from telethon.sessions import StringSession

from handlers.user import confirmation, kick_all, kick_sweep, redo
from managers import limits, session_manager
from managers import process_manager as jobs
from tests.support import Case
from utils import localization as i18n

ME, CHAT = 2, -1000000000005
channels = functions.channels


def person(uid, role=None, bot=False, can_edit=False):
	user = types.User(uid, access_hash=uid, first_name=f'user {uid}', bot=bot)
	rights = types.ChatAdminRights()
	user.participant = {
		None: lambda: types.ChannelParticipant(uid, None),
		'admin': lambda: types.ChannelParticipantAdmin(uid, 1, None, rights, can_edit=can_edit),
		'owner': lambda: types.ChannelParticipantCreator(uid, rights),
		'chat': lambda: types.ChatParticipant(uid, 1, None),
		'chat_admin': lambda: types.ChatParticipantAdmin(uid, 1, None),
	}[role]()
	return user


class Telegram:
	"""قائمة أعضاء حقيقية الأثر: الحظر يزيل، والتنزيل يلغي الإشراف، والمشرف لا يُحظر."""
	def __init__(self, people, failures=None, page=None, **rights):
		self.people = {user.id: user for user in people}
		self.failures = failures or {}
		self.page = page
		self.rights = {'is_creator': False, 'ban_users': True, 'add_admins': False, **rights}
		self.calls = []
		self.active = self.peak = self.reads = 0
		self.connected = True
		self.stale = []

	def is_connected(self):
		return self.connected

	async def get_me(self):
		return Row(id=ME)

	async def get_permissions(self, chat, who):
		if isinstance(self.rights, Exception):
			raise self.rights
		return Row(**self.rights)

	async def get_entity(self, chat):
		return types.Channel(5, 'Team', None, None, megagroup=True)

	async def get_participants(self, chat, limit=None, filter=None):
		if isinstance(filter, types.ChannelParticipantsBots):
			return Row(total=sum(user.bot for user in self.people.values()))
		if limit == 0:
			return Row(total=len(self.people))
		if isinstance(chat, types.Chat):
			return list(self.people.values())
		return [user for user in self.people.values() if not isinstance(user.participant, types.ChannelParticipant)]

	async def iter_participants(self, chat):
		self.reads += 1
		if self.stale:
			for user in self.stale.pop(0):
				yield user
			return
		for user in list(self.people.values())[:self.page]:
			yield user

	async def __call__(self, request):
		self.calls.append(request)
		self.active += 1
		self.peak = max(self.peak, self.active)
		await asyncio.sleep(0)
		self.active -= 1
		uid = (getattr(request, 'participant', None) or request.user_id).user_id
		queue = self.failures.get((type(request), uid)) or self.failures.get(uid)
		if queue:
			problem = queue.pop(0)
			if isinstance(problem, Exception):
				raise problem
		if isinstance(request, channels.EditAdminRequest):
			self.people[uid].participant = types.ChannelParticipant(uid, None)
		elif isinstance(self.people[uid].participant, types.ChannelParticipantAdmin):
			raise errors.UserAdminInvalidError(None)
		else:
			del self.people[uid]

	def removed(self):
		return [call.participant.user_id for call in self.calls if isinstance(call, channels.EditBannedRequest)]


class Kick(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.status = Row(edit=AsyncMock(), delete=AsyncMock(), id=50)
		self.notices = []

		async def notice(uid, text, **options):
			self.notices.append((text, options))
			return self.status
		self.enterContext(patch.object(kick_all, 'send_notification', notice))
		self.ask = self.enterContext(patch.object(confirmation, 'in_bot', AsyncMock(return_value=self.status)))
		self.wait = self.enterContext(patch.object(limits, 'pause', AsyncMock(wraps=limits.pause)))
		self.enterContext(patch.object(redo, 'records', {}))
		self.chat = types.Channel(5, 'Team', None, None, megagroup=True)
		sleep = asyncio.sleep
		self.pauses = []

		async def quick(seconds):
			self.pauses.append(seconds)
			await sleep(0)
		for module in (limits, kick_sweep):
			self.enterContext(patch.object(module, 'asyncio', Row(**{**vars(asyncio), 'sleep': quick})))

	def event(self, client):
		return Row(client=client, chat_id=CHAT, get_chat=AsyncMock(return_value=self.chat))

	async def kick(self, client, **options):
		await kick_all.handle_kickall(self.event(client), ME, **options)
		return [call.args[0] for call in self.status.edit.await_args_list]

	def text(self, key, **values):
		return i18n.text(ME, 'kickall.' + key, chat='Team', **values)

	def crowd(self, *ids):
		return [person(ME, 'admin'), *(person(uid) for uid in ids)]

	async def test_one_ban_each_four_at_a_time_without_delays(self):
		client = Telegram([*self.crowd(*range(10, 31)), person(5, bot=True)])
		shown = await self.kick(client)
		self.assertEqual(sorted(client.removed()), list(range(10, 31)))
		self.assertEqual(client.peak, 4)
		self.assertEqual(self.pauses, [])
		request = client.calls[0]
		self.assertIsInstance(request, channels.EditBannedRequest)
		self.assertEqual((request.banned_rights.view_messages, request.banned_rights.until_date), (True, None))
		self.assertEqual(shown[0], self.text('progress', kicked=0, total=23))
		self.assertEqual(shown[-1], self.text('done', kicked=21, skipped=2, before=23, after=2))
		self.ask.assert_awaited_once_with(ME, self.text('confirm', count=21, skipped=0), keep=True)
		self.assertEqual(self.notices, [])

	async def test_unreadable_bot_count_only_affects_the_estimate(self):
		client = Telegram([*self.crowd(10), person(5, bot=True)])
		read = client.get_participants

		async def partial(chat, limit=None, filter=None):
			if isinstance(filter, types.ChannelParticipantsBots):
				raise OSError
			return await read(chat, limit, filter)
		client.get_participants = partial
		await self.kick(client)
		self.assertEqual(self.ask.await_args.args[1], self.text('confirm', count=2, skipped=0))
		self.assertEqual(client.removed(), [10])

	async def test_declined_question_removes_nobody(self):
		self.ask.return_value = None
		client = Telegram(self.crowd(10))
		self.assertEqual(await self.kick(client), [])
		self.assertEqual((client.calls, self.notices), ([], []))

	async def test_owner_demotes_every_admin_first(self):
		client = Telegram([person(ME, 'owner'), person(7, 'admin'), person(8, 'admin'), person(6, 'admin', bot=True), person(10)], is_creator=True)
		shown = await self.kick(client)
		self.assertEqual([type(call).__name__ for call in client.calls[:2]], ['EditAdminRequest'] * 2)
		self.assertEqual(sorted(client.removed()), [7, 8, 10])
		self.assertEqual(shown[:2], [self.text('demoting', count=2), self.text('progress', kicked=0, total=5)])
		self.assertEqual(shown[-1], self.text('done', kicked=3, skipped=2, before=5, after=2))
		self.assertEqual(self.ask.await_args.args[1], self.text('confirm', count=3, skipped=0))

	async def test_admin_demotes_only_editable_ones(self):
		people = [person(ME, 'admin'), person(1, 'owner'), person(7, 'admin', can_edit=True), person(8, 'admin'), person(10)]
		client = Telegram(people, add_admins=True)
		shown = await self.kick(client)
		self.assertEqual(sorted(client.removed()), [7, 10])
		self.assertEqual(self.ask.await_args.args[1], self.text('confirm', count=2, skipped=2))
		self.assertEqual(shown[-1], self.text('done', kicked=2, skipped=3, before=5, after=3))
		client = Telegram([person(ME, 'admin'), person(7, 'admin', can_edit=True), person(10)])
		await self.kick(client)
		self.assertEqual(client.removed(), [10])

	async def test_bounded_wait_during_demotion_and_missing_screens(self):
		self.status.delete.side_effect = OSError
		client = Telegram([person(ME, 'owner'), person(7, 'admin'), person(10)], {7: [errors.FloodWaitError(None, capture=901)]}, is_creator=True)
		await self.kick(client)
		self.assertIn(i18n.text(ME, 'tasks.reason_wait', time='16 دقيقة'), self.notices[-1][0])
		self.assertEqual(client.removed(), [])
		self.status.delete.assert_awaited_once_with()
		sweep = kick_sweep.Sweep(client, self.chat, ME)
		await kick_all.halted(ME, None, CHAT, 'Team', sweep, 1, limits.Stopped('offline'))
		self.assertEqual(self.status.delete.await_count, 1)

	async def test_group_creator_removes_admins_without_demotion(self):
		self.chat = types.Chat(5, 'Team', None, 4, None, 1)
		client = Telegram([person(ME, 'chat_admin'), person(7, 'chat_admin')], is_creator=True)
		await self.kick(client)
		self.assertEqual([type(call).__name__ for call in client.calls], ['DeleteChatUserRequest'])

	async def test_silent_stop_without_a_screen(self):
		client = Telegram(self.crowd(10))
		sweep = kick_sweep.Sweep(client, self.chat, ME)

		async def work():
			jobs.silent.add(asyncio.current_task())
			with patch.object(kick_all, 'execute', AsyncMock(side_effect=asyncio.CancelledError)):
				await kick_all.supervise(ME, CHAT, None, sweep, [], 'Team', 1)
		with self.assertRaises(asyncio.CancelledError):
			await asyncio.create_task(work())
		self.assertEqual(self.notices, [])

	async def test_failed_demotion_skips_that_admin(self):
		people = [person(ME, 'owner'), person(7, 'admin'), person(8, 'admin'), person(10)]
		client = Telegram(people, {(channels.EditAdminRequest, 7): [errors.BadRequestError(None, 'x')], (channels.EditAdminRequest, 8): [errors.FloodWaitError(None, capture=5)]}, is_creator=True)
		await self.kick(client)
		self.assertEqual(sorted(client.removed()), [8, 10])
		self.assertEqual(self.pauses, [6])

	async def test_unreadable_admin_list_still_asks(self):
		client = Telegram(self.crowd(10))
		read = client.get_participants

		async def partial(chat, limit=None, filter=None):
			if isinstance(filter, types.ChannelParticipantsAdmins):
				raise OSError
			return await read(chat, limit, filter)
		client.get_participants = partial
		await self.kick(client)
		self.assertEqual(self.ask.await_args.args[1], self.text('confirm', count=1, skipped='?'))
		self.assertEqual(client.removed(), [10])

	async def test_broadcast_list_is_read_until_empty(self):
		self.chat = types.Channel(5, 'Team', None, None, broadcast=True)
		client = Telegram(self.crowd(*range(10, 20)), page=4)
		shown = await self.kick(client)
		self.assertEqual(sorted(client.removed()), list(range(10, 20)))
		self.assertEqual(self.pauses, [1, 1, 1])
		self.assertEqual(shown[-1], self.text('done', kicked=10, skipped=1, before=11, after=1))

	async def test_stale_page_does_not_end_or_repeat(self):
		self.chat = types.Channel(5, 'Team', None, None, broadcast=True)
		client = Telegram(self.crowd(10, 11, 12), page=3)
		first = [client.people[uid] for uid in (ME, 10, 11)]
		client.stale = [first, first]
		await self.kick(client)
		self.assertEqual(sorted(client.removed()), [10, 11, 12])

	async def test_flood_pauses_everyone_then_narrows(self):
		flood = errors.FloodWaitError(None, capture=30)
		client = Telegram(self.crowd(*range(10, 30)), {10: [flood], 11: [errors.FloodWaitError(None, capture=40)]})
		shown = await self.kick(client)
		self.assertEqual(self.pauses, [41])
		self.assertEqual(sorted(set(client.removed())), list(range(10, 30)))
		self.assertEqual([client.removed().count(uid) for uid in (10, 11, 12, 29)], [2, 2, 1, 1])
		self.assertIn('20', shown[-1])
		sweep = kick_sweep.Sweep(client, self.chat, ME)
		for expected in (2, 1, 1):
			sweep.flood = flood
			client.people = {40: person(40)}
			client.failures = {40: [flood]}
			sweep.queue.append(client.people[40])
			await sweep.drain(AsyncMock())
			self.assertEqual(sweep.width, expected)

	async def test_each_refusal_has_its_own_outcome(self):
		client = Telegram(self.crowd(10, 11, 12, 13, 14), {10: [errors.UserAdminInvalidError(None)], 11: [TimeoutError()], 12: [TimeoutError(), TimeoutError()],
			13: [errors.ServerError(None, 'x')]})
		shown = await self.kick(client)
		self.assertEqual(shown[-1], self.text('done', kicked=3, skipped=3, before=6, after=3))
		self.assertEqual([client.removed().count(uid) for uid in range(10, 15)], [1, 2, 2, 2, 1])

	async def test_lost_permission_stops_at_once(self):
		client = Telegram(self.crowd(10, 11, 12), {10: [errors.ChatAdminRequiredError(None)], 11: [errors.ChatAdminRequiredError(None)], 12: [errors.ChatAdminRequiredError(None)]})
		shown = await self.kick(client)
		self.assertEqual(shown[-1], self.text('stopped_report', kicked=0, total=4, reason=i18n.text(ME, 'tasks.reason_kick_rights')))
		self.assertEqual((self.notices, redo.records), ([], {}))

	async def halted(self, client, reason):
		await self.kick(client)
		text, options = self.notices[-1]
		self.assertEqual(text, self.text('stopped_report', kicked=3, total=5, reason=reason))
		self.assertEqual([button.text for button in options['rows'][0]], [i18n.text(ME, 'tasks.redo')])
		self.assertIs(options['urgent'], True)
		self.status.delete.assert_awaited_once_with()
		return next(iter(redo.records.values()))

	async def test_disconnect_stops_with_a_button_that_continues(self):
		client = Telegram(self.crowd(10, 11, 12, 13), {13: [ConnectionError()]})
		record = await self.halted(client, i18n.text(ME, 'tasks.reason_offline'))
		fresh = Telegram(list(client.people.values()))
		await record['run'](fresh)
		await asyncio.gather(*jobs.active_processes.get(ME, {}).values())
		self.assertEqual(fresh.removed(), [13])
		self.assertEqual(self.ask.await_count, 1)
		self.assertEqual(self.notices[-1][0], self.text('started'))
		self.assertIs(record['chat'], self.chat)

	async def test_redo_that_cannot_open_the_chat_explains_itself(self):
		client = Telegram(self.crowd(10, 11, 12, 13), {13: [ConnectionError()]})
		record = await self.halted(client, i18n.text(ME, 'tasks.reason_offline'))
		for failure, key, buttons in ((ValueError(), 'redo_failed', 1), (errors.ChannelInvalidError(None), 'redo_lost', 0)):
			redo.records.clear()
			fresh = Telegram([])
			fresh.get_entity = AsyncMock(side_effect=failure)
			with patch.object(redo, 'send_notification', AsyncMock()) as notice, self.assertLogs(level='WARNING'):
				await record['run'](fresh)
				await asyncio.gather(*jobs.active_processes.get(ME, {}).values())
			self.assertEqual(notice.await_args.args, (ME, i18n.text(ME, 'tasks.' + key, chat='Team')))
			self.assertEqual((len(redo.records), bool(notice.await_args.kwargs['rows'])), (buttons, bool(buttons)))

	async def test_disconnect_during_demotion(self):
		client = Telegram([person(ME, 'owner'), person(7, 'admin'), person(10)], {7: [ConnectionError()]}, is_creator=True)
		await self.kick(client)
		self.assertIn(i18n.text(ME, 'tasks.reason_offline'), self.notices[-1][0])
		self.assertEqual(client.removed(), [])

	async def test_long_wait_stops_with_its_duration(self):
		client = Telegram(self.crowd(10, 11, 12, 13), {13: [errors.FloodWaitError(None, capture=7200)]})
		record = await self.halted(client, i18n.text(ME, 'tasks.reason_wait', time='2 ساعة'))
		self.assertGreater(record['ready'], 7000)
		self.assertEqual(self.pauses, [])

	async def test_stop_reports_cleans_up_or_names_the_disconnect(self):
		for mode in ('stop', 'quiet', 'offline'):
			client = Telegram(self.crowd(10, 11))
			gate = asyncio.Event()
			original = client.__class__.__call__

			async def blocked(request, current=client):
				if request.participant.user_id == 11:
					gate.set()
					await asyncio.Event().wait()
				await original(current, request)
			proxy = Mock(wraps=client, side_effect=blocked)
			proxy.iter_participants = client.iter_participants
			self.status.edit.reset_mock()
			self.status.delete.reset_mock()
			self.notices.clear()
			task = asyncio.create_task(kick_all.handle_kickall(self.event(proxy), ME))
			await gate.wait()
			await self.reach(lambda: 10 not in client.people)
			client.connected = mode != 'offline'
			jobs.cancel(ME, CHAT, task, quiet=mode == 'quiet')
			with self.assertRaises(asyncio.CancelledError):
				await task
			last = self.status.edit.await_args.args[0]
			self.assertEqual(last == self.text('stopped', kicked=1, skipped=1, total=3), mode == 'stop')
			self.assertEqual(len(self.notices), int(mode == 'offline'))
			self.assertEqual(self.status.delete.await_count, int(mode != 'stop'))

	async def test_no_permission_or_private_chat(self):
		for rights in ({'ban_users': False}, errors.ChatAdminRequiredError(None), OSError()):
			client = Telegram(self.crowd(10))
			client.rights = rights if isinstance(rights, Exception) else {**client.rights, **rights}
			self.notices.clear()
			await self.kick(client)
			self.assertEqual([text for text, _ in self.notices], [i18n.text(ME, 'kickall.no_permission')])
			self.assertEqual(client.calls, [])
		self.chat = types.User(7)
		await self.kick(client)
		self.assertEqual(len(self.notices), 1)

	async def test_unexpected_error_hides_its_detail(self):
		client = Telegram(self.crowd(10))
		client.iter_participants = Mock(side_effect=ValueError('private detail'))
		shown = await self.kick(client)
		self.assertEqual(shown[-1], i18n.text(ME, 'kickall.error', error='ValueError'))

	async def test_every_removal_reaches_the_progress_bar(self):
		with patch.object(kick_sweep, 'SHOW_EVERY', 0):
			shown = await self.kick(Telegram(self.crowd(10, 11, 12)))
		self.assertEqual(shown[:-1], [self.text('progress', kicked=kicked, total=4) for kicked in range(4)])

	async def test_basic_group_uses_its_own_request(self):
		self.chat = types.Chat(5, 'Team', None, 4, None, 1)
		people = [person(ME, 'chat_admin'), person(7, 'chat_admin'), person(10, 'chat')]
		client = Telegram(people)
		await self.kick(client)
		self.assertEqual([(type(call).__name__, call.chat_id, call.user_id.user_id) for call in client.calls], [('DeleteChatUserRequest', 5, 10)])
		self.assertEqual(client.reads, 1)
		self.assertEqual(self.ask.await_args.args[1], self.text('confirm', count=1, skipped=1))

	async def test_progress_is_written_at_most_every_three_seconds(self):
		bar = kick_sweep.Bar(ME, self.status, 'Team', 9)
		clock = Mock(side_effect=[0, 1, 2.9, 3, 4])
		with patch.object(kick_sweep.asyncio, 'get_running_loop', lambda: Row(time=clock)):
			for kicked in (0, 1, 2, 3, 4):
				await bar.kicking(kicked)
		self.assertEqual([call.args[0] for call in self.status.edit.await_args_list], [self.text('progress', kicked=kicked, total=9) for kicked in (0, 3)])
		self.status.edit.side_effect = OSError
		await bar.write('x')
		await kick_sweep.Bar(ME, None, 'Team', 9).write('x')

	async def test_member_count_and_final_screen(self):
		client = Row(get_entity=AsyncMock(side_effect=[OSError, Row(participants_count=None), Row(participants_count=-1), Row(participants_count=0)]),
			get_participants=AsyncMock(side_effect=OSError))
		self.assertEqual([await kick_all.member_count(client, 1, 'x') for _ in range(4)], ['x', 'x', 'x', 0])
		client.get_participants = AsyncMock(return_value=Row(total=7))
		self.assertEqual(await kick_all.member_count(client, 1, 'x'), 7)
		client.get_participants.assert_awaited_once_with(1, limit=0)
		self.status.edit.side_effect = OSError
		await kick_all.finish(ME, self.status, 'text')
		await kick_all.finish(ME, None, 'other')
		self.assertEqual([text for text, _ in self.notices], ['text', 'other'])


class RedoButton(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.object(redo, 'records', {}))
		self.run_again = AsyncMock()
		self.client = self.enterContext(patch.object(session_manager, 'get_client', AsyncMock(return_value='client')))

	def event(self, data, uid=ME):
		return Row(sender_id=uid, data=data, answer=AsyncMock(), delete=AsyncMock())

	async def press(self, data, uid=ME):
		event = self.event(data, uid)
		await redo.press(event)
		return event.answer.await_args

	async def test_runs_once_for_its_owner(self):
		[[button]] = redo.buttons(ME, 7, self.run_again)
		data = button.type.data
		self.assertEqual((await self.press(data, 3)).args, (i18n.text(3, 'confirm.expired'),))
		self.run_again.assert_not_awaited()
		event = self.event(data)
		await redo.press(event)
		event.answer.assert_awaited_once_with()
		event.delete.assert_awaited_once_with()
		self.run_again.assert_awaited_once_with('client')
		self.assertEqual((await self.press(data)).args, (i18n.text(ME, 'confirm.expired'),))

	async def test_wait_offline_or_busy_keeps_the_button(self):
		[[button]] = redo.buttons(ME, 7, self.run_again, 120)
		answer = await self.press(button.type.data)
		self.assertEqual((answer.args, answer.kwargs), ((i18n.text(ME, 'tasks.redo_wait', time='2 دقيقة'),), dict(alert=True)))
		next(iter(redo.records.values()))['ready'] = 0
		self.client.return_value = None
		self.assertEqual((await self.press(button.type.data)).args, (i18n.text(ME, 'tasks.redo_offline'),))
		self.client.return_value = 'client'
		with patch.object(jobs, 'unavailable', return_value='tasks.busy'):
			self.assertEqual((await self.press(button.type.data)).args, (i18n.text(ME, 'tasks.busy'),))
		self.assertEqual(len(redo.records), 1)
		event = self.event(button.type.data)
		event.delete.side_effect = OSError
		await redo.press(event)
		self.run_again.assert_awaited_once_with('client')

	async def test_new_connection_learns_the_chat_from_the_button(self):
		chat = types.Channel(5, 'Team', None, None, megagroup=True, access_hash=77)
		fresh = TelegramClient(StringSession(), 1, 'a' * 32)
		self.client.return_value = fresh
		[[button]] = redo.buttons(ME, -1000000000005, self.run_again, chat=chat)
		await redo.press(self.event(button.type.data))
		self.run_again.assert_awaited_once_with(fresh)
		peer = await fresh.get_input_entity(-1000000000005)
		self.assertEqual((peer.channel_id, peer.access_hash), (5, 77))
		with self.assertLogs(level='WARNING'):
			redo.recall(None, chat)

	async def test_memory_is_bounded(self):
		for _ in range(redo.LIMIT + 1):
			redo.buttons(ME, 7, self.run_again)
		self.assertEqual(len(redo.records), redo.LIMIT)
