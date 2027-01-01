"""Deletion, removal, muting and monitoring checked by what is left in a simulated chat."""
import asyncio
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, Mock, patch

from telethon import errors, types

import config
from database import exclusions, models
from handlers.user import (
	client_events,
	command_router,
	interaction_reply,
	kick_all,
	list_items,
	mention_cmd,
	monitor,
	monitor_notices,
	mute,
	mute_cmd,
	mute_confirm,
	mute_incoming,
	mute_order,
	reply_target,
	sending_task,
	stop_cmd,
)
from handlers.user.delete import checks, commands, engine, replies, scan
from handlers.user.delete import progress as reports
from handlers.user.delete import tasks as deletion
from managers import event_info, permissions
from managers import process_manager as jobs
from managers import session_manager as sessions
from tests import test_functional_ui as screens
from tests.support import Case
from utils import localization as i18n

ME, OTHER, CHAT = 2, 9, -1000000000005


def message(uid, sender=OTHER, album=None, topic=None, chat=CHAT):
	header = Row(reply_to_top_id=None, reply_to_msg_id=topic, forum_topic=True) if topic else None
	return Row(id=uid, sender_id=sender, grouped_id=album, reply_to=header, reply_to_msg_id=topic, chat_id=chat, out=sender == ME)


class Chat:
	"""A chat that really loses the messages a request deletes."""
	def __init__(self, rows, forum=False, admin=True, failures=()):
		self.rows = {row.id: row for row in rows}
		self.entity = types.Channel(5, 'Team', None, None, megagroup=True, forum=forum)
		self.admin = admin
		self.failures = list(failures)
		self.requests = []
		self.listeners = []

	async def get_entity(self, chat):
		return self.entity

	async def get_me(self):
		return Row(id=ME)

	async def get_permissions(self, chat, who):
		return Row(is_creator=False, delete_messages=self.admin)

	async def get_messages(self, chat, ids=None, **kwargs):
		if isinstance(ids, list):
			return [self.rows.get(uid) for uid in ids]
		return self.rows.get(ids)

	async def iter_messages(self, chat, min_id=0, max_id=0, from_user=None):
		sender = ME if from_user == 'me' else from_user
		for uid in sorted(self.rows, reverse=True):
			row = self.rows[uid]
			if uid > min_id and (not max_id or uid < max_id) and sender in (None, row.sender_id):
				yield row

	def add_event_handler(self, handler, event):
		self.listeners.append(handler)

	def remove_event_handler(self, handler, event):
		self.listeners.remove(handler)

	async def delete_messages(self, chat, ids):
		self.requests.append(list(ids))
		failure = self.failures.pop(0) if self.failures else None
		if failure:
			raise failure
		gone = [uid for uid in ids if self.rows.pop(uid, None)]
		for listener in list(self.listeners):
			await listener(Row(chat_id=CHAT, deleted_ids=gone))

	@property
	def left(self):
		return sorted(self.rows)


class Actions(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(permissions, restricted=set(), member_restricted=set()))
		self.enterContext(patch.object(exclusions, 'cache', {}))
		self.notices = []

		async def notify(uid, text, **options):
			self.assertEqual(uid, ME)
			self.notices.append(text)
			return self.status
		self.status = None
		for module in (commands, deletion, engine, kick_all, permissions.ui, stop_cmd, jobs):
			self.enterContext(patch.object(module, 'send_notification', notify))
		self.cmds = await models.get_commands()
		self.addCleanup(lambda: [commands.forget(key) for key in list(commands.range_starts)])

	async def command(self, chat, text, uid=100, reply=None, topic=None, sender=ME):
		"""Send a command as the account and wait for the task it starts."""
		row = message(uid, sender, topic=topic)
		if reply:
			row.reply_to = Row(reply_to_msg_id=reply, reply_to_top_id=topic, forum_topic=bool(topic), reply_to_peer_id=None)
			row.reply_to_msg_id = reply
		row.message = text
		row.fwd_from = None
		chat.rows[uid] = row

		async def delete():
			chat.rows.pop(uid, None)

		async def replied():
			return chat.rows.get(reply)
		event = Row(message=row, id=uid, chat_id=CHAT, sender_id=sender, client=chat, delete=delete, get_reply_message=replied,
			chat=chat.entity)
		result = await commands.process_delete_command(event, ME, self.cmds, True)
		task = jobs.process_for(ME, CHAT)
		if task:
			await task
			await asyncio.sleep(0)
		return result

	def done(self, count):
		return (i18n.text(ME, 'delete.summary', title=i18n.text(ME, 'delete.done'), chat='Team') + ' '
			+ i18n.text(ME, 'delete.confirmed', count=count))


