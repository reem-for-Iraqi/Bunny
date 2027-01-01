"""البنود 177–180 و187–191: ما يحدث بعد انقطاع أو توقف أو امتلاء، ببيانات اصطناعية."""
import asyncio
import json
import os
import threading
import time
from contextlib import chdir
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, Mock, patch

from telethon import Button, errors, functions, types

import config
from database import db, media, models, restore
from handlers.common import pages
from handlers.user import auth, block_transfer, client_events, monitor_notices, paging, transfer_checks
from handlers.user import transfer_catchup as catchup
from managers import button_features, notices, permissions, session_link, startup, watchdog
from managers import process_manager as jobs
from managers import session_manager as sessions
from tests import probe_transfer
from tests.support import Case
from tests.test_account_lifecycle import Accounts, Client
from tests.test_events import notice
from tests.test_transfer_guard import START, Setup
from utils import localization as i18n
from utils import ui


class CatchUp(Setup):
	def old(self, hours=1, **values):
		msg = self.make(**values) and self.client.msg
		for item in (msg, self.client.log, self.client.former):
			item.date = START - timedelta(hours=hours)
		self.client.get_input_entity = AsyncMock(return_value='peer')
		return msg

	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.object(catchup, 'datetime', Mock(now=lambda zone: START)))
		self.sent = self.enterContext(patch.object(catchup, 'send_notification', AsyncMock(return_value='sent')))
		self.old()

	async def read(self, *messages):
		rows = list(messages) or [self.client.msg]

		async def get_messages(peer, ids=None, limit=None):
			return rows if limit else self.client.msg
		self.client.get_messages = get_messages
		await catchup.run(self.client, 2)
		return [call.args[1] for call in self.sent.await_args_list]

	def missed(self):
		return i18n.text(2, 'block_transfer.missed', name='تجربة')

	async def test_recent_transfer_is_handled_as_usual(self):
		for seconds, pressed in ((180, 1), (181, 0)):
			msg = self.old()
			for item in (msg, self.client.log, self.client.former):
				item.date = START - timedelta(seconds=seconds)
			with patch.object(block_transfer, 'check_block_transfer', AsyncMock()) as check:
				await self.read()
			self.assertEqual(check.await_count, pressed)
			if pressed:
				event = check.await_args.args[0]
				self.assertEqual((event.message, event.client, await event.get_input_chat()), (msg, self.client, 'peer'))

	async def test_older_transfer_is_reported_once_and_never_acted_on(self):
		self.assertEqual(await self.read(), [self.missed()])
		self.assertEqual(await self.read(), [self.missed()])
		self.assertEqual({type(call) for call in self.client.calls}, {functions.channels.GetParticipantRequest})
		self.assertEqual(next(iter((await self.recorded()).values()))['state'], 'done')

	async def recorded(self):
		return json.loads((await models.get_settings(2))['recent_transfers'] or '{}')

	async def test_unfinished_press_is_reported_once_without_another_press(self):
		for seconds in (20, 7200):
			msg = self.old()
			for item in (msg, self.client.log, self.client.former):
				item.date = START - timedelta(seconds=seconds)
			await db.run(block_transfer.marking(2, msg.id, 'running'))
			self.client.calls.clear()
			self.sent.reset_mock()
			with patch.object(block_transfer, 'check_block_transfer', AsyncMock()) as check:
				self.assertEqual(await self.read(), [self.missed()])
				check.assert_not_awaited()
				self.assertEqual({type(call) for call in self.client.calls}, {functions.channels.GetParticipantRequest})
				self.assertEqual((await self.recorded())[str(msg.id)]['state'], 'done')
				self.sent.reset_mock()
			if seconds > 180:
				self.assertEqual(await self.read(), [])

	async def test_unfinished_press_is_silent_when_ownership_is_gone(self):
		self.client.owner = types.ChannelParticipant(2, START)
		await db.run(block_transfer.marking(2, self.client.msg.id, 'running'))
		self.assertEqual(await self.read(), [])

	async def test_undelivered_report_is_tried_again_later(self):
		self.sent.return_value = None
		await self.read()
		self.assertEqual(next(iter((await self.recorded()).values()))['state'], 'reserved')

	async def test_limits_and_states_that_stay_silent(self):
		for hours, expected in ((24, 1), (24.01, 0), (-1, 0)):
			self.sent.reset_mock()
			await db.execute("UPDATE settings SET recent_transfers=NULL WHERE user_id=2")
			self.old(hours)
			self.assertEqual(len(await self.read()), expected, hours)
		self.sent.reset_mock()
		await db.execute("UPDATE settings SET recent_transfers=NULL WHERE user_id=2")
		self.old()
		self.client.owner = types.ChannelParticipant(2, START)
		await self.read()
		self.old().reply_markup = None
		await self.read()
		self.old().sender_id = 5
		await self.read()
		self.old()
		self.client.chats = []
		await self.read()
		await models.update_settings(2, block_transfer=0)
		self.old()
		await self.read()
		self.sent.assert_not_awaited()

	async def test_lost_log_needs_a_single_owned_chat(self):
		async def empty(chat, **options):
			return
			yield
		self.client.iter_admin_log = empty
		self.assertEqual(len(await self.read()), 1)
		await db.execute("UPDATE settings SET recent_transfers=NULL WHERE user_id=2")
		self.sent.reset_mock()
		self.client.chats = [self.client.chat, self.client.chat]
		self.assertEqual(await self.read(), [])

	async def test_unknown_language_and_quiet_old_notices(self):
		msg = self.old()
		strange = notice('\u26a0\ufe0f Вам передан канал: تجربة', 'Отклонить')
		strange.date = msg.date
		with patch.object(transfer_checks, 'warn', Mock()) as warned:
			broken = notice(label='زر آخر')
			broken.date = msg.date
			self.assertEqual(await self.read(strange, broken), [self.missed()])
			warned.assert_not_called()

	async def test_failure_and_denied_feature(self):
		self.client.get_messages = AsyncMock(side_effect=OSError)
		with self.assertLogs(level='WARNING'):
			await catchup.run(self.client, 2)
		with patch.object(permissions, 'restricted', {'transfer'}):
			self.assertIsNone(catchup.start(self.client, 2))
		with patch.object(catchup, 'run', AsyncMock()) as run:
			task = catchup.start(self.client, 2)
			self.assertIn(task, catchup.active)
			self.assertEqual((jobs.features_by_task[task], jobs.task_owners[task]), (('transfer',), 2))
			await task
			await asyncio.sleep(0)
			run.assert_awaited_once_with(self.client, 2)
		self.assertFalse(catchup.active)


