"""Offline group and messaging scenarios. No real participants or network."""

import asyncio
from collections import OrderedDict
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, Mock, patch, call

from telethon import types, errors
from database import models
from handlers.user import kick_all, sending_task, interaction_reply, mention_cmd, start_cmd, mute_incoming
from handlers.user.delete import engine, commands
from handlers.user.delete.progress import Progress
from managers import client_events as router, process_manager as jobs, session_manager, permissions
from tests.support import Case
from utils import localization as lang


class GroupActions(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.client = AsyncMock()
		self.client.get_me.return_value = Row(id=2)
		self.client.get_permissions.return_value = Row(is_creator=True)
		self.chat = types.Channel(42, 'Team', types.ChatPhotoEmpty(), None, megagroup=True)
		self.event = Row(
			client=self.client, chat_id=-1000000000042, get_chat=AsyncMock(return_value=self.chat)
		)
		self.status = AsyncMock()
		self.notify = self.enterContext(patch.object(kick_all, 'send_notification', return_value=self.status))
		self.clock = self.enterContext(
			patch.object(
				kick_all,
				'asyncio',
				Row(
					sleep=AsyncMock(),
					CancelledError=asyncio.CancelledError,
					current_task=asyncio.current_task,
				),
			)
		)
		self.client.iter_participants = Mock()
		self.people(4)

	def people(self, count):
		async def people():
			for uid in range(1, count + 1):
				yield Row(id=uid, bot=uid == 1)

		self.client.iter_participants.return_value = people()

	async def test_progress_and_protected_accounts(self):
		self.people(13)
		self.client.kick_participant.side_effect = [errors.UserAdminInvalidError(None)] + [None] * 10
		await kick_all.handle_kickall(self.event, 2)
		self.assertEqual(
			[c.args[1] for c in self.client.kick_participant.await_args_list], list(range(3, 14))
		)
		self.assertEqual(self.status.edit.await_count, 2)
		self.assertEqual(
			self.status.edit.await_args.args[0],
			lang.text(2, 'kickall.done', chat='Team', kicked=10, skipped=3, before='?', after='?'),
		)

	async def test_delay_and_failed_retry_counted_once(self):
		self.client.kick_participant.side_effect = [
			errors.FloodWaitError(None, capture=3),
			None,
			errors.FloodWaitError(None, capture=1),
			OSError(),
		]
		await kick_all.handle_kickall(self.event, 2)
		self.assertEqual(self.clock.sleep.await_args_list, [call(4), call(2)])
		self.assertEqual([c.args[1] for c in self.client.kick_participant.await_args_list], [3, 3, 4, 4])
		self.assertEqual(
			self.status.edit.await_args.args[0],
			lang.text(2, 'kickall.done', chat='Team', kicked=1, skipped=3, before='?', after='?'),
		)

	async def test_oversize_item_is_skipped_in_every_send_mode(self):
		# R12: العنصر الزائد عن 2500 يُتخطى في الإرسال التفاعلي ورد الكتم بلا قصّ ولا حذف، والتالي يبقى أهلاً.
		from collections import deque
		from handlers.user import sending_task
		queue = deque(["a" * 2600, "ok"])
		with patch.object(sending_task, "send_item", AsyncMock()) as send:
			self.assertFalse(await sending_task.send_from(queue, self.client, 7))
			self.assertEqual(list(queue), ["ok"])
			self.assertTrue(await sending_task.send_from(queue, self.client, 7))
			send.assert_awaited_once()
		self.assertEqual(send.await_args.args[2], "ok")
	async def test_failed_final_count_is_not_reported_as_measured(self):
		# R16: تعذّر القياس بعد التنفيذ لا يُعرض كأنه قياس جديد بالعدد الأول.
		self.client.get_entity.side_effect = [Row(participants_count=12), OSError()]
		await kick_all.handle_kickall(self.event, 2)
		self.assertEqual(
			self.status.edit.await_args.args[0],
			lang.text(2, "kickall.done", chat="Team", kicked=2, skipped=2, before=12, after="?"),
		)
	async def test_lost_permission_and_uneditable_panel(self):
		self.status.edit.side_effect = OSError
		self.client.kick_participant.side_effect = errors.ChatAdminRequiredError(None)
		await kick_all.handle_kickall(self.event, 2)
		self.client.kick_participant.assert_awaited_once()
		self.assertEqual(self.notify.await_args.args[1], lang.text(2, 'kickall.stopped_report', chat='Team', kicked=0, total='?'))

	async def test_retry_permission_loss_stops_with_count(self):
		# البند 145: فقدان الصلاحية في الإعادة يوقف العملية بسبب واضح ولا يُحتسب تخطياً.
		self.people(5)
		self.client.kick_participant.side_effect = [errors.FloodWaitError(None, capture=2), None, errors.ChatAdminRequiredError(None)]
		calls = []
		async def perms(*args):
			calls.append(1)
			return Row(is_creator=len(calls) < 3)
		self.client.get_permissions.side_effect = perms
		await kick_all.handle_kickall(self.event, 2)
		self.assertEqual(self.clock.sleep.await_args_list, [call(3)])
		self.assertEqual(
			self.status.edit.await_args.args[0],
			lang.text(2, 'kickall.stopped_report', chat='Team', kicked=1, total='?'),
		)

	async def test_unavailable_permissions_and_private_chat(self):
		for problem in (errors.ChatAdminRequiredError(None), OSError()):
			self.client.get_permissions.side_effect = problem
			await kick_all.handle_kickall(self.event, 2)
			self.assertEqual(self.notify.await_args.args[1], lang.text(2, 'kickall.no_permission'))
		self.event.get_chat.return_value = types.User(7)
		await kick_all.handle_kickall(self.event, 2)
		self.client.iter_participants.assert_not_called()
		self.assertEqual(self.notify.await_count, 2)

	async def test_stop_by_user_and_owner(self):
		for quiet in (False, True):
			self.people(5)
			self.status.reset_mock()
			self.client.kick_participant.side_effect = asyncio.CancelledError
			task = asyncio.create_task(kick_all.handle_kickall(self.event, 2))
			if quiet:
				jobs.silent.add(task)
			with self.assertRaises(asyncio.CancelledError):
				await task
			if quiet:
				self.status.delete.assert_awaited_once()
				self.status.edit.assert_not_awaited()
			else:
				self.assertIn('Team', self.status.edit.await_args.args[0])
				self.status.delete.assert_not_awaited()

	async def test_participant_list_error(self):
		self.client.iter_participants.side_effect = OSError('private detail')
		await kick_all.handle_kickall(self.event, 2)
		self.assertNotIn('private detail', self.status.edit.await_args.args[0])
		self.client.kick_participant.assert_not_awaited()

	async def test_delete_failure_accounting(self):
		for exc, reason, attempts in [
			(errors.ChatAdminRequiredError(None), 'delete.lost', 1),
			(errors.FloodWaitError(None, capture=2), 'delete.limit', 2),
		]:
			progress = Progress('Team', 42)
			self.client.delete_messages.reset_mock()
			self.client.delete_messages.side_effect = exc
			with patch.object(engine, 'asyncio', Row(sleep=AsyncMock())):
				ok = await engine.send_batch(
					self.client, self.chat, 42, [(None, [7])], (0, set(), set()), progress, False
				)
			self.assertFalse(ok)
			self.assertEqual(progress.reason, reason)
			self.assertEqual(progress.unknown, 0)
			self.assertEqual(self.client.delete_messages.await_count, attempts)
		self.client.delete_messages.reset_mock()
		progress = Progress('Team', 42)
		self.assertTrue(
			await engine.send_batch(
				self.client, self.chat, 42, [(9, [7, 8])], (0, {8}, set()), progress, False
			)
		)
		self.assertEqual(progress.excluded, 1)
		self.client.delete_messages.assert_not_awaited()


class Messaging(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(chdir(self.root))
		self.client = AsyncMock()
		self.client.get_entity.return_value = Row(first_name='Sam')
		self.enterContext(patch.object(session_manager, 'clients', {2: self.client}))
		self.enterContext(patch.object(permissions, 'restricted', set()))
		self.enterContext(patch.object(permissions, 'member_restricted', set()))
		self.enterContext(patch.object(router, 'seen', OrderedDict()))
		self.enterContext(patch.object(router, 'bot_id', None))
		self.enterContext(patch.object(mute_incoming, 'queues', {}))
		await models.add_list(2, 'notes', ['hello', 'world'])
		await models.update_settings(2, active_list_id=1, reply_status='interaction', interval_ms=100)
		self.settings = await models.get_settings(2)
		self.mid = 0

	def event(self, text, out=True, reply=None):
		self.mid += 1
		message = Row(
			id=self.mid,
			message=text,
			reply_to_msg_id=reply,
			fwd_from=None,
			chat_id=7,
			sender_id=2 if out else 9,
			out=out,
		)
		return Row(
			message=message,
			id=self.mid,
			client=self.client,
			chat_id=7,
			chat=Row(title='team'),
			sender_id=message.sender_id,
			out=out,
			is_group=True,
			delete=AsyncMock(),
			get_reply_message=AsyncMock(return_value=Row(sender_id=9, sender=Row(first_name='Sam'))),
		)

	async def route(self, text, out=True, reply=None):
		event = self.event(text, out, reply)
		await router.user_message_handler(event, 2)
		if jobs.kinds.get((2, 7)) == 'prepare':
			await jobs.active_processes[2][7]
		return event

	async def test_continuous_defaults_to_one_cycle(self):
		await models.update_settings(2, reply_status='continuous')
		await self.route('start')
		await asyncio.wait_for(jobs.process_for(2, 7), 2)
		self.assertEqual([c.args[1] for c in self.client.send_message.await_args_list], ['hello', 'world'])

	async def test_repeat_rechecks_at_boundary_and_applies_edits(self):
		await models.update_settings(2, reply_status='continuous')
		seen = []
		async def capture(chat, text, **kwargs):
			seen.append(text)
			if len(seen) == 1:
				await models.update_list(1, 2, 'new', ['next','last'])
				await models.update_settings(2, repeat_list=True)
			if len(seen) == 3:
				permissions.member_restricted.add((2, 'repeat_list'))
		self.client.send_message.side_effect = capture
		with patch.object(models, 'get_list', wraps=models.get_list) as fetch:
			await self.route('start')
			await asyncio.wait_for(jobs.process_for(2, 7), 2)
		self.assertEqual(fetch.await_count, 2)
		self.assertEqual(seen, ['hello','world','next','last'])
		self.assertTrue((await models.get_settings(2))['repeat_list'])

	async def test_mention_repeats_until_central_denial(self):
		await models.update_settings(2, repeat_list=True)
		async def capture(*args, **kwargs):
			if self.client.send_message.await_count == 3:
				permissions.restricted.add('repeat_list')
		self.client.send_message.side_effect = capture
		with patch.object(models, 'get_list', wraps=models.get_list) as fetch:
			await mention_cmd.process_mention_command(self.event('m 9'), 2, 'm 9', 'm 9', 'm', self.settings)
			await asyncio.wait_for(jobs.process_for(2, 7), 2)
			fetch.assert_awaited_once()
		self.assertEqual([c.args[1] for c in self.client.send_message.await_args_list],
			['Sam hello','Sam world','Sam hello','Sam world'])

	async def test_interaction_cycle_waits_for_each_incoming_message(self):
		await models.update_settings(2, repeat_list=True)
		await self.route('start')
		for i in range(4):
			if i == 3:
				await models.update_settings(2, repeat_list=False)
			await self.route('in', False)
			self.assertEqual(self.client.send_message.await_count, i + 1)
		self.assertFalse(jobs.is_running(2, 7))

	async def test_interaction_does_not_start_a_revoked_cycle_while_idle(self):
		await models.update_settings(2, repeat_list=True)
		await self.route('start')
		await self.route('first', False)
		await self.route('last', False)
		self.assertTrue(jobs.is_running(2, 7))
		permissions.restricted.add('repeat_list')
		await self.route('after revocation', False)
		self.assertEqual(self.client.send_message.await_count, 2)
		self.assertFalse(jobs.is_running(2, 7))

	async def test_ready_list_edits_between_interactions_and_deletion(self):
		await models.add_list(1, 'shared', ['original'], is_ready=True)
		await models.update_settings(2, active_list_id=2, repeat_list=True)
		await self.route('start')
		await self.route('one', False)
		await models.update_list(2, 1, 'shared', ['replacement'])
		await self.route('two', False)
		await models.remove_list(2, 1)
		await self.route('three', False)
		self.assertEqual([c.args[1] for c in self.client.send_message.await_args_list],
			['original', 'replacement'])
		self.assertFalse(jobs.is_running(2,7))

	async def test_ready_permission_blocks_new_cycle(self):
		await models.add_list(1, 'shared', ['only'], is_ready=True)
		await models.update_settings(2, active_list_id=2, repeat_list=True)
		await self.route('start')
		await self.route('one', False)
		permissions.member_restricted.add((2, 'ready'))
		await self.route('two', False)
		self.client.send_message.assert_awaited_once()
		self.assertFalse(jobs.is_running(2,7))

	async def test_mute_does_not_start_a_disabled_cycle_while_idle(self):
		await models.add_muted_user(2, 7, 'chat', 9, 'user')
		await models.update_settings(2, mute_reply=True, repeat_list=True)
		for _ in range(2):
			await mute_incoming.process_mute_incoming(self.event('in', False), 2)
		await models.update_settings(2, repeat_list=False)
		event = self.event('next', False)
		await mute_incoming.process_mute_incoming(event, 2)
		event.delete.assert_awaited_once()
		self.assertEqual(self.client.send_message.await_count, 2)
		self.assertFalse(mute_incoming.queues[2,7,1,9].source)

	async def test_shuffle_does_not_repeat_last_when_alternative_exists(self):
		await models.update_settings(2, repeat_list=True, random_send=True)
		def shuffle(items):
			if items[0] == 'a':
				items.reverse()
		cycle = sending_task.ListCycle(['a','b'], list_id=1)
		cycle.clear()
		cycle.last = 'b'
		with patch.object(sending_task.random, 'shuffle', shuffle):
			self.assertTrue(await cycle.advance(2, self.client))
		self.assertEqual(list(cycle), ['a','b'])
		self.assertEqual(cycle.source, ('a','b'))

	async def test_muted_people_progress_and_finish_independently(self):
		await models.update_settings(2, mute_reply=True)
		for uid in (8,9):
			await models.add_muted_user(2, 7, 'chat', uid, 'user')
		async def incoming(uid):
			event = self.event('in', False)
			event.sender_id = uid
			self.assertTrue(await mute_incoming.process_mute_incoming(event, 2))
			event.delete.assert_awaited_once()
		for uid in (8,9,8,8,9,9):
			await incoming(uid)
		self.assertEqual([c.args[1] for c in self.client.send_message.await_args_list],
			['Sam hello','Sam hello','Sam world','Sam world'])
		self.assertFalse(mute_incoming.queues[2,7,1,8].source)
		await mute_incoming.unmuted(2,7,8)
		await models.update_settings(2, repeat_list=True)
		await incoming(9)
		for _ in range(3):
			await incoming(8)
		self.assertEqual(self.client.send_message.await_count, 7)
		self.assertEqual(self.client.send_message.await_args.args[1], 'Sam hello')

	async def test_reply_sequence_and_stop(self):
		await self.route('start_【/】')
		await self.route('first', False)
		self.assertEqual(self.client.send_message.await_args.args, (7, '【hello】'))
		await self.route('stop')
		await self.route('next', False)
		self.client.send_message.assert_awaited_once()
		self.assertFalse(jobs.is_running(2, 7))

	async def test_prefix_suffix_and_random_order(self):
		for cmd, expected in [
			('start_ note', 'note world'),
			('start/!', 'world!'),
			('start/ok ', 'world ok'),
		]:
			with patch('random.shuffle', side_effect=lambda items: items.reverse()):
				await start_cmd.process_start_command(
					self.event(cmd),
					2,
					cmd.strip(),
					cmd,
					'start',
					'_',
					'/',
					dict(self.settings, random_send=True),
				)
			await interaction_reply.process_interaction_reply(self.event('hello', False), 2)
			self.assertEqual(self.client.send_message.await_args.args[1], expected)
			await jobs.stop(2)

	async def test_symbol_edges(self):
		from managers import keywords
		# البنود 103 و104 و148: الرابط والهروب والتداخل وحالة الأحرف.
		self.assertEqual(keywords.find_symbol(' https://example.org', '/'), -1)
		self.assertEqual(keywords.find_symbol('a//b/c', '/'), 4)
		self.assertTrue(keywords.overlap(dict(prefix_symbol='__', suffix_symbol='_')))
		self.assertFalse(keywords.overlap(dict(prefix_symbol='_', suffix_symbol='/')))
		for cmd, start, prefix, suffix, expected in [
			('start__abc', 'start', '__', '_', 'abchello'),
			('startX【Y】', 'start', 'X', 'Y', '【hello】'),
			('start_ https://example.org', 'start', '_', '/', 'https://example.org hello'),
			('start_//', 'start', '_', '/', '/hello'),
		]:
			await start_cmd.process_start_command(
				self.event(cmd), 2, cmd.lower(), cmd, start, prefix, suffix, dict(self.settings)
			)
			await interaction_reply.process_interaction_reply(self.event('hello', False), 2)
			self.assertEqual(self.client.send_message.await_args.args[1], expected)
			await jobs.stop(2)
			self.client.send_message.reset_mock()

	async def test_mute_and_unmute_from_commands(self):
		await self.route('mute', reply=23)
		self.assertTrue(await models.is_user_muted(2, 7, 9))
		await models.update_settings(2, mute_reply=1, random_send=1)
		e = await self.route('ordinary', False)
		e.delete.assert_awaited_once()
		self.client.send_message.assert_awaited_once()
		await self.route('unmute', reply=23)
		self.assertFalse(await models.is_user_muted(2, 7, 9))
		e = await self.route('ordinary', False)
		e.delete.assert_not_awaited()

	async def test_mention_validation_and_delivery(self):
		for cmd in ('منشن', 'منشن bad', 'منشن -1'):
			await self.route(cmd)
			self.assertFalse(jobs.is_running(2, 7))
		self.client.send_message.assert_not_awaited()
		# البند 101: تعذّر التحقق لا يُرسل الرقم مكان الاسم، بل رسالة للمالك بلا أي منشن.
		self.client.get_entity.side_effect = ValueError
		from utils import ui
		with patch.object(ui, 'send_notification', AsyncMock()) as notify:
			await self.route('منشن 91')
			await jobs.active_processes[2][7]
		self.client.send_message.assert_not_awaited()
		notify.assert_awaited_once()
		self.assertEqual(notify.await_args.args[1], lang.text(2, 'mention.private'))
		self.assertFalse(
			await mention_cmd.process_mention_command(
				self.event('other'), 2, 'other', 'other', 'منشن', self.settings
			)
		)

	async def test_unavailable_lists(self):
		for items in ([], [dict(type='voice', file_path='data/media/2/absent')]):
			await models.update_list(1, 2, 'notes', items)
			await self.route('start')
			await self.route('incoming', False)
			self.assertFalse(jobs.is_running(2, 7))
			await self.route('منشن 91')
			if jobs.is_running(2, 7):
				await jobs.active_processes[2][7]
		await models.remove_list(1, 2)
		await self.route('منشن 91')
		self.client.send_message.assert_not_awaited()
		self.client.send_file.assert_not_awaited()

	async def test_media_caption_voice_and_sticker(self):
		path = Path('data/media/2/fixture.jpg')
		path.parent.mkdir(parents=True)
		path.write_bytes(b'fixture')
		for kind in ('media', 'voice', 'sticker'):
			await sending_task.send_item(
				self.client, 7, dict(type=kind, file_path=str(path), caption='a__b__c'), '<', '>', 11
			)
			self.client.send_file.assert_awaited_once()
			args = self.client.send_file.await_args
			self.client.send_file.reset_mock()
			self.assertEqual(args.kwargs['reply_to'], 11)
			self.assertEqual(args.args[1], str(path.resolve()))
			if kind == 'sticker':
				self.assertIsInstance(args.kwargs['attributes'][0], types.DocumentAttributeSticker)
			else:
				self.assertEqual(args.kwargs['caption'], '<a__b__c>')
				self.assertIsNone(args.kwargs['parse_mode'])
				self.assertEqual(bool(args.kwargs.get('voice_note')), kind == 'voice')
		self.assertFalse(sending_task.available(dict(type='media', file_path='../other')))

	async def test_exclusion_toggle_from_reply(self):
		self.client.get_messages.return_value = Row(id=20, chat_id=7, grouped_id=None)
		for expected in (1, 0):
			e = await self.route('delexclude', reply=20)
			e.delete.assert_awaited_once()
			from database import db

			self.assertEqual(len(await db.fetchall('SELECT * FROM excluded_messages')), expected)
		self.assertFalse(await commands.process_delete_command(self.event('delete'), 2, {}, False))
		self.assertFalse(await commands.process_delete_command(self.event('  '), 2, {}, True))

	async def test_disconnected_session_ignored(self):
		with patch.object(session_manager, 'clients', {}):
			await self.route('start')
		self.assertFalse(jobs.is_running(2, 7))
		event = self.event('kickall')
		event.delete.side_effect = OSError
		event.get_chat = AsyncMock(return_value=types.User(7))
		await router.user_message_handler(event, 2)
		await jobs.active_processes[2][7]
		event.get_chat.assert_awaited_once()
		self.client.kick_participant.assert_not_awaited()