class Deletion(Actions):
	async def test_all_then_exact_report(self):
		chat = Chat(message(uid) for uid in range(1, 8))
		self.assertIs(await self.command(chat, 'delete'), True)
		self.assertEqual(chat.left, [])
		self.assertEqual(self.notices, [self.done(7)])
		self.assertFalse(chat.listeners)

	async def test_batches_never_split_or_lose_an_album(self):
		rows = [message(uid, album=4 if uid in (3, 4, 5) else None) for uid in range(1, 8)]
		chat = Chat(rows)
		with patch.object(config, 'DELETE_BATCH_SIZE', 2):
			await self.command(chat, 'delete')
		self.assertEqual(chat.requests, [[7, 6], [5, 4, 3], [2, 1]])
		self.assertEqual(self.notices, [self.done(5)])

	async def test_pause_between_batches_only(self):
		chat = Chat(message(uid) for uid in range(1, 6))
		with patch.multiple(config, DELETE_BATCH_SIZE=2, DELETE_BATCH_DELAY=3), patch.object(engine.asyncio, 'sleep', AsyncMock()) as pause:
			await self.command(chat, 'delete')
		self.assertEqual([call.args for call in pause.await_args_list if call.args != (0,)], [(3,), (3,)])

	async def test_repeated_rows_are_deleted_once(self):
		async def rows():
			for uid in (5, 5, 6, 4):
				yield message(uid)
		self.assertEqual([batch async for batch in engine.batches(rows(), None)], [[(None, [5]), (None, [4])]])

	async def test_count_measures_albums_as_one_item(self):
		rows = [message(uid, album=4 if uid in (6, 7, 8) else None) for uid in range(1, 10)]
		chat = Chat(rows)
		self.assertIs(await self.command(chat, 'delete 2'), True)
		self.assertEqual(chat.left, [1, 2, 3, 4, 5])
		self.assertEqual(self.notices, [self.done(2)])

	async def test_count_covering_everything_needs_full_permission(self):
		permissions.member_restricted.add((ME, 'delete_all'))
		denied = i18n.text(ME, 'permissions.denied', name=i18n.text(ME, 'permissions.delete_all'))
		for text, left in (('delete 3', [1, 2, 3]), ('delete 2', [1])):
			chat = Chat(message(uid) for uid in (1, 2, 3))
			await self.command(chat, text)
			self.assertEqual(chat.left, left)
		self.assertEqual(self.notices[0], denied)
		permissions.member_restricted.clear()
		chat = Chat(message(uid) for uid in (1, 2, 3))
		await self.command(chat, 'delete 3')
		self.assertEqual(chat.left, [])

	async def test_unreadable_history_is_treated_as_full_scope(self):
		permissions.member_restricted.add((ME, 'delete_all'))
		chat = Chat(message(uid) for uid in range(1, 9))
		with patch.object(scan, 'message_topic', side_effect=OSError), patch.object(scan, 'messages_in_range', side_effect=OSError):
			self.assertEqual(await scan.history_state(chat, CHAT, 1), 'unknown')
		self.assertEqual(await scan.history_state(chat, CHAT, 7), 'smaller')
		self.assertEqual(await scan.history_state(chat, CHAT, 8), 'covers')
		with patch.object(deletion, 'range', create=True), patch.object(scan, 'messages_in_range') as rows:
			async def endless():
				for _ in range(10001):
					yield message(5, album=1)
			rows.side_effect = lambda *args: endless()
			self.assertEqual(await scan.history_state(chat, CHAT, 5), 'unknown')

	async def test_own_messages_only(self):
		for text, left in (('delme', [1, 3, 5]), ('delme 1', [1, 2, 3, 5])):
			chat = Chat(message(uid, ME if uid in (2, 4) else OTHER) for uid in range(1, 6))
			await self.command(chat, text)
			self.assertEqual(chat.left, left)
		chat = Chat((message(uid, ME) for uid in (1, 2, 3)), admin=False)
		await self.command(chat, 'delme')
		self.assertEqual(chat.left, [])

	async def test_reply_deletes_everyone_from_that_message_on(self):
		chat = Chat(message(uid, OTHER if uid % 2 else 7) for uid in range(1, 9))
		await self.command(chat, 'delete', reply=3)
		self.assertEqual(chat.left, [1, 2])
		chat = Chat(message(uid) for uid in range(1, 9))
		await self.command(chat, 'delete 2', reply=5)
		self.assertEqual(chat.left, [1, 2, 3, 6, 7, 8])

	async def test_range_started_by_a_reply_covers_everyone(self):
		chat = Chat(message(uid, OTHER if uid % 2 else 7) for uid in range(1, 9))
		await self.command(chat, 'delstart', uid=20, reply=3)
		await self.command(chat, 'delend', uid=21, reply=6)
		self.assertEqual(chat.left, [1, 2, 7, 8])

	async def test_one_person_everywhere_or_by_count(self):
		for text, left in (('deluser', [2, 4, 6, 8]), ('DelUser 2', [1, 2, 3, 4, 6, 8]), ('deluser 99', [2, 4, 6, 8])):
			chat = Chat(message(uid, OTHER if uid % 2 else 7) for uid in range(1, 9))
			self.assertIs(await self.command(chat, text, reply=3), True)
			self.assertEqual(chat.left, left)

	async def test_one_person_needs_a_known_reply(self):
		for reply, key in ((None, 'user_reply'), (50, 'user_unknown')):
			chat = Chat(message(uid) for uid in (1, 2, 3))
			self.assertIs(await self.command(chat, 'deluser', reply=reply), True)
			self.assertEqual(chat.left, [1, 2, 3])
			self.assertEqual(self.notices[-1], i18n.text(ME, 'delete.' + key))

	async def test_person_command_follows_range_permission_and_its_topic(self):
		permissions.member_restricted.add((ME, 'delete_all'))
		chat = Chat([message(1), message(2, topic=11), message(3, topic=12), message(4, sender=7, topic=11)], forum=True)
		await self.command(chat, 'deluser', reply=2, topic=11)
		self.assertEqual(chat.left, [1, 3, 4])
		permissions.member_restricted.add((ME, 'delete_range'))
		await self.command(chat, 'deluser', reply=3, topic=12)
		self.assertTrue({1, 3, 4} <= set(chat.left))

	async def test_general_topic_reply_and_count(self):
		def rows():
			return [message(1), message(2, topic=11), message(3, sender=7), message(4), message(5, topic=11)]
		for text, reply, left in (('delete', 3, [1, 2, 5]), ('delete 1', 3, [1, 2, 4, 5]), ('deluser', 4, [2, 3, 5]), ('delete', None, [2, 5])):
			chat = Chat(rows(), forum=True)
			await self.command(chat, text, reply=reply)
			self.assertEqual(chat.left, left, text)

	async def test_reply_covering_the_history_needs_full_permission(self):
		service = message(1)
		service.action = object()
		permissions.member_restricted.add((ME, 'delete_all'))
		for rows, reply, deleted in (((1, 2, 3), 1, False), ((1, 2, 3), 2, True)):
			chat = Chat(message(uid) for uid in rows)
			await self.command(chat, 'delete', reply=reply)
			self.assertEqual(len(chat.left) < 3, deleted)
		chat = Chat([service, message(2), message(3)])
		await self.command(chat, 'delete', reply=2)
		self.assertEqual(chat.left, [1, 2, 3])
		chat = Chat(message(uid) for uid in (1, 2, 3))
		await self.command(chat, 'delstart', uid=20, reply=1)
		await self.command(chat, 'delend', uid=21, reply=2)
		self.assertEqual(chat.left, [3])
		with patch.object(scan, 'messages_in_range', side_effect=OSError), self.assertLogs(level='WARNING'):
			self.assertIs(await scan.covers_all(chat, CHAT, 2, 9, 9), True)
		with patch.object(scan, 'SCAN_LIMIT', 1):
			self.assertIs(await scan.covers_all(Chat([service, message(5)]), CHAT, 4, 9, 9), True)

	async def test_unknown_reply_author_deletes_only_the_command(self):
		for text in ('delete', 'delstart'):
			chat = Chat(message(uid) for uid in (1, 2, 3))
			self.assertIs(await self.command(chat, text, reply=50), True)
			self.assertEqual(chat.left, [1, 2, 3])
			self.assertFalse(commands.range_starts)
		self.assertFalse(self.notices)

	async def test_reply_from_another_chat_is_refused(self):
		chat = Chat([message(1)])
		original = replies.external_reply
		with patch.object(replies, 'external_reply', return_value=True):
			self.assertIs(await self.command(chat, 'delete', reply=1), True)
		self.assertEqual(self.notices, [i18n.text(ME, 'delete.same')])
		self.assertEqual(chat.left, [1, 100])

		def event(peer):
			return Row(chat_id=CHAT, message=Row(reply_to=Row(reply_to_peer_id=peer)))
		self.assertIs(original(event(types.PeerChannel(5))), False)
		self.assertIs(original(event(types.PeerChannel(6))), True)
		self.assertIs(original(event(object())), True)
		self.assertIs(original(event(None)), False)

	async def test_range_between_two_marks(self):
		chat = Chat(message(uid) for uid in range(1, 10))
		self.assertIs(await self.command(chat, 'delstart', uid=20, reply=3), True)
		self.assertEqual(self.notices, [])
		self.assertIs(await self.command(chat, 'delend', uid=21, reply=6), True)
		self.assertEqual(chat.left, [1, 2, 7, 8, 9])
		self.assertFalse(commands.range_starts or commands.range_targets)
		self.assertEqual(self.notices, [self.done(4)])
		# النهاية قبل البداية تعطي النطاق نفسه.
		chat = Chat(message(uid) for uid in range(1, 10))
		await self.command(chat, 'delstart', uid=20, reply=6)
		await self.command(chat, 'delend', uid=21, reply=3)
		self.assertEqual(chat.left, [1, 2, 7, 8, 9])

	async def test_range_covers_whole_albums_at_its_edges(self):
		chat = Chat(message(uid, album={2: 1, 3: 1, 7: 2, 8: 2}.get(uid)) for uid in range(1, 10))
		await self.command(chat, 'delstart', uid=20, reply=3)
		await self.command(chat, 'delend', uid=21, reply=7)
		self.assertEqual(chat.left, [1, 9])

	async def test_range_without_or_after_its_start(self):
		chat = Chat([message(1)])
		self.assertIs(await self.command(chat, 'delend'), True)
		await self.command(chat, 'delstart', uid=20, reply=1)
		start, timer = commands.range_starts[ME, CHAT]
		commands.range_starts[ME, CHAT] = start, Row(when=lambda: asyncio.get_running_loop().time() - 1, cancel=timer.cancel)
		await self.command(chat, 'delend', uid=21)
		self.assertEqual(self.notices, [i18n.text(ME, 'delete.range_no_start')] * 2)
		self.assertIn(1, chat.left)
		self.assertFalse(commands.range_starts)

	async def test_mark_expires_and_is_replaced(self):
		loop = asyncio.get_running_loop()
		with patch.object(loop, 'call_later', wraps=loop.call_later) as later:
			commands.remember((ME, CHAT), 5)
			first = commands.range_starts[ME, CHAT][1]
			commands.remember((ME, CHAT), 6)
		self.assertEqual([call.args[0] for call in later.call_args_list], [900, 900])
		self.assertTrue(first.cancelled())
		later.call_args.args[1](*later.call_args.args[2:])
		self.assertFalse(commands.range_starts or commands.range_targets)

	async def test_topics_stay_separate(self):
		rows = [message(uid, topic=11 if uid % 2 else 12) for uid in range(1, 7)]
		chat = Chat(rows, forum=True)
		await self.command(chat, 'delete', topic=11)
		self.assertEqual(chat.left, [2, 4, 6])
		chat = Chat(rows, forum=True)
		await self.command(chat, 'delete')
		self.assertEqual(chat.left, list(range(1, 7)))
		chat = Chat(rows, forum=True)
		await self.command(chat, 'delstart', uid=20, topic=11)
		self.assertTrue(commands.range_starts)
		await self.command(chat, 'delend', uid=21, topic=12)
		self.assertEqual(self.notices[-1], i18n.text(ME, 'delete.topic'))
		self.assertFalse(commands.range_starts)
		self.assertTrue(set(range(1, 7)) <= set(chat.left))

	async def test_excluded_messages_survive_and_are_reported(self):
		chat = Chat(message(uid, album=1 if uid in (2, 3) else None) for uid in (1, 2, 3, 4))
		await models.toggle_excluded_messages(CHAT, [2, 3], 1)
		await self.command(chat, 'delete')
		self.assertEqual(chat.left, [2, 3])
		self.assertEqual(self.notices, [self.done(2)])
		await self.command(chat, 'delete')
		self.assertEqual(self.notices[-1], i18n.text(ME, 'delete.summary', title=i18n.text(ME, 'delete.excluded'), chat='Team'))
		await self.command(Chat([]), 'delete')
		self.assertEqual(self.notices[-1], i18n.text(ME, 'delete.summary', title=i18n.text(ME, 'delete.empty'), chat='Team'))

	async def test_refusal_stops_and_names_the_reason(self):
		for problem, key in ((errors.ChatAdminRequiredError(None), 'delete.lost'), (errors.MessageDeleteForbiddenError(None), 'delete.refused')):
			chat = Chat((message(uid) for uid in range(1, 5)), failures=[None, problem])
			self.notices.clear()
			with patch.object(config, 'DELETE_BATCH_SIZE', 1):
				await self.command(chat, 'delete')
			self.assertEqual(len(chat.requests), 2)
			expected = i18n.text(ME, key) if key == 'delete.refused' else (
				i18n.text(ME, 'delete.summary', title=i18n.text(ME, key), chat='Team') + ' ' + i18n.text(ME, 'delete.confirmed', count=1))
			self.assertEqual(self.notices, [expected])

	async def test_flood_wait_is_honoured_up_to_the_limit(self):
		flood = errors.FloodWaitError(None, capture=7)
		with patch.object(engine.asyncio, 'sleep', AsyncMock()) as pause:
			chat = Chat([message(1)], failures=[flood])
			await self.command(chat, 'delete')
			self.assertEqual(chat.left, [])
			self.assertIn(((8,), {}), [tuple(call) for call in pause.await_args_list])
			chat = Chat([message(1)], failures=[flood, flood])
			await self.command(chat, 'delete')
			self.assertEqual((chat.requests, chat.left), ([[1]] * 3, []))
			chat = Chat([message(1)], failures=[errors.FloodWaitError(None, capture=1801)])
			await self.command(chat, 'delete')
		self.assertEqual((chat.requests, chat.left), ([[1]], [1]))
		self.assertIn(i18n.text(ME, 'delete.limit'), self.notices[-1])
		self.assertIn(i18n.text(ME, 'tasks.reason_wait', time='31 دقيقة'), self.notices[-1])
		self.assertNotIn(i18n.text(ME, 'delete.unknown', count=1), self.notices[-1])

	async def test_uncertain_batch_continues_and_is_counted(self):
		chat = Chat((message(uid) for uid in (1, 2)), failures=[TimeoutError()])
		with patch.object(config, 'DELETE_BATCH_SIZE', 1), self.assertLogs(level='WARNING'):
			await self.command(chat, 'delete')
		self.assertEqual(chat.requests, [[2], [1]])
		self.assertEqual(self.notices, [self.done(1) + ' ' + i18n.text(ME, 'delete.unknown', count=1)])

	async def test_missing_permission_changes_nothing(self):
		chat = Chat((message(uid) for uid in (1, 2)), admin=False)
		await self.command(chat, 'delete')
		self.assertEqual(chat.left, [1, 2, 100])
		self.assertEqual(self.notices, [i18n.text(ME, 'delete.permission')])
		with patch.object(Chat, 'get_entity', side_effect=OSError), patch.object(checks, 'read', side_effect=OSError):
			await self.command(chat, 'delete')
		self.assertEqual(self.notices, [i18n.text(ME, 'delete.permission')] * 2)
		self.assertIs(await checks.has_delete_permission(chat, object(), CHAT), False)
		self.assertIs(await checks.has_delete_permission(chat, types.User(5), CHAT), True)
		with patch.object(Chat, 'get_permissions', side_effect=ValueError):
			self.assertIs(await checks.has_delete_permission(chat, chat.entity, CHAT), False)

	async def test_permission_lost_between_batches(self):
		chat = Chat(message(uid) for uid in (1, 2))
		original = chat.delete_messages

		async def last_allowed(target, ids):
			await original(target, ids)
			chat.admin = False
		chat.delete_messages = last_allowed
		with patch.object(config, 'DELETE_BATCH_SIZE', 1):
			await self.command(chat, 'delete')
		self.assertEqual(chat.left, [1])
		self.assertIn(i18n.text(ME, 'delete.unverified'), self.notices[-1])

	async def test_unverifiable_album_is_never_guessed(self):
		chat = Chat([message(5, album=1), message(6, album=1), message(30, album=1)])
		self.assertEqual(await checks.resolve_message_group(chat, CHAT, 5), ([5, 6], 1))
		self.assertEqual(await checks.resolve_message_group(chat, CHAT, 40, boundary=True), ([40], None))
		for wrong in (None, message(8), message(5, chat=77), types.MessageEmpty(5, None)):
			with patch.object(Chat, 'get_messages', AsyncMock(return_value=wrong)), self.assertRaises(ValueError):
				await checks.resolve_message_group(chat, CHAT, 5)
		with patch.object(Chat, 'get_messages', AsyncMock(side_effect=[message(5, album=1), [message(6, album=1)]])):
			with self.assertRaises(ValueError):
				await checks.resolve_message_group(chat, CHAT, 5)

	async def test_other_messages_are_not_commands(self):
		chat = Chat([message(1)])
		for text in ('', '   ', 'deleted', 'delete all', 'delete 0', 'delete -1', 'delme x', 'hello'):
			self.assertIs(await self.command(chat, text), False)
		event = Row(message=Row(message='delete'))
		self.assertIs(await commands.process_delete_command(event, ME, self.cmds, False), False)
		self.assertIn(1, chat.left)

	async def test_missing_saved_words_use_the_defaults(self):
		self.cmds = None
		chat = Chat([message(1)])
		self.assertTrue(await self.command(chat, 'DELETE'))
		self.assertEqual(chat.left, [])

	async def test_late_confirmation_is_awaited(self):
		report = reports.Progress('Team', CHAT)
		report.begin([1, 2, 2048], {1: ('g', 5), 2: ('g', 5), 2048: ('m', 2048)})
		self.assertEqual(report.unknown, 2)
		asyncio.get_running_loop().call_later(.05, report.discard, [1, 2, 2048])
		started = time.monotonic()
		await report.settle(5)
		self.assertLess(time.monotonic() - started, 2)
		self.assertEqual((report.unknown, report.pending, report.unit_members), (0, {}, {}))
		self.assertEqual(report.discard([1]), 0)

	async def test_confirmations_from_other_chats_are_ignored(self):
		report = reports.Progress('Team', CHAT)
		report.begin([1, 2])
		report.channel = True
		for chat_id in (77, None):
			await report.update(Row(chat_id=chat_id, deleted_ids=[1]))
		self.assertEqual((report.deleted, report.unknown), (0, 2))
		report.channel = False
		await report.update(Row(chat_id=77, deleted_ids=[1]))
		self.assertEqual(report.deleted, 0)
		await report.update(Row(chat_id=None, deleted_ids=[1]))
		await report.update(Row(chat_id=CHAT, deleted_ids=[2, 1]))
		self.assertEqual((report.deleted, report.unknown), (2, 0))

	async def test_stop_reports_what_was_confirmed(self):
		report = reports.Progress('Team', ME)
		self.assertEqual(report.summary(True, ME), i18n.text(ME, 'delete.summary', title=i18n.text(ME, 'delete.stopped'),
			chat=i18n.text(ME, 'delete.saved_messages')) + ' ' + i18n.text(ME, 'delete.confirmed', count=0))
		report.begin([1])
		text = report.summary(True, ME)
		self.assertNotIn(i18n.text(ME, 'delete.confirmed', count=0), text)
		self.assertIn(i18n.text(ME, 'delete.unknown', count=1), text)

	async def test_cancel_during_the_final_notice_still_delivers_it(self):
		release = asyncio.Event()
		sent = []

		async def slow(uid, text, **options):
			await release.wait()
			sent.append(text)
		chat = Chat([message(1)])
		report = reports.Progress('Team', CHAT)
		with patch.object(engine, 'send_notification', slow):
			task = asyncio.create_task(engine.execute_delete_units(chat, chat.entity, CHAT, ME, report, chat.iter_messages(CHAT), None, False))
			while not chat.requests or not report.sent:
				await asyncio.sleep(0)
			await asyncio.sleep(0)
			task.cancel()
			asyncio.get_running_loop().call_soon(release.set)
			with self.assertRaises(asyncio.CancelledError):
				await task
		self.assertEqual(sent, [self.done(1)])