class Closed(Accounts):
	async def test_each_reason_is_told_once_and_not_retried(self):
		for error, key, linked, active in ((errors.UserDeactivatedBanError, 'banned', True, 0), (errors.UserDeactivatedError, 'deactivated', True, 0),
				(errors.AuthKeyDuplicatedError, 'duplicated', False, 1), (errors.SessionRevokedError, 'expired', False, 1)):
			await models.save_session(2, 'demo')
			await models.update_settings(2, is_active=1)
			self.notice.reset_mock()
			self.alarm.reset_mock()
			client = Client(fail={'connect': error(None)})
			with patch.object(session_link, 'make_client', return_value=client) as make:
				await sessions.start_session(2)
				await self.reach(lambda: 2 not in sessions.workers)
				self.assertEqual(make.call_count, 1)
			self.notice.assert_awaited_once_with(2, i18n.text(2, 'start.' + key), urgent=True, group='account')
			self.assertEqual(self.alarm.await_count, int(key != 'expired'))
			self.assertEqual(sessions.stopped[2], key)
			self.assertEqual((bool(await models.get_session(2)), (await models.get_settings(2))['is_active']), (linked, active))

	async def test_duplicate_inside_a_handler_ends_the_worker_first(self):
		client = Client()
		with patch.object(session_link, 'make_client', return_value=client):
			await sessions.start_session(2)
			self.assertTrue(await session_link.wait_ready(2, 2))
			event = Row(client=client)
			with patch.object(client_events, 'duplicate', side_effect=errors.AuthKeyDuplicatedError(None)), self.assertLogs(level='ERROR'):
				await client_events.handle_session_event(event, 2)
			await self.reach(lambda: self.notice.await_count)
		self.notice.assert_awaited_once_with(2, i18n.text(2, 'start.duplicated'), urgent=True, group='account')
		self.assertIsNone(await models.get_session(2))
		await sessions.finish_worker(2, 'duplicated')
		self.assertEqual(self.notice.await_count, 1)


