import asyncio
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, Mock, call, patch
from telethon import errors, types
from database import db, models, exclusions
from handlers.user import stop_cmd
from handlers.user.delete import checks, engine, tasks
from handlers.user.delete import exclusions as toggles
from handlers.user.delete.progress import Progress
from managers import process_manager as manager
from tests.support import Case
from tests.test_operations import History

class Deletion(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.client = History(110, (105, 106, 107))
		self.event = Record(chat_id=10, client=self.client, delete=AsyncMock())
		self.notice = AsyncMock()
		for module in (toggles, engine, tasks, manager, stop_cmd):
			self.enterContext(patch.object(module, 'send_notification', self.notice))

	def forum(self):
		chat = types.Channel(10, 'forum', types.ChatPhotoEmpty(), None, megagroup=True, forum=True, access_hash=1)
		root = Record(reply_to_msg_id=100, reply_to_top_id=100, forum_topic=True)
		other = Record(reply_to_msg_id=200, reply_to_top_id=200, forum_topic=True)
		for mid in (101, 102, 103):
			self.client.data[mid].reply_to = root
		self.client.data[104].reply_to = other
		self.client.data[105].reply_to = root
		return chat

	async def test_cancelled_settle_still_detaches_listener(self):
		# R02: إلغاء الانتظار أثناء التسوية لا يترك مستمعاً معلّقاً.
		from handlers.user.delete import engine as delete_engine
		client = Mock()
		client.add_event_handler = Mock()
		client.remove_event_handler = Mock()
		client.get_me = AsyncMock(return_value=Record(id=1))
		client.get_messages = AsyncMock(return_value=[])
		client.delete_messages = AsyncMock()
		progress = Progress('room', 10)
		progress.begin([1])
		async def slow(messages, count):
			yield [(None, [1])]
		async def hanging(*args, **kwargs):
			await asyncio.sleep(30)
		with patch.object(progress, 'settle', hanging), patch.object(delete_engine, 'send_batch', AsyncMock(return_value=True)):
			task = asyncio.create_task(delete_engine.execute_delete_units(client, object(), 10, 1, progress, slow([], None), None, False))
			await asyncio.sleep(0.05)
			task.cancel()
			with self.assertRaises(asyncio.CancelledError):
				await task
		client.remove_event_handler.assert_called_once()
		self.assertEqual(client.add_event_handler.call_count, 1)

	async def test_verified_album_start_and_mismatched_replacement(self):
		from handlers.user.delete import commands
		event = Record(chat_id=10, client=self.client, delete=AsyncMock(),
			message=Record(id=120, message='delstart', reply_to_msg_id=106),
			get_reply_message=AsyncMock(return_value=self.client.data[106]))
		key = (2,10)
		self.addCleanup(commands.forget, key)
		await commands.process_delete_command(event, 2, {}, True)
		self.assertEqual(commands.range_targets[key]['bounds'], [105,107])
		with patch.object(commands, 'handle_delete_range', AsyncMock()) as run:
			event.message = Record(id=122, message='delend', reply_to_msg_id=None)
			await commands.process_delete_command(event, 2, {}, True)
			await manager.active_processes[key[0]][key[1]]
			run.assert_awaited_once_with(event, 2, 105, 122, cmd_msg_id=122, target_id=2)
		event.message = Record(id=123, message='delstart', reply_to_msg_id=106)
		for reply in (Record(id=106,chat_id=11), Record(id=109), Record(id=106,grouped_id=88)):
			commands.remember(key, 10)
			event.get_reply_message.return_value = reply
			await commands.process_delete_command(event, 2, {}, True)
			self.assertNotIn(key, commands.range_starts)
		with patch.object(self.client, 'get_messages', AsyncMock(side_effect=ValueError)):
			event.get_reply_message.return_value = self.client.data[106]
			self.assertIs(await commands.reply_sender(event, []), commands.UNRESOLVED)

	async def test_album_is_one_history_unit_and_sender_filter_is_local(self):
		client = History(3, (1, 2, 3))
		self.assertEqual(await tasks.history_state(client, 10, 1), 'covers')
		self.assertEqual([m.id async for m in tasks.messages_in_range(client, 10, 0, 4, None, False, from_user=2)], [2])
		with patch('managers.permissions.require', AsyncMock(return_value=False)) as require:
			await tasks.run_delete(Record(chat_id=10, client=client, delete=AsyncMock()), 2, 1, 4)
			require.assert_awaited_once_with(2, 'delete_all')
			self.assertFalse(client.sent)

	async def test_mixed_batch_records_one_exclusion(self):
		progress = Progress('demo', 10)
		with patch.object(engine, 'has_delete_permission', AsyncMock(return_value=True)):
			await engine.send_batch(self.client, None, 10, [(None,[1]),(71,[2,3]),(None,[4])],
				(None,{2},set()),progress,False)
		self.assertEqual(self.client.targets(), [1,4])
		self.assertEqual(progress.excluded, 1)

	async def test_unknown_history_needs_delete_all(self):
		# R01: قراءة سجل فاشلة مع رقم كبير وصلاحية عدد فقط لا تحذف شيئاً.
		from handlers.user.delete import tasks as delete_tasks
		self.assertEqual(await delete_tasks.history_state(self.client, 10, 5), 'smaller')
		self.assertEqual(await delete_tasks.history_state(self.client, 10, 999), 'covers')
		client = Mock()
		client.get_messages = AsyncMock(side_effect=OSError('history'))
		self.assertEqual(await delete_tasks.history_state(client, 10, 999), 'unknown')

	async def test_cross_topic_pair_is_refused(self):
		# R01: علامة بداية في موضوع وعلامة نهاية في موضوع آخر لا تُنفَّذ.
		from handlers.user.delete import commands as delete_commands
		key = (1, 10)
		root = Record(reply_to_msg_id=100, reply_to_top_id=100, forum_topic=True)
		other = Record(reply_to_msg_id=200, reply_to_top_id=200, forum_topic=True)
		start = Record(chat_id=10, delete=AsyncMock(),
			message=Record(id=101, message='delstart', reply_to=root, reply_to_msg_id=100),
			get_reply_message=AsyncMock())
		self.assertTrue(await delete_commands.process_delete_command(start, 1, {}, True))
		self.assertIn(key, delete_commands.range_starts)
		end = Record(chat_id=10, delete=AsyncMock(),
			message=Record(id=201, message='delend', reply_to=other, reply_to_msg_id=200),
			get_reply_message=AsyncMock())
		with patch.object(manager, 'start', AsyncMock(return_value=True)) as schedule:
			self.assertTrue(await delete_commands.process_delete_command(end, 1, {}, True))
		schedule.assert_not_awaited()
		self.assertNotIn(key, delete_commands.range_starts)

	async def test_failed_start_clears_previous_start(self):
		# R01: علامة بداية جديدة فاشلة تُلغي القديمة، فلا يبقى نطاق قديم متاحاً بالخطأ.
		from handlers.user.delete import commands as delete_commands
		key = (1, 10)
		start = Record(chat_id=10, delete=AsyncMock(),
			message=Record(id=20, message='delstart', reply_to=None, reply_to_msg_id=None),
			get_reply_message=AsyncMock(return_value=Record(sender_id=5)))
		self.assertTrue(await delete_commands.process_delete_command(start, 1, {}, True))
		self.assertIn(key, delete_commands.range_starts)
		failing = Record(chat_id=10, delete=AsyncMock(),
			message=Record(id=22, message='delstart', reply_to=Record(reply_to_msg_id=21), reply_to_msg_id=21),
			get_reply_message=AsyncMock(side_effect=asyncio.TimeoutError()))
		self.assertTrue(await delete_commands.process_delete_command(failing, 1, {}, True))
		self.assertNotIn(key, delete_commands.range_starts)

	async def test_reply_lookup_timeout_blocks_any_deletion(self):
		# R01: ردّ لم يُحلّ صاحبه (مهلة) لا يتحول إلى حذف نطاق لكل المرسلين.
		from handlers.user.delete import commands as delete_commands
		client = self.client
		client.get_reply_message = AsyncMock(side_effect=asyncio.TimeoutError())
		event = Record(chat_id=10, client=client, delete=AsyncMock(),
			message=Record(id=15, message='delete', reply_to=Record(reply_to_msg_id=12), reply_to_msg_id=12),
			get_reply_message=AsyncMock(side_effect=asyncio.TimeoutError()))
		with patch.object(manager, 'start', AsyncMock(return_value=True)) as start:
			self.assertTrue(await delete_commands.process_delete_command(event, 1, {}, True))
		start.assert_not_awaited()
		self.assertEqual(client.targets(), [])
		self.assertEqual(client.sent, [])

	async def test_topic_reference_is_not_a_reply(self):
		from handlers.user.delete import commands as delete_commands
		header = Record(reply_to_msg_id=100, reply_to_top_id=100, forum_topic=True)
		event = Record(message=Record(id=105, reply_to=header, reply_to_msg_id=100))
		self.assertIsNone(delete_commands.reply_target(event))
		self.assertEqual(delete_commands.classify('delete', ('delete', 'delstart', 'delend', 'delme', 'delexclude'), delete_commands.reply_target(event)), 'delete_all')
		person = Record(reply_to_msg_id=77, reply_to_top_id=100, forum_topic=True)
		reply = Record(message=Record(id=105, reply_to=person, reply_to_msg_id=77))
		self.assertEqual(delete_commands.reply_target(reply), 77)

	async def test_topic_scope_bounds_delete(self):
		chat = self.forum()
		self.event.message = self.client.data[105]
		with patch.object(tasks, 'get_chat_info', AsyncMock(return_value=(chat, 'forum'))), patch.object(tasks, 'has_delete_permission', AsyncMock(return_value=True)), patch.object(engine, 'has_delete_permission', AsyncMock(return_value=True)):
			await tasks.run_delete(self.event, 1, None, 105)
		self.assertEqual(sorted(self.client.targets()), [101, 102, 103])

	async def test_unknown_topic_stops(self):
		chat = self.forum()
		self.event.message = Record(id=105, reply_to=None, reply_to_msg_id=None)
		with patch.object(tasks, 'get_chat_info', AsyncMock(return_value=(chat, 'forum'))), patch.object(tasks, 'has_delete_permission', AsyncMock(return_value=True)), patch.object(engine, 'has_delete_permission', AsyncMock(return_value=True)):
			await tasks.run_delete(self.event, 1, None, 105)
		self.assertEqual(self.client.sent, [])
		self.assertEqual(self.notice.await_args.args[1], 'تعذّر تحديد موضوع المحادثة، فأُوقف الحذف دون تغيير شيء.')

	def group(self):
		return types.Channel(10, 'group', types.ChatPhotoEmpty(), None, megagroup=True, access_hash=1)

	async def test_count_covering_history_needs_full_permission(self):
		chat = self.group()
		self.event.message = self.client.data[105]
		with patch.object(tasks, 'get_chat_info', AsyncMock(return_value=(chat, 'group'))), patch.object(tasks, 'has_delete_permission', AsyncMock(return_value=True)), patch.object(engine, 'has_delete_permission', AsyncMock(return_value=True)), patch('managers.permissions.require', AsyncMock(return_value=False)) as require:
			await tasks.run_delete(self.event, 1, 999, 105)
		require.assert_awaited_once_with(1, 'delete_all')
		self.assertEqual(self.client.sent, [])

	async def test_count_starts_from_reply(self):
		# قرار المالك 31 ديسمبر 2026: الرسالة المردود عليها تُحذف أيضاً، فيبدأ العدّ منها.
		self.event.message = self.client.data[105]
		await tasks.run_delete(self.event, 1, 2, 105, start=104)
		self.assertEqual(self.client.targets(), [104, 103])

	async def test_replied_message_is_deleted_too(self):
		# قرار المالك 31 ديسمبر 2026: الرد على 104 بأمر delete يحذف 104 وما قبلها.
		self.event.message = self.client.data[105]
		await tasks.run_delete(self.event, 1, None, 105, edges=(104, 105))
		targets = self.client.targets()
		self.assertIn(104, targets)
		self.assertNotIn(105, targets)

	async def test_own_with_reply_is_bounded(self):
		self.event.message = self.client.data[105]
		await tasks.run_delete(self.event, 1, None, 105, own=True, start=104)
		targets = self.client.targets()
		self.assertTrue(targets)
		self.assertLess(max(targets), 104)
		self.assertTrue(all(i % 2 for i in targets))

	async def test_own_without_reply_unchanged(self):
		self.event.message = self.client.data[105]
		await tasks.run_delete(self.event, 1, None, 105, own=True)
		self.assertEqual(max(self.client.targets()), 103)

	async def test_missing_album_edge_does_not_expand(self):
		self.event.message = self.client.data[105]
		del self.client.data[106]
		await tasks.run_delete(self.event, 1, None, 105, edges=(106, 108))
		targets = self.client.targets()
		self.assertTrue(targets)
		self.assertNotIn(105, targets)
		self.assertGreaterEqual(min(targets), 106)
		self.assertLessEqual(max(targets), 108)

	async def test_forbidden_is_refusal(self):
		from handlers.user.delete.progress import Progress
		progress = Progress('Team', 42)
		self.client.delete_messages = AsyncMock(side_effect=errors.MessageDeleteForbiddenError(None))
		with patch.object(engine, 'has_delete_permission', AsyncMock(return_value=True)):
			ok = await engine.send_batch(self.client, types.Chat(42,'Team',types.ChatPhotoEmpty(),2,None,1), 42, [(None, [7])], (0, set(), set()), progress, False)
		self.assertFalse(ok)
		self.assertEqual(progress.reason, 'delete.refused')
		self.assertIn('رفض تيليجرام', progress.summary(user_id=1))

	async def test_late_confirmation_counted(self):
		from handlers.user.delete.progress import Progress
		progress = Progress('Team', 42)
		progress.begin([7], {7: ('m', 7)})
		async def late():
			await asyncio.sleep(0.05)
			await progress.update(Record(chat_id=42, deleted_ids=[7]))
		task = asyncio.create_task(late())
		await progress.settle(seconds=1)
		await task
		self.assertEqual(progress.deleted, 1)
		self.assertEqual(progress.unknown, 0)

	async def test_own_uses_server_filter(self):
		chat = types.Channel(10, 'group', types.ChatPhotoEmpty(), None, megagroup=True, access_hash=1)
		self.event.message = self.client.data[105]
		with patch.object(tasks, 'get_chat_info', AsyncMock(return_value=(chat, 'group'))), patch.object(tasks, 'has_delete_permission', AsyncMock(return_value=True)), patch.object(engine, 'has_delete_permission', AsyncMock(return_value=True)):
			await tasks.run_delete(self.event, 1, None, 105, own=True)
		self.assertEqual(self.client.options.get('from_user'), 'me')

	async def test_album_retry(self):
		read = self.client.get_messages
		self.client.get_messages = AsyncMock(side_effect=[TimeoutError, await read(10,106), OSError, list(self.client.data.values())])
		with patch.object(asyncio,'sleep',AsyncMock()) as sleep:
			await toggles.handle_toggle_exclude(self.event, 1, 106)
		self.assertEqual(sleep.await_args_list, [call(.2), call(.2)])
		async with exclusions.shared(10) as entry:
			self.assertEqual(entry[2], {71})
			self.assertEqual(entry[1], {105,106,107})

	async def test_no_partial(self):
		await models.toggle_excluded_messages(10, [6])
		for failure, attempts in [(TimeoutError,4), (ValueError,1), (None,1)]:
			self.client.get_messages = AsyncMock(side_effect=failure, return_value=None)
			with patch.object(asyncio, 'sleep', AsyncMock()):
				await toggles.handle_toggle_exclude(self.event, 2, 6)
			self.assertEqual(self.client.get_messages.await_count, attempts)
			self.assertEqual(self.notice.await_args.args[1], 'تعذّر تحديد الرسالة أو الألبوم، حاول مرة أخرى.')
		async with exclusions.shared(10) as entry:
			self.assertEqual(entry[1], {6})

	async def test_album_incomplete(self):
		self.client.get_messages = AsyncMock(side_effect=[self.client.data[106], []])
		await toggles.handle_toggle_exclude(self.event, 1, 106)
		self.assertFalse(await db.fetchall('SELECT * FROM excluded_messages'))

	async def test_cancel_after_commit(self):
		done, release = asyncio.Event(), asyncio.Event()
		run = db.run
		async def slow(func):
			result = await run(func)
			done.set()
			await release.wait()
			return result
		async with exclusions.shared(10) as entry:
			with patch.object(db, 'run', slow):
				change = asyncio.create_task(exclusions.toggle(10, [106], 71))
				await done.wait()
				change.cancel()
				work = asyncio.create_task(engine.send_batch(self.client, types.User(10), 10, [(71,[107]), (None,[80])], entry, Progress('chat',10), False))
				await asyncio.sleep(0)
				self.assertFalse(work.done())
				async with asyncio.timeout(1):
					async with exclusions.lock(11):
						self.assertFalse(self.client.sent)
				release.set()
				with self.assertRaises(asyncio.CancelledError):
					await change
				await work
			self.assertEqual(self.client.sent, [[80]])

	async def test_write_error(self):
		await models.toggle_excluded_messages(10, [1])
		async with exclusions.shared(10) as entry:
			with patch.object(exclusions, 'change', side_effect=ValueError):
				await toggles.handle_toggle_exclude(self.event, 2, 1)
			self.assertEqual(entry[1], {1})
			self.assertIn('تعذّر حفظ', self.notice.await_args.args[1])

	async def test_entity_backoff(self):
		self.client.get_entity = AsyncMock(side_effect=TimeoutError)
		with patch.object(asyncio, 'sleep', AsyncMock()) as sleep:
			await tasks.handle_delete_messages(self.event, 2, cmd_msg_id=120)
		self.assertEqual(sleep.await_args_list, [call(.2), call(.5), call(1)])
		self.notice.assert_awaited_once_with(2, 'تعذّر التحقق من صلاحية الحذف، حاول مرة أخرى.', group='delete')
		self.event.delete.assert_not_awaited()

	async def test_denied(self):
		self.client.get_permissions = AsyncMock(return_value=Record(is_creator=False,delete_messages=False))
		self.assertFalse(await checks.has_delete_permission(self.client,object.__new__(types.Chat),10))
		self.client.get_permissions.assert_awaited_once()

	async def test_retry_filter(self):
		self.client.delete_messages = AsyncMock(side_effect=[errors.FloodWaitError(None, capture=2), None])
		async def pause(seconds):
			self.assertGreaterEqual(seconds, 2)
			await models.toggle_excluded_messages(10, [7])
		progress = Progress('x',10)
		async with exclusions.shared(10) as entry, asyncio.timeout(2):
			with patch.object(asyncio, 'sleep', pause):
				await engine.send_batch(self.client, types.User(10),10,[(None,[7]),(None,[5])],entry,progress,False)
		self.assertEqual(self.client.delete_messages.await_args_list, [call(10,[7,5]),call(10,[5])])
		self.assertEqual(progress.unknown, 1)

	async def test_partial_and_denied(self):
		self.client.get_entity = AsyncMock(return_value=types.Chat(10,'Test',types.ChatPhotoEmpty(),2,None,1))
		self.client.get_permissions = AsyncMock(side_effect=[Record(is_creator=True), errors.ChatAdminRequiredError(None)])
		self.client.delete_messages = AsyncMock(side_effect=TimeoutError)
		await tasks.handle_delete_messages(self.event,2)
		self.client.delete_messages.assert_awaited_once()
		self.assertIn('48 رسالة', self.notice.await_args.args[1])
		self.assertIn('الصلاحية', self.notice.await_args.args[1])

	async def test_cancel_inflight(self):
		sent = asyncio.Event()
		self.client.add_event_handler = Mock()
		self.client.remove_event_handler = Mock()
		async def submit(chat, ids):
			update = self.client.add_event_handler.call_args.args[0]
			await update(Record(chat_id=10, deleted_ids=[105,106,107,107,109]))
			sent.set()
			await asyncio.Event().wait()
		self.client.delete_messages = submit
		await models.toggle_excluded_messages(10, [109])
		await manager.start(2,10,'delete',tasks.handle_delete_messages(self.event,2))
		await asyncio.wait_for(sent.wait(), 2)
		await stop_cmd.process_stop_command(self.event,2,'stop','stop')
		self.notice.assert_awaited_once()
		text = self.notice.await_args.args[1]
		self.assertIn('حذف 1 رسالة', text)
		self.assertIn('46 رسالة', text)
		self.client.remove_event_handler.assert_called_once()

	async def test_cancel_between(self):
		sent = asyncio.Event()
		self.client.after_first = AsyncMock(side_effect=sent.set)
		with patch.object(engine.config,'DELETE_BATCH_DELAY',60):
			await manager.start(2,10,'delete',tasks.handle_delete_messages(self.event,2))
			await asyncio.wait_for(sent.wait(), 2)
			await manager.stop(2)
		self.notice.assert_awaited_once()
		self.assertIn('تأكيد حذف 48', self.notice.await_args.args[1])

	async def test_delayed_confirmation(self):
		progress = Progress('Test', 10)
		progress.begin([12,11,10])
		progress.begin([8,7])
		await progress.update(Record(chat_id=10, deleted_ids=[11,10,8,11,5]))
		self.assertEqual((progress.deleted,progress.unknown), (3,2))

	async def test_real_client_listener_cleanup(self):
		from telethon import TelegramClient, events
		from telethon.sessions import StringSession
		client = TelegramClient(StringSession(), 1, 'test')
		progress = Progress('test',-1000000000012)
		progress.attach(client, object.__new__(types.Channel))
		progress.begin([91,92,93])
		update = events.MessageDeleted.build(types.UpdateDeleteChannelMessages(12,[91,91,92],0,2))
		await progress.update(update)
		await progress.update(events.MessageDeleted.build(types.UpdateDeleteChannelMessages(11,[93],0,1)))
		self.assertEqual((progress.deleted,progress.unknown),(2,1))
		progress.detach(client)
		self.assertFalse(client.list_event_handlers())

	async def test_stop_during_permission_wait(self):
		wait = asyncio.Event()
		async def blocked(chat):
			wait.set()
			raise errors.FloodWaitError(None, capture=60)
		self.client.get_entity = blocked
		await manager.start(2,10,'delete',tasks.handle_delete_messages(self.event,2,cmd_msg_id=120))
		await asyncio.wait_for(wait.wait(), 1)
		await asyncio.wait_for(manager.stop(2,10),1)
		self.assertFalse(self.client.sent)
		self.event.delete.assert_not_awaited()
		self.notice.assert_awaited_once()