class Muting(Actions):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(mute_incoming, queues={}, pending={}, checking={}, locks={}))
		self.enterContext(patch.multiple(mute_order, since={}, sequence={}, numbers={}))
		self.enterContext(patch.multiple(mute_confirm, confirm={}))
		await models.add_list(ME, 'replies', ['one', 'two', 'three'])
		await models.update_settings(ME, mute_reply=1, active_list_id=1, repeat_list=0)
		await models.add_muted_user(ME, CHAT, 'Team', OTHER, 'Dana')
		self.client = AsyncMock()
		self.client.get_entity.return_value = Row(first_name='Dana')

	def incoming(self, uid=50, sender=OTHER, date=None, fail=None):
		return Row(chat_id=CHAT, sender_id=sender, id=uid, client=self.client, is_group=True, delete=AsyncMock(side_effect=fail),
			message=Row(id=uid, date=date))

	def replies(self):
		return [call.args[1] for call in self.client.send_message.await_args_list]

	async def test_only_the_muted_person_is_deleted_then_answered(self):
		other = self.incoming(sender=7)
		self.assertIs(await mute_incoming.process_mute_incoming(other, ME), False)
		other.delete.assert_not_awaited()
		for number in range(4):
			event = self.incoming(50 + number)
			self.assertIs(await mute_incoming.process_mute_incoming(event, ME), True)
			event.delete.assert_awaited_once_with()
		self.assertEqual(self.replies(), ['Dana one', 'Dana two', 'Dana three'])
		for module, store in ((mute_incoming, 'pending'), (mute_incoming, 'checking'), (mute_incoming, 'locks'), (mute_order, 'sequence'), (mute_order, 'numbers')):
			self.assertFalse(getattr(module, store), store)

	async def test_other_people_between_two_messages_do_not_freeze_replies(self):
		release = asyncio.Event()
		slow = self.incoming(50)
		slow.delete.side_effect = release.wait
		first = asyncio.create_task(mute_incoming.process_mute_incoming(slow, ME))
		await self.reach(lambda: slow.delete.await_count)
		await mute_incoming.process_mute_incoming(self.incoming(51, sender=7), ME)
		second = asyncio.create_task(mute_incoming.process_mute_incoming(self.incoming(52), ME))
		await asyncio.sleep(.05)
		self.assertEqual(self.replies(), [])
		release.set()
		self.assertEqual(await asyncio.wait_for(asyncio.gather(first, second), 2), [True, True])
		await asyncio.wait_for(mute_incoming.process_mute_incoming(self.incoming(53), ME), 2)
		self.assertEqual(self.replies(), ['Dana one', 'Dana two', 'Dana three'])
		self.assertFalse(mute_order.sequence)

	async def test_failed_later_deletion_keeps_the_earlier_reply(self):
		release = asyncio.Event()
		slow = self.incoming(50)
		slow.delete.side_effect = release.wait
		first = asyncio.create_task(mute_incoming.process_mute_incoming(slow, ME))
		await self.reach(lambda: slow.delete.await_count)
		with self.assertLogs(level='WARNING'):
			await mute_incoming.process_mute_incoming(self.incoming(51, fail=OSError()), ME)
		release.set()
		await asyncio.wait_for(first, 2)
		self.assertEqual(self.replies(), ['Dana one'])

	async def test_unmute_cancels_a_reply_waiting_for_its_turn(self):
		sending, finish = asyncio.Event(), asyncio.Event()

		async def send(*args, **kwargs):
			sending.set()
			await finish.wait()
		self.client.send_message.side_effect = send
		first = asyncio.create_task(mute_incoming.process_mute_incoming(self.incoming(50), ME))
		await sending.wait()
		waiting = self.incoming(51)
		second = asyncio.create_task(mute_incoming.process_mute_incoming(waiting, ME))
		await self.reach(lambda: waiting.delete.await_count and len(mute_incoming.checking) == 1 and not second.done())
		await asyncio.sleep(.05)
		await mute_incoming.unmuted(ME, CHAT, OTHER)
		finish.set()
		self.assertEqual(await asyncio.gather(first, second), [True, True])
		self.assertEqual(self.replies(), ['Dana one'])
		self.assertFalse(mute_incoming.pending)

	async def test_no_reply_without_deletion_or_preference(self):
		failed = self.incoming(fail=OSError())
		with self.assertLogs(level='WARNING'):
			self.assertIs(await mute_incoming.process_mute_incoming(failed, ME), True)
		self.assertIs(await mute_incoming.process_mute_incoming(self.incoming(), ME, reply_enabled=False), True)
		for change in (dict(mute_reply=0), dict(mute_reply=1, active_list_id=None)):
			await models.update_settings(ME, **change)
			event = self.incoming()
			self.assertIs(await mute_incoming.process_mute_incoming(event, ME), True)
			event.delete.assert_awaited_once_with()
		await models.update_settings(ME, active_list_id=1)
		jobs.blocked.add(ME)
		await mute_incoming.process_mute_incoming(self.incoming(), ME)
		jobs.blocked.clear()
		self.assertEqual(self.replies(), [])
		await mute_incoming.process_mute_incoming(self.incoming(), ME)
		self.assertEqual(self.replies(), ['Dana one'])

	async def test_messages_before_the_mute_are_kept(self):
		start = datetime(2026, 1, 1, tzinfo=UTC)
		mute_order.mark_muted(ME, CHAT, OTHER, start, 50)
		cases = ((start - timedelta(seconds=1), 99, 0), (start, 50, 0), (start, 49, 0), (start, 51, 1), (start + timedelta(seconds=1), 1, 1), (None, 1, 1))
		for date, uid, deleted in cases:
			event = self.incoming(uid, date=date)
			self.assertIs(await mute_incoming.process_mute_incoming(event, ME), True)
			self.assertEqual(event.delete.await_count, deleted, (date, uid))
		self.assertFalse(mute_order.before_start((start, None), start, 5))
		self.assertFalse(mute_order.before_start((start, 5), start, None))
		self.assertFalse(mute_order.before_start(start, start, 5))

	async def test_unmute_is_limited_to_its_scope(self):
		now = datetime.now(UTC)
		peers = ((ME, CHAT, OTHER), (ME, CHAT, 7), (ME, -99, OTHER), (3, CHAT, OTHER))
		for peer in peers:
			mute_order.mark_muted(*peer, now)
			mute_incoming.checking[peer] = peer
			mute_confirm.confirm[str(peer)] = dict(user_id=peer[0], chat_id=peer[1], target_id=peer[2], expires=time.monotonic() + 9)
			mute_incoming.queues[peer[0], peer[1], 1, peer[2]] = Row(ready=False, waiting=False)
		await mute_incoming.unmuted(ME, CHAT, OTHER)
		self.assertEqual(set(mute_order.since), set(peers[1:]))
		self.assertEqual(set(mute_incoming.checking), set(peers[1:]))
		self.assertEqual(set(mute_confirm.confirm), {str(peer) for peer in peers[1:]})
		self.assertEqual({(key[0], key[1], key[3]) for key in mute_incoming.queues}, set(peers[1:]))
		await mute_incoming.unmuted(ME)
		self.assertEqual(set(mute_order.since), {peers[3]})
		self.assertEqual(set(mute_incoming.checking), {peers[3]})
		self.assertEqual(set(mute_confirm.confirm), {str(peers[3])})
		self.assertEqual([key[0] for key in mute_incoming.queues], [3])
		mute_order.mark_muted(ME, CHAT, None, now)
		self.assertEqual(len(mute_order.since), 1)

	async def test_revoking_affects_only_the_named_member(self):
		def fill():
			for store in (mute_incoming.checking, mute_confirm.confirm, mute_incoming.queues, mute_incoming.pending):
				store.clear()
			for uid in (1, ME, 3):
				mute_incoming.checking[uid] = (uid, CHAT, OTHER)
				mute_confirm.confirm[uid] = dict(user_id=uid)
				for ready in (False, True):
					mute_incoming.queues[uid, CHAT, int(ready), OTHER] = Row(ready=ready)
					task = Row(ready=ready, cancelling=lambda: 0, cancel=Mock())
					tasks[uid, ready] = task
					mute_incoming.pending[Key(task)] = (uid, CHAT, 1)

		class Key:
			def __init__(self, task):
				self.__dict__.update(task.__dict__)
		tasks = {}
		for feature, only, gone in (('mute', ME, {ME}), ('mute', None, {ME, 3}), ('ready', ME, {ME}), ('mute_reply', None, {ME, 3})):
			with self.subTest(feature=feature, only=only):
				fill()
				mute_incoming.revoke(feature, only)
				kept = {1, ME, 3} - gone
				self.assertEqual(set(mute_incoming.checking), kept if feature == 'mute' else {1, ME, 3})
				self.assertEqual(set(mute_confirm.confirm), kept if feature == 'mute' else {1, ME, 3})
				expected = {(uid, ready) for uid in (1, ME, 3) for ready in (False, True)
					if uid in kept or (feature == 'ready' and not ready)}
				self.assertEqual({(key[0], bool(key[2])) for key in mute_incoming.queues}, expected)
				self.assertEqual({key for key, task in tasks.items() if task.cancel.called}, set(tasks) - expected)
				self.assertEqual(len(mute_incoming.pending), len(expected))

	async def test_revoking_ready_lists_spares_a_reply_not_yet_prepared(self):
		task = Mock(spec=['cancelling', 'cancel'], cancelling=lambda: 0)
		mute_incoming.pending[task] = (ME, CHAT, 1)
		mute_incoming.revoke('ready', ME)
		task.cancel.assert_not_called()
		self.assertIn(task, mute_incoming.pending)
		mute_incoming.pending.clear()

	async def test_group_mute_starts_at_a_whole_second_until_the_question_expires(self):
		for late, muted in ((0, True), (1, False)):
			client = object()
			record = dict(user_id=ME, client=client, chat_id=CHAT, target_id=CHAT, message_id=5, command=('Team', 'Team'), expires=100)
			mute_order.since.clear()
			with patch.dict(sessions.clients, {ME: client}), patch.object(mute_confirm, 'time', Row(monotonic=lambda late=late: 100 + late)):
				await mute_confirm.accept_mute(record)
			self.assertEqual(bool(mute_order.since), muted)
			for when, _ in mute_order.since.values():
				self.assertEqual(when.microsecond, 0)

	async def test_group_identity_waits_for_consent(self):
		bot = AsyncMock()
		await models.add_muted_user(ME, CHAT, 'Team', CHAT, 'Team')
		with patch.object(sessions, 'bot_client', bot):
			event = self.incoming(sender=CHAT)
			for _ in range(2):
				self.assertIs(await mute_incoming.process_mute_incoming(event, ME), True)
			event.delete.assert_not_awaited()
			bot.send_message.assert_awaited_once()
			token, = mute_confirm.confirm
			datas = [button.type.data for button in bot.send_message.await_args.kwargs['buttons'][0]]
			self.assertEqual(datas, [f'mute_group_yes_{token}'.encode(), f'mute_group_no_{token}'.encode()])
			press = Row(sender_id=ME, data=datas[0], delete=AsyncMock(side_effect=OSError))
			foreign = Row(sender_id=3, data=datas[0], delete=AsyncMock())
			await mute.group_confirm(foreign, bot, True)
			foreign.delete.assert_not_awaited()
			self.assertIn(token, mute_confirm.confirm)
			await mute.group_confirm(press, bot, True)
			await mute.group_confirm(press, bot, True)
		press.delete.assert_awaited_once_with()
		self.client.delete_messages.assert_awaited_once_with(CHAT, [50])
		self.assertEqual(self.replies(), ['one'])
		self.assertFalse(mute_incoming.pending)

	async def test_group_question_is_asked_once_after_a_restart(self):
		for yes, deleted, left in ((True, 3, 1), (False, 0, 0)):
			await models.clear_muted_users(ME)
			await models.add_muted_user(ME, CHAT, 'Team', CHAT, 'Team')
			await models.update_settings(ME, mute_reply=0)
			mute_order.since.clear()
			bot = AsyncMock()
			rows = [self.incoming(uid, sender=CHAT) for uid in (50, 51, 52)]
			self.client.delete_messages.reset_mock()
			with patch.object(sessions, 'bot_client', bot):
				await mute_incoming.process_mute_incoming(rows[0], ME)
				token, = mute_confirm.confirm
				await mute.group_confirm(Row(sender_id=ME, data=f'mute_group_x_{token}'.encode(), delete=AsyncMock()), bot, yes)
				for event in rows[1:]:
					self.assertIs(await mute_incoming.process_mute_incoming(event, ME), yes)
			bot.send_message.assert_awaited_once()
			self.assertEqual(self.client.delete_messages.await_count + sum(event.delete.await_count for event in rows), deleted)
			self.assertEqual(len(await models.get_muted_users(ME)), left)

	async def test_failed_group_deletion_sends_no_reply(self):
		record = dict(user_id=ME, client=self.client, chat_id=CHAT, target_id=CHAT, message_id=5, settings=await models.get_settings(ME))
		self.client.delete_messages.side_effect = OSError
		with self.assertLogs(level='WARNING'):
			await mute_incoming.confirm_group(record)
		self.assertEqual(self.replies(), [])
		self.client.delete_messages.side_effect = None
		for change in (dict(mute_reply=0), dict(active_list_id=None)):
			await mute_incoming.confirm_group(record | dict(settings=record['settings'] | change))
		await mute_incoming.confirm_group(record | dict(settings=None))
		self.assertEqual(self.replies(), [])
		self.client.send_message.side_effect = OSError
		with self.assertLogs(level='WARNING'):
			await mute_incoming.confirm_group(record)
		self.assertFalse(mute_incoming.pending)

	async def test_consent_expires_and_has_a_ceiling(self):
		now = time.monotonic()
		mute_confirm.confirm.update(old=dict(user_id=ME, chat_id=1, target_id=1, expires=now - 1),
			live=dict(user_id=ME, chat_id=1, target_id=2, expires=now + 60))
		self.assertIsNone(mute_confirm.take_confirm('old'))
		self.assertIsNone(mute_confirm.take_confirm('missing'))
		self.assertTrue(mute_confirm.pending_question(ME, 1, 2, None))
		self.assertFalse(mute_confirm.pending_question(ME, 1, 2, ('chat', 'name')))
		self.assertFalse(mute_confirm.confirm)
		for number in range(512):
			mute_confirm.confirm[number] = dict(user_id=number, chat_id=1, target_id=1, expires=now + 60)
		self.assertTrue(mute_confirm.pending_question(ME, 5, 5, None))
		mute_confirm.confirm[0]['expires'] = now - 1
		self.assertFalse(mute_confirm.pending_question(ME, 5, 5, None))

	async def test_unsent_question_leaves_no_consent(self):
		bot = AsyncMock()
		bot.send_message.side_effect = OSError
		event = self.incoming(sender=CHAT)
		loop = asyncio.get_running_loop()
		with patch.object(sessions, 'bot_client', bot), patch.object(loop, 'call_later') as later, self.assertLogs(level='WARNING'):
			self.assertIs(await mute_confirm.ask_group(ME, event, CHAT), True)
		self.assertEqual(later.call_args.args[0], mute_confirm.CONFIRM_TTL)
		self.assertFalse(mute_confirm.confirm)
		with patch.object(sessions, 'bot_client', None):
			self.assertIs(await mute_confirm.ask_group(ME, event, CHAT), True)

	async def test_accepted_group_mute_is_checked_again(self):
		record = dict(user_id=ME, client=self.client, chat_id=CHAT, target_id=CHAT, message_id=8, command=('Team', 'Team'), expires=time.monotonic() + 60)
		with patch.object(sessions, 'clients', {ME: self.client}):
			for change in (dict(target_id=7), dict(expires=time.monotonic() - 1), dict(client=None)):
				await mute_incoming.confirm_group(record | change)
			permissions.member_restricted.add((ME, 'mute'))
			await mute_incoming.confirm_group(record)
			permissions.member_restricted.clear()
			self.assertFalse(await models.is_user_muted(ME, CHAT, CHAT))
			await mute_incoming.confirm_group(record)
		self.assertTrue(await models.is_user_muted(ME, CHAT, CHAT))
		self.assertEqual(mute_order.since[ME, CHAT, CHAT][1], 8)

	async def test_queue_limits_and_shared_list_permission(self):
		settings = await models.get_settings(ME)
		key = (ME, CHAT, 1, OTHER)
		full = {number: ['x'] for number in range(256)}
		with patch.object(mute_incoming, 'queues', full):
			with patch.object(mute_incoming, 'ListCycle') as build:
				full[0] = Row(waiting=True)
				self.assertIsNone(await mute_incoming.load_queue(key, settings, lambda: True))
				build.assert_not_called()
				full.pop(0)
				self.assertIsNotNone(await mute_incoming.load_queue(key, settings, lambda: True))
		self.assertIsNone(await mute_incoming.load_queue(key, settings, lambda: False))
		self.assertIsNone(await mute_incoming.load_queue((ME, CHAT, 77, OTHER), settings, lambda: True))
		await models.add_user(1)
		await models.add_list(1, 'shared', ['a'], True)
		permissions.member_restricted.add((ME, 'ready'))
		self.assertIsNone(await mute_incoming.load_queue((ME, CHAT, 2, OTHER), settings, lambda: True))
		permissions.member_restricted.clear()
		self.assertEqual(list(await mute_incoming.load_queue((ME, CHAT, 2, OTHER), settings, lambda: True)), ['a'])
		await models.update_list(1, ME, 'replies', [])
		self.assertIsNone(await mute_incoming.load_queue(key, settings, lambda: True))

	async def test_panel_undo_and_group_upgrade(self):
		screen = AsyncMock()
		row, = await models.get_muted_users(ME)
		event = screens.event(ME, f"mute_remove_{row['id']}".encode())
		with patch.object(mute, 'send_or_edit', screen), patch.object(asyncio, 'sleep', AsyncMock()) as pause, \
				patch.object(mute, 'unmuted', AsyncMock()) as release:
			await mute.remove_muted(event, 'bot')
			release.assert_awaited_once_with(ME, CHAT, OTHER)
			pause.assert_awaited_once_with(1)
			self.assertEqual([call.args[2] for call in screen.await_args_list], [i18n.text(ME, 'mute.deleted'), i18n.text(ME, 'mute.no_muted')])
			await mute.remove_muted(event, 'bot')
			release.assert_awaited_once()
			await models.add_muted_user(ME, 5, 'Private', OTHER, 'Dana')
			await models.add_muted_user(ME, -5, 'Private', OTHER, 'Dana')
			await mute.mute_dashboard(event, 'bot')
			labels = [button.text for line in screen.await_args.args[3] for button in line]
			self.assertEqual((labels[0], labels[-1]), (i18n.text(ME, 'mute.unmute_all'), i18n.text(ME, 'settings.back')))
			self.assertEqual(set(labels[1:-1]), {'Dana | ' + i18n.text(ME, 'mute.private'), 'Dana | Private'})
			await mute.clear_all_muted(event, 'bot')
			release.assert_awaited_with(ME)
			self.assertEqual(screen.await_args_list[-2].args[2], i18n.text(ME, 'mute.deleted'))
			self.assertEqual(screen.await_args.args[2], i18n.text(ME, 'mute.no_muted'))
		self.assertFalse(await models.get_muted_users(ME))
		mute_order.mark_muted(ME, -5, OTHER, datetime.now(UTC))
		self.assertIs(await mute.migrate_muted_chat(ME, -5, -5), False)
		self.assertTrue(mute_order.since)

	async def test_recheck_survives_unreadable_chats(self):
		await models.add_muted_user(ME, -6, 'Old', OTHER, 'Dana')
		await models.add_muted_user(ME, -7, 'Older', OTHER, 'Dana')
		moved = types.Channel(44, 'New', None, None)

		async def entity(target):
			if target == CHAT:
				raise OSError
			if isinstance(target, types.InputChannel):
				if target.channel_id == 45:
					raise ValueError
				return moved
			return Row(migrated_to=types.InputChannel(44 if target == -6 else 45, 1))
		with self.assertLogs(level='WARNING') as log:
			self.assertEqual(await mute.recheck_muted_chats(ME, Row(get_entity=entity)), 1)
		self.assertEqual(len(log.records), 2)
		self.assertEqual({row['chat_id'] for row in await models.get_muted_users(ME)}, {CHAT, -7, mute.upgraded_chat_id(44)})

	async def test_command_marks_the_person_and_removes_itself(self):
		event = Row(chat_id=CHAT, client=self.client, delete=AsyncMock(), is_private=False, message=Row(id=60, reply_to_msg_id=5, date=None),
			get_reply_message=AsyncMock(return_value=Row(sender_id=7, id=5, sender=Row(first_name='Sam'))), get_chat=AsyncMock(return_value=Row(title='Team')),
			chat=Row(title='Team'))
		self.assertIs(await mute_cmd.process_mute_command(event, ME, 'other', 'mute', 'unmute'), False)
		self.assertIs(await mute_cmd.process_mute_command(event, ME, 'mute', 'mute', 'unmute'), True)
		row = next(row for row in await models.get_muted_users(ME) if row['target_user_id'] == 7)
		self.assertEqual((row['chat_id'], row['chat_name'], row['target_user_name']), (CHAT, 'Team', 'Sam'))
		self.assertEqual(mute_order.since[ME, CHAT, 7], (None, 60))
		event.delete.side_effect = OSError
		self.assertIs(await mute_cmd.process_mute_command(event, ME, 'unmute', 'mute', 'unmute'), True)
		self.assertEqual(event.delete.await_count, 2)
		self.assertNotIn((ME, CHAT, 7), mute_order.since)
		self.assertFalse(await models.is_user_muted(ME, CHAT, 7))
		self.assertTrue(await models.is_user_muted(ME, CHAT, OTHER))