class PasswordMessage(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.pause = self.enterContext(patch.object(auth.asyncio, 'sleep', AsyncMock()))
		self.notice = self.enterContext(patch.object(auth, 'send_notification', AsyncMock()))

	async def outcome(self, failures, state='auth_password'):
		ui.set_state(2, state)
		self.pause.reset_mock()
		self.notice.reset_mock()
		event = Row(sender_id=2, raw_text='x', delete=AsyncMock(side_effect=[OSError()] * failures + [None] * 4))
		with patch.object(auth, 'finish', AsyncMock()), patch.object(auth, 'send_phone', AsyncMock()) as phone:
			with self.assertRaises(auth.events.StopPropagation):
				await auth.auth_input(event, None)
		await asyncio.gather(*auth.erasing)
		ui.set_state(2, None)
		return event.delete.await_count, [call.args[0] for call in self.pause.await_args_list], self.notice.await_count, phone.await_count

	async def test_silent_retries_then_one_notice(self):
		self.assertEqual(await self.outcome(0), (1, [], 0, 0))
		self.assertEqual(await self.outcome(3), (4, [1, 2, 4], 0, 0))
		self.assertEqual(await self.outcome(4), (4, [1, 2, 4], 1, 0))
		self.notice.assert_awaited_once_with(2, i18n.text(2, 'auth.erase_failed'), urgent=True)
		self.assertEqual(await self.outcome(1, 'auth_phone'), (1, [], 0, 1))


class LatestNotice(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.ids = iter(range(100, 200))
		self.bot = Row(send_message=AsyncMock(side_effect=lambda *args, **options: Row(id=next(self.ids))), delete_messages=AsyncMock())
		self.enterContext(patch.object(sessions, 'bot_client', self.bot))
		self.enterContext(patch.object(monitor_notices, 'NOTICE_GAP', 5))
		self.clock = 0
		self.enterContext(patch.object(monitor_notices, 'time', Row(monotonic=lambda: self.clock)))
		self.client = Row()
		self.enterContext(patch.object(sessions, 'clients', {2: self.client, 3: self.client}))
		await models.add_user(3, 'other')
		for uid, target in ((2, 8), (2, 9), (3, 9)):
			await models.add_monitored_user(uid, target, 'name')

	async def arrive(self, *events, uid=2):
		for event in events:
			await monitor_notices.check_and_notify_monitored_message(event, uid)

	def waits(self):
		"""Every pause in the alert code lasts until the returned event is set."""
		gate, asked = asyncio.Event(), []

		async def pause(seconds):
			asked.append(seconds)
			await gate.wait()
		self.enterContext(patch.object(monitor_notices, 'asyncio', Row(sleep=pause, create_task=asyncio.create_task, CancelledError=asyncio.CancelledError)))
		return gate, asked

	async def settle(self):
		await asyncio.gather(*monitor_notices.notify_tasks)

	def event(self, text, sender=9, chat=-5):
		return Row(client=self.client, is_group=True, out=False, chat_id=chat, sender_id=sender, message=Row(message=text, id=1, fwd_from=None), get_sender=AsyncMock(return_value=Row(first_name='**سام**')),
			get_chat=AsyncMock(return_value=Row(title='_Team_')))

	async def test_new_notice_replaces_the_older_one(self):
		for at, text in ((0, 'a **x**'), (6, 'b')):
			self.clock = at
			await monitor_notices.deliver_notification(2, self.event(text))
		call = self.bot.send_message.await_args_list[0]
		self.assertIn('a **x**', call.args[1])
		self.assertIn('**سام**', call.args[1])
		self.assertIsNone(call.kwargs['parse_mode'])
		self.bot.delete_messages.assert_awaited_once_with(2, [100])
		await monitor_notices.deliver_notification(2, self.event('other chat', chat=-6))
		await monitor_notices.deliver_notification(2, self.event('other person', sender=8))
		self.assertEqual(self.bot.delete_messages.await_count, 1)

	async def test_fast_messages_send_only_the_last(self):
		await monitor_notices.deliver_notification(2, self.event('first'))
		self.clock = 2
		gate, asked = self.waits()
		await self.arrive(*(self.event(str(number)) for number in range(40)))
		await asyncio.sleep(0)
		self.assertEqual((len(monitor_notices.notify_tasks), asked), (1, [3]))
		gate.set()
		self.clock = 5
		await self.settle()
		self.assertEqual(self.bot.send_message.await_count, 2)
		self.assertIn('39', self.bot.send_message.await_args.args[1])
		self.assertTrue(self.bot.send_message.await_args.kwargs['silent'])
		self.assertFalse(monitor_notices.serving)

	async def test_message_during_sending_is_not_lost(self):
		sent = self.bot.send_message.side_effect

		async def send(*args, **options):
			if self.bot.send_message.await_count == 1:
				await self.arrive(self.event('newer'))
			return sent()
		self.bot.send_message.side_effect = send
		self.clock = 100
		with patch.object(monitor_notices, 'NOTICE_GAP', 0):
			await self.arrive(self.event('first'))
			await self.settle()
		self.assertEqual(self.bot.send_message.await_count, 2)
		self.assertIn('newer', self.bot.send_message.await_args.args[1])

	async def test_one_member_never_uses_the_share_of_another(self):
		self.waits()
		for sender in (8, 9):
			monitor_notices.last_sent[2, -5, sender] = 0
		with patch.object(monitor_notices, 'NOTIFY_LIMIT', 1):
			await self.arrive(self.event('a', sender=8))
			with self.assertLogs(level='WARNING'):
				await self.arrive(self.event('b', sender=9))
			await self.arrive(self.event('c', sender=9), uid=3)
			self.assertEqual(set(monitor_notices.serving), {(2, -5, 8), (3, -5, 9)})
		for task in list(monitor_notices.notify_tasks):
			task.cancel()
		await asyncio.gather(*monitor_notices.notify_tasks, return_exceptions=True)
		await asyncio.sleep(0)
		self.assertFalse(monitor_notices.serving)

	async def test_waiting_alert_follows_the_account_and_the_watch(self):
		async def stop():
			jobs.blocked.add(2)

		async def pause():
			await models.update_monitor_status(2, 9, True)

		async def remove():
			await models.remove_monitored_user(2, 9)

		async def disconnect():
			sessions.clients.clear()
		for change, expected in ((stop, 0), (disconnect, 1), (pause, 0), (remove, 0)):
			self.bot.send_message.reset_mock()
			jobs.blocked.discard(2)
			sessions.clients[2] = self.client
			monitor_notices.last_sent[2, -5, 9] = self.clock = self.clock + 100
			gate, _ = self.waits()
			await models.update_monitor_status(2, 9, False)
			await self.arrive(self.event('x'))
			await asyncio.sleep(0)
			await change()
			gate.set()
			await self.settle()
			self.assertEqual(self.bot.send_message.await_count, expected, change.__name__)

	async def test_forgotten_message_ends_the_wait(self):
		monitor_notices.last_sent[2, -5, 9] = 0
		gate, _ = self.waits()
		await self.arrive(self.event('x'))
		await asyncio.sleep(0)
		monitor_notices.latest.clear()
		gate.set()
		await self.settle()
		self.bot.send_message.assert_not_awaited()

	async def test_unreadable_watch_still_reports(self):
		with patch.object(models, 'get_monitored_user', AsyncMock(side_effect=OSError)), self.assertLogs(level='WARNING'):
			self.assertIs(await monitor_notices.wanted(2, 9), True)

	async def test_sound_returns_only_after_ten_quiet_minutes(self):
		loud = []
		for at, sender in ((0, 9), (300, 9), (899, 9), (1499, 9), (1500, 8), (2098, 9)):
			self.clock = at
			await monitor_notices.deliver_notification(2, self.event('x', sender=sender))
			loud.append(not self.bot.send_message.await_args.kwargs['silent'])
		self.assertEqual(loud, [True, False, False, True, True, False])

	async def test_failed_cleanup_or_send(self):
		self.bot.delete_messages.side_effect = OSError
		for at in (0, 10):
			self.clock = at
			await monitor_notices.deliver_notification(2, self.event('x'))
		self.assertEqual(notices.entries[2]['monitor:-5:9']['id'], 101)
		self.bot.send_message.side_effect = OSError
		self.clock = 20
		with self.assertLogs(level='WARNING'):
			await monitor_notices.deliver_notification(2, self.event('x'))
		self.assertEqual(notices.entries[2]['monitor:-5:9']['id'], 101)

	async def test_withdrawn_permission_ends_the_wait(self):
		monitor_notices.last_sent[2, -5, 9] = 0
		task = asyncio.create_task(monitor_notices.deliver_notification(2, self.event('x')))
		await asyncio.sleep(0)
		task.cancel()
		await asyncio.gather(task, return_exceptions=True)
		self.assertTrue(task.cancelled())
		self.bot.send_message.assert_not_awaited()

	async def test_memory_is_bounded(self):
		monitor_notices.latest.update(dict.fromkeys(range(4096)))
		monitor_notices.last_sent.update({(0, number): 0 for number in range(4096)})
		await monitor_notices.deliver_notification(2, self.event('x'))
		self.assertEqual((len(monitor_notices.latest), len(monitor_notices.last_sent)), (4096, 4096))


class Paging(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.object(paging, 'pages', {}))

	def rows(self, count):
		return [[Button.inline(str(number), str(number).encode())] for number in range(count)]

	def shown(self, count, **options):
		text, buttons = paging.layout(2, 'x', 'T', self.rows(count), **options)
		return text, [[button.type.data.decode() for button in row] for row in buttons]

	def page(self, number, pages):
		return 'T\n' + i18n.text(2, 'paging.page', page=number, pages=pages)

	async def test_arrows_appear_only_above_twenty(self):
		self.assertEqual(self.shown(0), ('T', []))
		text, data = self.shown(20)
		self.assertEqual((text, len(data)), ('T', 20))
		text, data = self.shown(21)
		self.assertEqual((text, len(data), data[-1]), (self.page(1, 2), 21, ['page_x_1']))
		paging.pages[2, 'x'] = 1
		self.assertEqual(self.shown(21), (self.page(2, 2), [['20'], ['page_x_0']]))
		self.assertEqual(self.shown(41)[1][-1], ['page_x_0', 'page_x_2'])

	async def test_page_is_kept_and_corrected(self):
		paging.pages[2, 'x'] = 2
		self.assertEqual(self.shown(41)[0], self.page(3, 3))
		self.assertEqual(self.shown(40)[0], self.page(2, 2))
		self.assertEqual(paging.pages, {(2, 'x'): 1})
		self.assertEqual(self.shown(5)[0], 'T')
		self.assertEqual(paging.pages, {})
		paging.pages[2, 'x'] = 9999
		self.assertEqual(self.shown(30)[0], self.page(2, 2))

	async def test_fixed_rows_width_and_bounds(self):
		before, after = [[Button.inline('b', b'b')]], [[Button.inline('a', b'a')]]
		_, data = self.shown(21, before=before, after=after)
		self.assertEqual((data[0], data[-2:], len(data)), (['b'], [['page_x_1'], ['a']], 23))
		text, buttons = paging.layout(2, 'x', 'T', [row[0] for row in self.rows(21)], width=2)
		self.assertEqual([len(row) for row in buttons], [2] * 10 + [1])
		paging.pages.update({(3, number): 1 for number in range(paging.LIMIT)})
		paging.pages[2, 'x'] = 1
		self.shown(30)
		self.assertEqual(len(paging.pages), paging.LIMIT)
		paging.reset(3)
		self.assertEqual(set(paging.pages), {(2, 'x')})

	async def test_turning_opens_the_same_screen(self):
		seen = []

		async def screen(event, client, *target):
			seen.append((client, *target, dict(paging.pages)))
		for data in (b'page_perms-77_1', b'page_muted_3', b'page_unknown_1'):
			await paging.turn(Row(sender_id=2, data=data), 'bot', dict(perms=screen, muted=screen))
		self.assertEqual(seen, [('bot', 77, {(2, 'perms-77'): 1}), ('bot', {(2, 'perms-77'): 1, (2, 'muted'): 3})])
		bot = Mock()
		pages.register(bot)
		match = bot.add_event_handler.call_args.args[1].match
		for data, valid in ((b'page_ready_0', True), (b'page_perms-5_12', True), (b'page_ready_-1', False), (b'page_ready', False), (b'xpage_ready_0', False)):
			self.assertEqual(bool(match(data)), valid, data)

	async def test_every_growing_screen_is_paged(self):
		for number in range(25):
			await models.add_user(1000 + number, f'm{number}')
			await models.add_list(1, f'ready {number}', ['a'], is_ready=True)
			await models.add_list(1, f'own {number}', ['a'])
			await models.add_muted_user(1, -7, 'Team', number + 1, f'p{number}')
			await models.add_monitored_user(1, number + 1, f'w{number}')
		await models.add_list(1, 'long', [f'item {number}' for number in range(25)])
		long = max(row['list_id'] for row in await models.get_lists(1))
		sent = []

		async def record(event, client, text, buttons=None, **options):
			sent.append((text, [button.type.data for row in buttons for button in row]))
		features = tuple(f'f{number}' for number in range(21))
		names = {'f' + str(number): 'name' for number in range(21)}
		entries = [dict(id=number, stamp=number) for number in range(1, 23)]
		with patch('handlers.user.lists.send_or_edit', record), patch('handlers.user.list_contents.send_or_edit', record), patch('handlers.user.mute.send_or_edit', record), patch('handlers.user.monitor.send_or_edit', record), \
				patch('handlers.owner.members.send_or_edit', record), patch.object(ui, 'send_or_edit', record), patch.object(permissions, 'FEATURES', features), \
				patch.dict(i18n.messages['ar']['permissions'], names), patch('managers.backups.state', return_value=dict(entries=entries)):
			for name, handler in pages.SCREENS.items():
				sent.clear()
				target = {'perms': '-1000', 'items': f'-{long}'}.get(name, '')
				await paging.turn(Row(sender_id=1, is_private=True, data=f'page_{name}{target}_1'.encode()), None, pages.SCREENS)
				[(text, data)] = sent
				self.assertIn(i18n.text(1, 'paging.page', page=2, pages=2), text, name)
				self.assertIn(f'page_{name}{target}_0'.encode(), data)
				self.assertNotIn(f'page_{name}{target}_2'.encode(), data)
			sent.clear()
			await pages.backups(Row(sender_id=2, is_private=True), None)
			self.assertEqual(sent, [])

	async def test_page_buttons_respect_permissions(self):
		for data, feature in ((b'page_monitor_1', 'monitor'), (b'page_ready_1', 'ready'), (b'page_muted_1', 'unmute'), (b'page_custom_1', None)):
			self.assertEqual(button_features.bot_feature(Row(sender_id=2, data=data)), feature)


class Sweep(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(chdir(self.root))
		self.folder = Path('data/media/2')
		self.folder.mkdir(parents=True)

	def file(self, name, hours=25, folder=None):
		path = (folder or self.folder) / name
		path.parent.mkdir(parents=True, exist_ok=True)
		path.write_bytes(b'x')
		stamp = time.time() - hours * 3600
		os.utime(path, (stamp, stamp))
		return path

	async def test_only_old_unreferenced_member_files_go(self):
		kept = [self.file('used.jpg'), self.file('part.jpg'), self.file('fresh.jpg', 23.9), self.file('a', folder=Path('data/media/other')), self.file('b', folder=Path('data/media')),
			self.file('deep.jpg', folder=self.folder / 'sub')]
		gone = [self.file('lost.jpg'), self.file('x', folder=Path('data/media/77'))]
		await models.add_list(2, 'n', [dict(type='media', file_path='data/media/2/used.jpg'), dict(type='album', parts=[dict(type='media', file_path='data/media/2/part.jpg')])])
		with self.assertLogs(level='INFO') as logs:
			await startup.sweep_media()
		self.assertIn('2', logs.output[0])
		self.assertEqual([path.exists() for path in kept + gone], [True] * 6 + [False] * 2)

	async def test_any_doubt_removes_nothing(self):
		lost = self.file('lost.jpg')
		with patch.object(restore, 'read_marker', return_value={}):
			await startup.sweep_media()
		self.assertTrue(lost.exists())
		await db.execute("INSERT INTO lists (user_id, name, content) VALUES (2, 'bad', '{')")
		with self.assertLogs(level='WARNING'):
			await startup.sweep_media()
		self.assertTrue(lost.exists())
		with chdir(self.root / 'data'):
			self.assertEqual(media.sweep(db.get_connection, lambda: False), 0)


class Hang(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.object(config, 'LOG_FILE', str(self.root / 'bot.log')))

	async def test_stuck_loop_leaves_and_busy_loop_does_not(self):
		left = threading.Event()
		codes = []

		def leave(code):
			codes.append(code)
			left.set()
		guard = watchdog.Watchdog(tick=.05, limit=.5, leave=leave)
		guard.start()
		await asyncio.sleep(.3)
		self.assertEqual(codes, [])
		left.wait(5)
		self.assertEqual(codes, [watchdog.EXIT_CODE])
		self.assertIn(':', watchdog.marker().read_text(encoding='utf-8'))
		guard.stop()

	async def test_only_consecutive_missed_beats_count(self):
		for beats, expected in (((1, 1, 1), 1), ((1, 1, 2, 2, 2), 0), ((1, 1, 2, 2, 2, 2), 1), ((1, 2, 3, 4), 0)):
			guard = watchdog.Watchdog(tick=1, limit=3, leave=Mock())
			guard.beats = 1
			steps = iter(beats)

			def wait(_, current=guard, values=steps):
				value = next(values, None)
				current.beats = value or current.beats
				return value is None
			guard.done = Row(wait=wait)
			guard.watch()
			self.assertEqual(guard.leave.call_count, expected, beats)

	async def test_beat_moves_and_stops_with_the_guard(self):
		guard = watchdog.Watchdog(tick=.01, limit=100, leave=Mock())
		self.assertTrue(guard.thread.daemon)
		guard.start()
		await self.reach(lambda: guard.beats > 3)
		guard.stop()
		await asyncio.gather(guard.task, return_exceptions=True)
		self.assertTrue(guard.task.cancelled())

	async def test_stopped_guard_is_silent(self):
		guard = watchdog.Watchdog(tick=.01, limit=.02, leave=Mock())
		guard.stop()
		guard.start()
		guard.stop()
		guard.thread.join(2)
		self.assertFalse(guard.thread.is_alive())
		guard.leave.assert_not_called()
		self.assertEqual(watchdog.Watchdog().strikes, 36)

	async def test_unwritable_state_still_leaves(self):
		guard = watchdog.Watchdog(leave=Mock())
		with patch.object(config, 'LOG_FILE', str(self.root / 'missing' / 'bot.log')):
			guard.expire()
		guard.leave.assert_called_once_with(watchdog.EXIT_CODE)

	async def test_owner_is_told_once(self):
		with patch.object(ui, 'send_notification', AsyncMock()) as sent:
			await watchdog.report()
			sent.assert_not_awaited()
			watchdog.marker().write_text('main.py:1 serve', encoding='utf-8')
			with self.assertLogs(level='ERROR'):
				await watchdog.report()
			await watchdog.report()
			sent.assert_awaited_once_with(1, i18n.text(1, 'owner.unresponsive'), urgent=True)
			watchdog.marker().mkdir()
			with self.assertLogs(level='WARNING'):
				await watchdog.report()


class Probe(Case):
	async def test_lines_carry_no_personal_data(self):
		chat = types.Channel(5, 'secret name', None, None, creator=True, broadcast=True)
		update = types.UpdateChannel(5)
		line = probe_transfer.describe(update, {5: chat}, 1, 3.5)
		self.assertIn('+2.50s', line)
		self.assertIn('مالك: نعم', line)
		chat.creator = False
		chat.broadcast = False
		for text in (line, probe_transfer.describe(update, {5: chat}, 0, 0), probe_transfer.describe(update, {}, 0, 0)):
			self.assertNotIn('secret', text)
		msg = notice()
		official = Row(message=Row(peer_id=types.PeerUser(777000), reply_markup=msg.reply_markup))
		self.assertIn('أزرار: 1', probe_transfer.describe(official, {}, 0, 0))
		self.assertIsNone(probe_transfer.describe(Row(message=Row(peer_id=types.PeerUser(5))), {}, 0, 0))
		self.assertIsNone(probe_transfer.describe(Row(), {}, 0, 0))