class Replies(Actions):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(reply_target, known={}, fresh={}, restored={}, deleted={}))

	async def test_reference_is_scoped_and_invalidated(self):
		reply_target.remember(ME, CHAT, 5, OTHER)
		reply_target.arrived(ME, CHAT, OTHER, 5)
		reply_target.arrived(3, CHAT, OTHER, 5)
		client = AsyncMock()
		self.assertEqual(await reply_target.resolve(client, ME, CHAT, 5, OTHER), (5, None))
		client.get_messages.assert_not_awaited()
		reply_target.arrived(ME, CHAT, OTHER, 6)
		reply_target.forget(ME, CHAT, [6, 5])
		self.assertIsNone(reply_target.anchor(ME, CHAT, OTHER))
		self.assertEqual(reply_target.anchor(3, CHAT, OTHER), 5)
		self.assertNotIn((ME, CHAT, 5, OTHER), reply_target.known)
		self.assertIsNone(reply_target.candidate(ME, CHAT, OTHER, None, 5))
		self.assertEqual(reply_target.candidate(ME, CHAT, OTHER, None, 8), 8)
		self.assertEqual(reply_target.candidate(ME, CHAT, OTHER, 9, 8), 9)
		reply_target.forget(ME, CHAT, None)
		reply_target.remember(ME, CHAT, 5, OTHER)
		self.assertNotIn((ME, CHAT, 5), reply_target.deleted)
		reply_target.drop_account(ME)
		self.assertEqual([{key[0] for key in store} for store in (reply_target.known, reply_target.fresh)], [set(), {3}])

	async def test_deletion_without_a_chat_reaches_small_chats_only(self):
		for chat in (OTHER, -77, CHAT):
			reply_target.remember(ME, chat, 5, OTHER)
			reply_target.arrived(ME, chat, OTHER, 5)
		reply_target.remember(3, OTHER, 5, OTHER)
		await client_events.deleted_handler(Row(chat_id=None, deleted_ids=[5]), ME)
		self.assertEqual(set(reply_target.known), {(ME, CHAT, 5, OTHER), (3, OTHER, 5, OTHER)})
		self.assertEqual([reply_target.candidate(ME, chat, OTHER, None, 5) for chat in (OTHER, -77, CHAT)], [None, None, 5])
		self.assertEqual(reply_target.candidate(3, OTHER, OTHER, None, 5), 5)

	async def test_vanished_reply_becomes_a_mention_once(self):
		unknown = errors.BadRequestError(None, 'REPLY_MESSAGE_ID_INVALID')
		for failure in (errors.MessageIdInvalidError(None), unknown):
			reply_target.remember(ME, OTHER, 5, OTHER)
			client = AsyncMock()
			client.get_entity.return_value = Row(first_name='Dana')
			client.send_message.side_effect = [failure, None]
			context = sending_task.ReplyContext(5, None, OTHER)
			self.assertIs(await sending_task.deliver_item(client, OTHER, ME, 'hi', '', '', context), True)
			self.assertEqual([(call.args[1], call.kwargs['reply_to']) for call in client.send_message.await_args_list], [('hi', 5), ('Dana hi', None)])
			reply_target.deleted.clear()
		for failures, reply in (([errors.MessageIdInvalidError(None)] * 2, 5), ([errors.MessageIdInvalidError(None)], None), ([errors.BadRequestError(None, 'OTHER')], 5)):
			client = AsyncMock()
			client.send_message.side_effect = failures
			with self.assertRaises(errors.BadRequestError):
				await sending_task.deliver_item(client, OTHER, ME, 'hi', '', '', sending_task.ReplyContext(reply, None, None))
			self.assertEqual(client.send_message.await_count, len(failures))

	async def test_fallback_order_message_then_latest_then_mention(self):
		client = AsyncMock()
		client.get_messages.side_effect = [message(5)]
		self.assertEqual(await reply_target.resolve(client, ME, CHAT, 5, OTHER), (5, None))
		client.get_messages.side_effect = [message(5, sender=7)]
		with self.assertRaises(ValueError):
			await reply_target.resolve(client, ME, CHAT, 5, OTHER)
		client.get_messages.side_effect = [types.MessageEmpty(5, None), [message(8)]]
		self.assertEqual(await reply_target.resolve(client, ME, CHAT, 5, OTHER), (8, None))
		self.assertEqual(client.get_messages.await_args.kwargs, dict(from_user=OTHER, limit=1))
		for wrong in (message(8, sender=7), message(8, chat=1)):
			client.get_messages.side_effect = [None, [wrong]]
			with self.assertRaises(ValueError):
				await reply_target.resolve(client, ME, CHAT, 5, OTHER)
		for recent in ([], [message(5)]):
			client.get_messages.side_effect = [None, recent]
			self.assertEqual(await reply_target.resolve(client, ME, CHAT, 5, OTHER), (None, OTHER))
			self.assertTrue(reply_target.retry(ME, CHAT, OTHER))
		self.assertIsNone(await reply_target.sender(Row(get_reply_message=AsyncMock(side_effect=ValueError))))

	async def test_stores_are_bounded(self):
		for uid in range(1, 4099):
			reply_target.remember(ME, uid, 1, OTHER)
			reply_target.arrived(ME, uid, OTHER, 1)
		reply_target.forget(ME, 0, range(4098))
		for store in (reply_target.known, reply_target.fresh, reply_target.deleted):
			self.assertEqual(len(store), 4096)
		self.assertNotIn((ME, 1, 1, OTHER), reply_target.known)
		reply_target.remember(ME, None, 1, OTHER)
		reply_target.arrived(ME, CHAT, None, 1)
		self.assertNotIn((ME, CHAT, None), reply_target.fresh)

	async def test_interaction_answers_only_the_chosen_person_until_empty(self):
		client = AsyncMock()
		state = interaction_reply.InteractionState(['a', 'b'], '<', '>', OTHER, None, ME)
		jobs.add_process(ME, CHAT, state, 'interaction')

		def incoming(sender, uid):
			reply_target.remember(ME, CHAT, uid, sender)
			return Row(chat_id=CHAT, sender_id=sender, id=uid, client=client)
		self.assertIs(await interaction_reply.process_interaction_reply(incoming(7, 1), ME), True)
		client.send_message.assert_not_awaited()
		self.assertIs(await interaction_reply.process_interaction_reply(incoming(OTHER, 2), ME), True)
		self.assertIs(jobs.process_for(ME, CHAT), state)
		self.assertIs(await interaction_reply.process_interaction_reply(incoming(OTHER, 3), ME), True)
		self.assertEqual([(call.args[1], call.kwargs['reply_to']) for call in client.send_message.await_args_list], [('<a>', 2), ('<b>', 3)])
		self.assertIsNone(jobs.process_for(ME, CHAT))
		self.assertIs(await interaction_reply.process_interaction_reply(incoming(OTHER, 4), ME), False)
		self.assertFalse(state.pending)

	async def test_stop_and_mention_commands(self):
		event = Row(chat_id=CHAT, delete=AsyncMock(), client='client', message=Row(reply_to_msg_id=4))
		self.assertIs(await stop_cmd.process_stop_command(event, ME, 'stop', 'other'), False)
		self.assertIs(await stop_cmd.process_stop_command(event, ME, 'stop', 'stop'), True)
		self.assertEqual(self.notices, [i18n.text(ME, 'tasks.none')])
		event.delete.assert_not_awaited()
		await jobs.start(ME, CHAT, 'send', asyncio.sleep(60))
		self.assertIs(await stop_cmd.process_stop_command(event, ME, 'stop', 'stop', 'kick'), True)
		self.assertTrue(jobs.is_running(ME, CHAT))
		event.delete.side_effect = OSError
		self.assertIs(await stop_cmd.process_stop_command(event, ME, 'stop', 'stop'), True)
		self.assertFalse(jobs.is_running(ME, CHAT))
		event.delete.assert_awaited_once_with()
		settings = await models.get_settings(ME)
		await models.add_list(ME, 'list', ['x'])
		await models.add_list(ME, 'empty', [])

		async def mention(text, active):
			with patch.object(mention_cmd, 'start_sending_task', AsyncMock()) as start:
				result = await mention_cmd.process_mention_command(event, ME, text.lower(), text, 'tag', dict(settings, active_list_id=active))
			return result, start
		for text, active, handled, started in (('other 5', 1, False, 0), ('tagged 5', 1, False, 0), ('tag', 1, True, 0), ('tag x', 1, True, 0),
				('tag 5', None, True, 0), ('tag 5', 2, True, 0), ('tag 5', 77, True, 0), ('tag 5 more', 1, True, 1)):
			result, start = await mention(text, active)
			self.assertEqual((result, start.await_count), (handled, started), (text, active))
		self.assertEqual(start.await_args.args, (event, 4, ME, dict(settings, active_list_id=1), ['x']))
		self.assertEqual(start.await_args.kwargs, dict(mention_id=5, fallback_mention_id=5))


class Monitoring(Actions):
	def incoming(self, account, **values):
		fields = dict(client=account, chat_id=CHAT, is_group=True, sender_id=OTHER, out=False, get_sender=AsyncMock(return_value=Row(first_name='Dana')),
			get_chat=AsyncMock(return_value=types.Channel(5, 'Team', None, None)), message=Row(id=8, message='hello', fwd_from=None))
		return Row(**fields | values)

	async def test_alert_needs_every_condition(self):
		client, bot = AsyncMock(), AsyncMock()
		client.get_messages.return_value = Row(id=8)
		await models.add_monitored_user(ME, OTHER, 'Dana')
		self.enterContext(patch.object(monitor_notices, 'notify_tasks', set()))
		with patch.multiple(sessions, bot_client=bot, clients={ME: client}):
			async def check(event, expected):
				bot.send_message.reset_mock()
				await monitor_notices.check_and_notify_monitored_message(event, ME)
				await asyncio.gather(*monitor_notices.notify_tasks)
				self.assertEqual(bot.send_message.await_count, expected)
			await check(self.incoming(client), 1)
			self.assertEqual(bot.send_message.await_args.args[1], i18n.text(ME, 'monitor.notification', user_name='Dana', chat_name='Team', message='hello'))
			for change in (dict(sender_id=None), dict(sender_id=7), dict(is_group=False), dict(out=True), dict(client=AsyncMock())):
				await check(self.incoming(client, **change), 0)
			jobs.blocked.add(ME)
			await check(self.incoming(client), 0)
			jobs.blocked.clear()
			with patch.object(sessions, 'bot_client', None):
				await check(self.incoming(client), 0)
			with patch.object(models, 'get_monitored_user', side_effect=OSError), self.assertLogs(level='WARNING'):
				await check(self.incoming(client), 0)
			with patch.object(monitor_notices, 'NOTIFY_LIMIT', 0), self.assertLogs(level='WARNING'):
				await check(self.incoming(client), 0)
			client.get_messages.side_effect = OSError
			with self.assertLogs(level='WARNING'):
				await check(self.incoming(client), 1)
			self.assertEqual(len(bot.send_message.await_args.kwargs['buttons'][0]), 1)

	async def test_names_are_refreshed_only_when_allowed(self):
		await models.add_monitored_user(ME, OTHER, 'Old')
		client = AsyncMock()
		client.get_entity.return_value = Row(first_name='', title='New')
		with patch.object(sessions, 'clients', {ME: client}):
			permissions.member_restricted.add((ME, 'monitor'))
			await monitor.check_names()
			client.get_entity.assert_not_awaited()
			permissions.member_restricted.clear()
			with patch.object(models, 'all_monitored_users', side_effect=OSError), self.assertLogs(level='WARNING'):
				await monitor.check_names()
			await monitor.check_names()
			self.assertEqual((await models.get_monitored_user(ME, OTHER))['target_name'], 'New')
			with patch.object(models, 'update_monitor_name') as write:
				await monitor.check_names()
				write.assert_not_called()
		with patch.object(sessions, 'clients', {}):
			await monitor.check_names()


class Routing(Actions):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(client_events, seen=client_events.OrderedDict(), albums={}))
		self.enterContext(patch.multiple(event_info, bot_id=77))
		client_events.refresh_hooks()

	def event(self, text='hi', **values):
		fields = dict(chat_id=CHAT, sender_id=ME, out=True, is_group=True, id=5, client='client', delete=AsyncMock(),
			message=Row(id=5, message=text, fwd_from=None, grouped_id=None, reply_to_msg_id=None))
		return Row(**fields | values)

	async def test_same_event_is_handled_once_and_memory_is_bounded(self):
		event = self.event()
		self.assertIs(client_events.duplicate(event, ME), False)
		self.assertIs(client_events.duplicate(event, ME), True)
		self.assertIs(client_events.duplicate(event, 3), False)
		self.assertIs(client_events.duplicate(self.event(message=Row(id=None)), ME), False)
		client_events.seen[ME, CHAT, 5] = time.monotonic() - 1
		self.assertIs(client_events.duplicate(event, ME), False)
		for uid in range(8300):
			client_events.duplicate(self.event(message=Row(id=uid + 10)), ME)
		self.assertEqual(len(client_events.seen), 8192)

	async def test_bot_chat_and_replaced_client_are_ignored(self):
		handled = AsyncMock()
		with patch.object(client_events, '_handle_message', handled), patch.object(sessions, 'clients', {ME: 'client'}):
			await client_events.user_message_handler(self.event(chat_id=77), ME)
			await client_events.user_message_handler(self.event(client='old'), ME)
			handled.assert_not_awaited()
			await client_events.user_message_handler(self.event(), ME)
			handled.assert_awaited_once()
			await models.update_settings(ME, interval_ms=500)
			jobs.blocked.add(ME)
			await client_events.user_message_handler(self.event(message=Row(id=9)), ME)
			handled.assert_awaited_once()
		self.assertFalse(jobs.handlers)

	async def test_deleted_reference_reaches_the_reply_store(self):
		with patch.object(reply_target, 'forget') as forget:
			await client_events.deleted_handler(Row(chat_id=CHAT, deleted_ids=[4]), ME)
		forget.assert_called_once_with(ME, CHAT, [4])

	async def test_upgrade_event_needs_the_official_action(self):
		def update(action, peer=types.PeerChat(7)):
			return Row(message=Row(action=action, peer_id=peer))
		with patch.object(mute, 'migrate_muted_chat', AsyncMock()) as move:
			for wrong in (update(types.MessageActionChatDeletePhoto()), update(types.MessageActionChatMigrateTo(None)),
					update(types.MessageActionChatMigrateTo(9), None), Row()):
				await client_events.migration_handler(wrong, ME)
			move.assert_not_awaited()
			await client_events.migration_handler(update(types.MessageActionChatMigrateTo(9)), ME)
			move.assert_awaited_once_with(ME, -7, mute.upgraded_chat_id(9))
			move.side_effect = OSError
			with self.assertLogs(level='WARNING'):
				await client_events.migration_handler(update(types.MessageActionChatMigrateTo(9)), ME)

	async def test_command_priority(self):
		cmds = await models.get_commands()
		calls = []

		def record(name, result=None):
			async def run(*args, **kwargs):
				calls.append(name)
				return result
			return run

		async def start(uid, chat, kind, work, feature=None):
			work.close()
			calls.append((kind, feature))
		with (patch.object(jobs, 'start', start), patch.object(stop_cmd, 'process_stop_command', AsyncMock(return_value=False)),
				patch.object(commands, 'process_delete_command', record('delete', False)),
				patch('handlers.user.delete.process_delete_command', record('delete', False))):
			for word, expected in (('start_keyword', ('prepare', None)), ('mention_keyword', ('prepare', 'mention')),
					('repeat_keyword', ('prepare', 'repeat')), ('kickall_keyword', ('kick', None))):
				calls.clear()
				await command_router.outgoing(self.event(cmds[word]), ME)
				self.assertEqual(calls, ['delete', expected], word)
			for text in ('', '   ', 'ordinary text'):
				calls.clear()
				await command_router.outgoing(self.event(text), ME)
				self.assertEqual(calls, ['delete'] if text.strip() else [])

	async def test_permission_withdrawn_while_preparing_sends_nothing(self):
		cmds = await models.get_commands()
		settings = await models.get_settings(ME)

		async def withdrawn(uid):
			permissions.member_restricted.add((ME, 'repeat'))
			return settings
		with patch('handlers.user.repeat_cmd.process_repeat_command', AsyncMock()) as repeat:
			with patch.object(models, 'get_settings', withdrawn):
				await command_router.prepare_send(self.event(), ME, 'repeat_keyword', cmds, 'repeat x', 'repeat x')
			with patch.object(models, 'get_settings', AsyncMock(return_value=None)):
				await command_router.prepare_send(self.event(), ME, 'repeat_keyword', cmds, 'repeat x', 'repeat x')
			repeat.assert_not_awaited()

	async def test_unsent_text_stays_literal_across_modes(self):
		self.assertEqual(list_items.parse_item(5), dict(type='text', content='5'))
