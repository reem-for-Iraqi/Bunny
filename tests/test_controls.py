import asyncio
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, Mock, patch
from telethon import events
from database import models, db
from handlers.owner import members
from handlers.owner import member_accounts
from handlers.user import interaction_reply, mute_incoming, sending_task, kick_all
from handlers.user import item_sender, list_items
from handlers.user.delete import commands
from managers import access, client_events, process_manager as manager, session_manager
from tests.support import Case

class Controls(Case):
	async def test_deleted_anchor_and_uncertain_item(self):
		from handlers.user import reply_target as refs
		client = AsyncMock()
		refs.remember(2, 5, 12, 7)
		self.addCleanup(refs.drop_account, 2)
		calls = []
		async def send(client, chat, item, *args, **kw):
			calls.append((item, kw['reply_to']))
			if item == 'first':
				refs.forget(2, 5, [12])
				refs.remember(2, 5, 19, 7)
				refs.arrived(2, 5, 7, 19)
			elif item == 'second':
				raise TimeoutError
		with patch.object(item_sender, 'send_item', send):
			await sending_task.task_loop(client, 5, 2, ['first','second','third'], '', '', False, 12, None, 7, False, 0)
		self.assertEqual(calls, [('first',12), ('second',19), ('third',19)])
		client.get_messages.assert_not_awaited()

	async def test_formatted_text_round_trip_and_invalid_ranges(self):
		from handlers.user import list_text
		from managers import keywords
		from telethon import types
		message = Record(message='😀code', entities=[types.MessageEntityPre(2, 4, 'py')])
		item, = list_text.lines_with_entities(message)
		entity, = list_items.build_entities(item, '', '!', item['content'], '')
		self.assertEqual((entity.offset, entity.length, entity.language), (3, 4, 'py'))
		for invalid in (None, {}, dict(type='pre'), dict(type='bold', offset=1, length=1),
				dict(type='texturl', offset=2, length=4), dict(type='unknown', offset=0, length=2)):
			item['entities'] = [invalid]
			self.assertIsNone(list_items.build_entities(item, '', '', item['content'], ''))
		self.assertEqual(keywords.find_symbol('İAxxXxyXX', 'xx'), 7)

	async def test_pause(self):
		await models.save_session(2, 'demo')
		await manager.start(2, 3, 'send', asyncio.sleep(30))
		event = Record(sender_id=1, data=b'member_pause_2')
		with patch.object(members, 'members_dashboard', AsyncMock()):
			await members.member_manage(event, None)
		self.assertFalse(manager.is_running(2, 3))
		self.assertEqual(await models.get_session(2), 'demo')
		with self.assertRaises(events.StopPropagation):
			await access.check(Record(sender_id=2, is_private=True, respond=AsyncMock()))

	async def test_stop_first(self):
		await models.update_commands(delete_keyword='stop')
		await manager.start(2, 7, 'send', asyncio.sleep(30))
		event = Record(sender_id=2, out=True, chat_id=7, is_group=False, delete=AsyncMock(), message=Record(chat_id=7, message='stop'))
		with patch.object(commands, 'process_delete_command', AsyncMock()) as delete:
			await client_events._handle_message(event, 2)
			delete.assert_not_awaited()
		self.assertFalse(manager.is_running(2, 7))

	async def test_stop_kick(self):
		await manager.start(2, 7, 'kick', asyncio.sleep(30))
		await manager.start(2, 8, 'send', asyncio.sleep(30))
		event = Record(sender_id=2, out=True, chat_id=7, is_group=False, delete=AsyncMock(), message=Record(chat_id=7, message='stopkick'))
		with patch.object(kick_all, 'handle_kickall', AsyncMock()) as kick:
			await client_events._handle_message(event, 2)
			kick.assert_not_called()
		self.assertFalse(manager.is_running(2, 7))
		self.assertTrue(manager.is_running(2, 8))

	async def test_conflict_alert(self):
		await models.update_commands(mute_keyword='delme', delete_me_keyword='delme')
		event = Record(sender_id=2, out=True, chat_id=7, is_group=False, delete=AsyncMock(), message=Record(chat_id=7, message='delme'))
		with patch('utils.ui.send_notification', AsyncMock()) as send, patch.object(commands, 'process_delete_command', AsyncMock()) as delete:
			await client_events._handle_message(event, 2)
		delete.assert_not_awaited()
		send.assert_not_awaited()

	async def test_interaction(self):
		state = interaction_reply.InteractionState(['a', 'b'], '', '', None, 8)
		await manager.start(2, 3, 'interaction', state)
		event = Record(chat_id=3, id=1, client=None)
		with patch.object(item_sender, 'send_item', AsyncMock(side_effect=[OSError, None])) as send:
			await interaction_reply.process_interaction_reply(event, 2)
			await interaction_reply.process_interaction_reply(event, 2)
			self.assertEqual([args.args[2] for args in send.await_args_list], ['a', 'b'])
		self.assertFalse(manager.is_running(2, 3))

	async def test_switch(self):
		await models.add_muted_user(2, 6, 'demo', 5, 'user')
		await models.add_list(2, 'first', ['a', 'b'])
		await models.add_list(2, 'second', ['c', 'd'])
		event = Record(chat_id=6, sender_id=5, delete=AsyncMock(), client=None)
		with patch.object(item_sender, 'send_item', AsyncMock()) as send:
			for i in (1, 2):
				await models.update_settings(2, mute_reply=1, active_list_id=i)
				await mute_incoming.process_mute_incoming(event, 2)
			self.assertEqual([args.args[2] for args in send.await_args_list], ['a', 'c'])
		await session_manager.clear_tasks(2)
		self.assertFalse(mute_incoming.queues)

	async def test_reads_retry_and_sends_do_not(self):
		# البند 150: قراءة تُعاد على العطل المؤقت، وإرسال لا يُعاد أبداً.
		from managers import retry
		calls = []
		async def flaky():
			calls.append(1)
			if len(calls) < 2:
				raise OSError('dropped')
			return 'ok'
		self.assertEqual(await retry.read(flaky, delays=(0, 0)), 'ok')
		self.assertEqual(len(calls), 2)
		async def broken():
			raise OSError('dropped')
		with self.assertRaises(OSError):
			await retry.read(broken, delays=(0, 0))

	async def test_delete_reads_use_the_shared_policy(self):
		# R16: قراءات الحذف تمرّ بالسياسة المشتركة نفسها، فلا تتفرّع نسختان.
		from managers import retry
		from handlers.user.delete import checks
		sentinel = object()
		with patch.object(retry, "read", AsyncMock(return_value=sentinel)) as shared:
			self.assertIs(await checks.read(lambda: None), sentinel)
		shared.assert_awaited_once()
		self.assertEqual(shared.await_args.kwargs["delays"], retry.WAITS)

	async def test_shared_read_preserves_each_operation_budget(self):
		# R16: الميزانيات القديمة باقية: ثلاث محاولات للمرجع، وأربع للحذف مع احترام FloodWait.
		from telethon import errors as telegram_errors
		from managers import retry
		from handlers.user.delete import checks
		calls = []
		async def broken():
			calls.append(1)
			raise OSError("dropped")
		with self.assertRaises(OSError):
			await retry.read(broken)
		self.assertEqual(len(calls), 3)
		calls.clear()
		waits = []
		async def flood():
			calls.append(1)
			raise telegram_errors.FloodWaitError(None, capture=7)
		with patch.object(asyncio, "sleep", AsyncMock(side_effect=lambda s: waits.append(s))), self.assertRaises(telegram_errors.FloodWaitError):
			await checks.read(flood)
		self.assertEqual(len(calls), 4)
		self.assertEqual(waits, [7, 7, 7])
	async def test_stopped_worker_keeps_its_reason(self):
		# البند 135: العامل الذي لا يُعاد تشغيله يبقى مسجّلاً بسببه وتراه الصحة.
		from managers import health, session_manager
		session_manager.stopped.clear()
		async def fail():
			raise RuntimeError('boom')
		task = asyncio.create_task(fail())
		session_manager.workers[2] = task
		await asyncio.sleep(0)
		session_manager.cleanup(2, task)
		self.assertEqual(session_manager.stopped.get(2), 'RuntimeError')
		self.assertEqual(health.stopped_reason(2), 'RuntimeError')
		session_manager.stopped.clear()

	async def test_known_reply_needs_no_fetch_and_delete_invalidates_it(self):
		# البند 98: مرجع من الحدث يُستخدم بلا جلب، وحدث الحذف يُبطله فيرجع الجلب ثم المنشن.
		from handlers.user import reply_target
		reply_target.known.clear()
		client = AsyncMock()
		reply_target.remember(2, 7, 11, 5)
		self.assertEqual(await reply_target.resolve(client, 2, 7, 11, 5), (11, None))
		client.get_messages.assert_not_awaited()
		reply_target.forget(2, 7, [11])
		client.get_messages.return_value = None
		client.get_messages.side_effect = [None, None]
		self.assertEqual(await reply_target.resolve(client, 2, 7, 11, 5), (None, 5))
		self.assertTrue(client.get_messages.await_count >= 1)

	async def test_stop_releases_reply_state_of_that_account(self):
		# R16: إيقاف حساب يُفرغ حالته المرجعية، فلا يبقى مرجع قديم بعد إعادة التشغيل.
		from handlers.user import reply_target
		reply_target.known.clear()
		reply_target.fresh.clear()
		reply_target.restored.clear()
		reply_target.remember(2, 7, 11, 5)
		reply_target.arrived(2, 7, 5, 12)
		reply_target.restored[(2, 7, 5)] = True
		reply_target.remember(3, 7, 11, 5)
		await session_manager.clear_tasks(2)
		self.assertEqual([key[0] for key in reply_target.known], [3])
		self.assertEqual(reply_target.fresh, {})
		self.assertEqual(reply_target.restored, {})
		self.assertFalse(reply_target.retry(2, 7, 5))
	async def test_upgrade_moves_mute_records_once(self):
		# البند 87: الترقية تنقل سجلات الكتم إلى المعرّف الجديد، وإعادة وصول الحدث لا تكرّر النقل.
		from handlers.user import mute
		await models.add_muted_user(2, -1001, 'قديم', 5, 'عضو')
		await mute.migrate_muted_chat(2, -1001, -1001002)
		await mute.migrate_muted_chat(2, -1001, -1001002)
		rows = await models.get_muted_users(2)
		self.assertEqual([(row['chat_id'], row['target_user_id']) for row in rows], [(-1001002, 5)])

	async def test_daily_recheck_moves_only_muted_chats(self):
		# البند 87 مع R05: الفحص الدوري يمشي على محادثات الكتم وحدها، ويرحّل بدليل migrated_to وحده.
		from handlers.user import mute
		from telethon import types
		await models.add_muted_user(2, -1001, 'قديم', 5, 'عضو')
		client = AsyncMock()
		client.get_entity.side_effect = [Record(id=1001, migrated_to=types.PeerChannel(1002)), types.PeerChannel(1002)]
		self.assertEqual(await mute.recheck_muted_chats(2, client), 1)
		self.assertEqual([row['chat_id'] for row in await models.get_muted_users(2)], [-1000000001002])

	async def test_recheck_never_migrates_without_proof(self):
		# R05: معرّف خام يخالف الموسوم ليس دليل ترقية؛ بلا migrated_to لا كتابة.
		from handlers.user import mute
		await models.add_muted_user(2, -123, 'قديم', 5, 'عضو')
		await models.add_muted_user(2, -1000000001002, 'قناة', 6, 'عضو')
		client = AsyncMock()
		client.get_entity.side_effect = [Record(id=123), Record(id=1002)]
		self.assertEqual(await mute.recheck_muted_chats(2, client), 0)
		self.assertEqual(sorted(row['chat_id'] for row in await models.get_muted_users(2)), [-1000000001002, -123])

	async def test_upgraded_chat_id_matches_telethon_peer(self):
		# R05: معرّف القناة يأتي من تحويل تيليجرام لا من دم بادئة نصية.
		from handlers.user import mute
		from telethon import types, utils
		self.assertEqual(mute.upgraded_chat_id(1002), utils.get_peer_id(types.PeerChannel(1002)))
		self.assertEqual(mute.upgraded_chat_id(1002), -1000000001002)

	async def test_recheck_runs_without_keep_online_and_only_once(self):
		# R05: الفحص اليومي يعمل ولو كان تفضيل keep_online مغلقاً، وبمخطّط واحد للحساب.
		from managers import keep_online, session_manager
		self.enterContext(patch.object(keep_online, '_recheck_tasks', {}))
		self.enterContext(patch.object(session_manager, 'clients', {2: object()}))
		from managers import client_events
		self.enterContext(patch.object(client_events, 'register_user_client_handlers', Mock()))
		client = AsyncMock()
		with patch.object(session_manager.models, 'allowed', AsyncMock(return_value=True)), patch.object(session_manager, 'read_settings', AsyncMock(return_value=dict(is_active=1, keep_online=0))), patch.object(keep_online, 'start') as start_online, patch.object(keep_online, 'start_recheck') as start_recheck:
			await session_manager.activate(client, 2)
		start_online.assert_not_called()
		start_recheck.assert_called_once_with(2)
		with patch.object(keep_online, 'maybe_recheck_mutes', AsyncMock(return_value=0)), patch.object(keep_online.asyncio, 'sleep', AsyncMock(side_effect=asyncio.CancelledError)):
			keep_online.start_recheck(2)
			first = keep_online._recheck_tasks[2]
			keep_online.start_recheck(2)
			self.assertIs(keep_online._recheck_tasks[2], first)
			await asyncio.gather(first, return_exceptions=True)
		keep_online.stop_recheck(2)
		self.assertNotIn(2, keep_online._recheck_tasks)

	async def test_migration_service_update_is_registered_and_moves_rows(self):
		# R05: رسالة الترقية خدمة لا يبنيها ChatAction؛ يُلتقط التحديث الخام ويُنقل السجل مرة واحدة.
		import datetime
		from telethon import types
		from managers import client_events
		await models.add_muted_user(2, -123, 'قديم', 5, 'عضو')
		message = types.MessageService(id=1, peer_id=types.PeerChat(123), date=datetime.datetime(2026, 1, 1),
			action=types.MessageActionChatMigrateTo(channel_id=1002))
		update = types.UpdateNewMessage(message=message, pts=1, pts_count=1)
		client = Mock()
		client._bunny_bound = False
		with patch.object(client_events, 'user_message_handler'), patch.object(client_events, 'deleted_handler'), patch.object(client_events, 'migration_handler', Mock()):
			client_events.register_user_client_handlers(client, 2)
		raw = [call.args[1] for call in client.add_event_handler.call_args_list if call.args[0].keywords.get('db_user_id') == 2 and isinstance(call.args[1], events.Raw)]
		self.assertEqual(len(raw), 1)
		self.assertTrue(raw[0].filter(update))
		self.assertFalse(raw[0].filter(types.UpdateNewMessage(message=types.Message(id=2, peer_id=types.PeerChat(123), date=datetime.datetime(2026, 1, 1), message='x'), pts=1, pts_count=1)))
		await client_events.migration_handler(update, 2)
		await client_events.migration_handler(update, 2)
		self.assertEqual([(row['chat_id'], row['target_user_id']) for row in await models.get_muted_users(2)], [(-1000000001002, 5)])

	async def test_suspected_rows_are_reported_not_repaired(self):
		# R05: الصفوف المشتبه بإفسادها تُبلَّغ محلياً بلا محتوى ولا تُصلَّح تلقائياً.
		from handlers.user import mute
		await models.add_muted_user(2, 1002, 'قناة', 5, 'عضو')
		await models.add_muted_user(2, -1000000001002, 'قناة', 6, 'عضو')
		suspected = await models.suspected_muted_chats(2)
		self.assertEqual([row['chat_id'] for row in suspected], [1002])
		self.assertEqual(list(suspected[0].keys()), ['id', 'chat_id'])
		client = AsyncMock()
		client.get_entity.side_effect = [Record(id=1002), Record(id=1002)]
		with patch.object(mute.logging, 'warning') as warn:
			await mute.recheck_muted_chats(2, client)
		self.assertTrue(any('suspected' in str(call.args[0]) for call in warn.call_args_list))
		self.assertEqual(sorted(row['chat_id'] for row in await models.get_muted_users(2)), [-1000000001002, 1002])

	async def test_monitor_alert_drops_read_button_when_original_is_gone(self):
		# البند 60: الإشعار يبقى بعد حذف الأصل، وزر القراءة يُسقط إذا انحذفت الرسالة.
		from handlers.user import monitor_notices
		client = AsyncMock()
		client.get_messages.return_value = None
		event = Record(chat_id=-1001, sender_id=5, client=client,
			message=Record(id=7), get_sender=AsyncMock(return_value=Record(first_name='سالم')),
			get_chat=AsyncMock(return_value=Record(username='demo')))
		bot = AsyncMock()
		from managers import session_manager
		with patch.object(session_manager, 'bot_client', bot), patch.object(monitor_notices, 'excerpt', lambda uid, ev: 'نص'):
			await monitor_notices.deliver_notification(2, event)
		buttons = bot.send_message.await_args.kwargs['buttons']
		self.assertEqual(len(buttons[0]), 1)
		self.assertFalse(hasattr(buttons[0][0], 'url'))
		client.get_messages.return_value = Record(id=7)
		with patch.object(session_manager, 'bot_client', bot), patch.object(monitor_notices, 'excerpt', lambda uid, ev: 'نص'):
			await monitor_notices.deliver_notification(2, event)
		buttons = bot.send_message.await_args.kwargs['buttons']
		self.assertEqual(len(buttons[0]), 2)

	async def test_monitor_alert_survives_an_unreadable_chat(self):
		# R15: تعذّر قراءة المحادثة أو المرسل لا يُسقط الإشعار؛ يُسقط زر القراءة بلا طلب إضافي.
		from handlers.user import monitor_notices
		client = AsyncMock()
		event = Record(chat_id=-1001, sender_id=5, client=client,
			message=Record(id=7), get_sender=AsyncMock(side_effect=ValueError("no sender")),
			get_chat=AsyncMock(side_effect=ValueError("no chat")))
		bot = AsyncMock()
		with patch.object(session_manager, "bot_client", bot), patch.object(monitor_notices, "excerpt", lambda uid, ev: "نص"):
			await monitor_notices.deliver_notification(2, event)
		bot.send_message.assert_awaited_once()
		buttons = bot.send_message.await_args.kwargs["buttons"]
		self.assertEqual(len(buttons[0]), 1)
		self.assertFalse(hasattr(buttons[0][0], "url"))
		self.assertEqual(client.get_messages.await_count, 0)
		text = bot.send_message.await_args.args[1]
		self.assertIn("-1001", text)
		self.assertIn("5", text)

	async def test_monitor_alert_drops_read_button_for_an_empty_original(self):
		# R15: الأصل الفارغ أو غير القابل للتحقق لا يُعرض له زر قراءة، والإشعار يبقى.
		from handlers.user import monitor_notices
		client = AsyncMock()
		client.get_messages.return_value = Record()
		event = Record(chat_id=-1001, sender_id=5, client=client,
			message=Record(id=7), get_sender=AsyncMock(return_value=Record(first_name="سالم")),
			get_chat=AsyncMock(return_value=Record(username="demo")))
		bot = AsyncMock()
		with patch.object(session_manager, "bot_client", bot), patch.object(monitor_notices, "excerpt", lambda uid, ev: "نص"):
			await monitor_notices.deliver_notification(2, event)
		buttons = bot.send_message.await_args.kwargs["buttons"]
		self.assertEqual(len(buttons[0]), 1)
		self.assertEqual(client.get_messages.await_count, 1)

	async def test_reply_order_follows_arrival_across_delayed_deletes(self):
		# R06: تأخّر حذف الأقدم لا يقدّم ردّ الأحدث؛ الترتيب يُسجَّل عند الوصول لا عند الحذف.
		await models.add_muted_user(2, 7, "lab", 5, "test")
		await models.add_list(2, "lab", ["A"])
		await models.update_settings(2, mute_reply=1, active_list_id=1)
		gate = asyncio.Event()
		async def slow_delete():
			await gate.wait()
		first = Record(chat_id=7, sender_id=5, is_group=True, message=Record(id=1, date=None), delete=AsyncMock(side_effect=slow_delete))
		second = Record(chat_id=7, sender_id=5, is_group=True, message=Record(id=2, date=None), delete=AsyncMock())
		seen = []
		async def fake_reply(event, key, settings, target_id):
			seen.append(event.message.id)
		with patch.object(mute_incoming, "reply", fake_reply):
			one = asyncio.create_task(mute_incoming.process_mute_incoming(first, 2))
			await asyncio.sleep(0.01)
			two = asyncio.create_task(mute_incoming.process_mute_incoming(second, 2))
			await asyncio.sleep(0.01)
			gate.set()
			await asyncio.gather(one, two)
		self.assertEqual(seen, [1, 2])
	async def test_reply_turn_edges_stay_safe(self):
		# R06: أدوار الرد لا تعلّق ولا ترفع استثناءً في الحالات الحدّية.
		from handlers.user import mute_order
		await mute_order.turn((9, 9, 9), 1)
		ticket = object()
		mute_order.reserve(ticket, (2, 8, 5))
		await mute_order.turn((2, 8, 5), 999)
		mute_order.release((9, 9, 8), 1)
		mute_order.drop_sequence(77)
		self.assertFalse([key for key in mute_order.sequence if key[0] == 9])
		mute_order.drop_sequence(2)
		self.assertNotIn(ticket, mute_order.numbers)
	async def test_stop_clears_reply_turns(self):
		# R06: إيقاف الحساب يُفرغ أدوار الرد ويوقظ المنتظرين، فلا يبقى أحد معلّقاً.
		from handlers.user import mute_incoming
		from handlers.user import mute_order
		first, second = object(), object()
		mute_order.reserve(first, (2, 7, 5))
		later = mute_order.reserve(second, (2, 7, 5))
		waiter = asyncio.create_task(mute_order.turn((2, 7, 5), later))
		await asyncio.sleep(0)
		self.assertFalse(waiter.done())
		await mute_incoming.clear_queues(2)
		await asyncio.wait_for(waiter, 1)
		self.assertNotIn(first, mute_order.numbers)
		self.assertNotIn(second, mute_order.numbers)
		self.assertFalse([key for key in mute_order.sequence if key[0] == 2])
	async def test_removal_cancels_only_that_account(self):
		# البند 57: العمل المعلّق مربوط بالحساب والمستهدف، ويُلغى عند الإزالة دون أن يمس حساباً آخر.
		first = asyncio.create_task(asyncio.sleep(30))
		second = asyncio.create_task(asyncio.sleep(30))
		mute_incoming.pending[first] = (3, 7, 1)
		first.target_id = 5
		mute_incoming.pending[second] = (2, 7, 1)
		second.target_id = 5
		mute_incoming.queues[(3, 7, 1)] = mute_incoming.ReplyQueue(['a'], False)
		await mute_incoming.unmuted(3)
		await asyncio.sleep(0)
		self.assertTrue(first.cancelled())
		self.assertFalse(second.cancelled())
		self.assertNotIn((3, 7, 1), mute_incoming.queues)
		mute_incoming.pending.pop(second, None)
		second.cancel()

	async def test_member_lookup_falls_back_to_owner_session(self):
		# البند 51: البوت أولاً، ثم جلسة المالك، ثم لا نتيجة.
		from managers import session_manager
		bot, owner = AsyncMock(), AsyncMock()
		bot.get_entity.side_effect = ValueError('bot cannot resolve')
		owner.get_entity.return_value = Record(id=9, first_name='عضو')
		with patch.object(session_manager, 'bot_client', bot):
			self.assertEqual((await member_accounts.lookup_target(owner, 9)).id, 9)
			self.assertEqual(bot.get_entity.await_count, 1)
			self.assertEqual(owner.get_entity.await_count, 1)
		bot.get_entity.side_effect = ValueError('bot cannot resolve')
		owner.get_entity.side_effect = ValueError('no session')
		with patch.object(session_manager, 'bot_client', bot):
			self.assertIsNone(await member_accounts.lookup_target(owner, 9))
		with patch.object(session_manager, 'bot_client', None):
			owner.get_entity.side_effect = None
			owner.get_entity.return_value = Record(id=9)
			self.assertEqual((await member_accounts.lookup_target(owner, 9)).id, 9)

	async def test_member_lookup_does_not_repeat_the_same_client(self):
		# R15: الخطّاف يمرّر البوت نفسه، فلا يُنادى مرتين، وتُستخدم جلسة المالك عند الحاجة.
		from managers import session_manager
		bot, owner = AsyncMock(), AsyncMock()
		bot.get_entity.side_effect = ValueError('bot cannot resolve')
		owner.get_entity.return_value = Record(id=9, first_name='عضو')
		with patch.object(session_manager, 'bot_client', bot), \
				patch.object(session_manager, 'get_client', AsyncMock(return_value=owner)):
			self.assertEqual((await member_accounts.lookup_target(bot, 9)).id, 9)
		self.assertEqual(bot.get_entity.await_count, 1)
		self.assertEqual(owner.get_entity.await_count, 1)

	async def test_resolve_name_caches_per_run(self):
		# البند 100: الاسم يُجلب مرة واحدة داخل العملية، والخطأ في الكيان يُسقط الذاكرة مرة واحدة.
		client = AsyncMock()
		client.get_entity.return_value = Record(first_name='سالم')
		entities = {}
		first = await item_sender.resolve_name(client, 5, entities)
		second = await item_sender.resolve_name(client, 5, entities)
		self.assertEqual((first, second), ('سالم', 'سالم'))
		self.assertEqual(client.get_entity.await_count, 1)
		self.assertEqual(entities, {5: 'سالم'})

	async def test_failed_send_keeps_item_consumed(self):
		# البند 91: لا حجز ولا إعادة إرسال — العنصر يُستهلك ويُحسب مرسلاً والطابور يكمل.
		await models.add_muted_user(2, 6, 'demo', 5, 'user')
		await models.add_list(2, 'first', ['a', 'b'])
		await models.update_settings(2, mute_reply=1, active_list_id=1)
		event = Record(chat_id=6, sender_id=5, delete=AsyncMock(), client=None)
		sent = []
		async def send(client, chat, item, *args, **kwargs):
			sent.append(item)
			if item == 'a':
				raise ConnectionError('dropped')
		with patch.object(item_sender, 'send_item', send):
			await mute_incoming.process_mute_incoming(event, 2)
			self.assertEqual(sent, ['a'])
			key = (2, 6, 1, 5)
			self.assertEqual(list(mute_incoming.queues.get(key, [])), ['b'])
			await mute_incoming.process_mute_incoming(event, 2)
		self.assertEqual(sent, ['a', 'b'])
		await session_manager.clear_tasks(2)
		self.assertFalse(mute_incoming.queues)

	async def test_repeat(self):
		event = Record(chat_id=3, client=None)
		await models.update_settings(2, interval_ms=1)
		settings = await models.get_settings(2)
		complete = asyncio.Event()
		seen = []
		async def send(client, chat, item, *args, **kwargs):
			seen.append(item)
			if len(seen) == 3:
				complete.set()
		with patch.object(item_sender, 'send_item', send):
			await sending_task.start_sending_task(event, None, 2, settings, ['a', 'b'], loop_forever=True)
			await asyncio.wait_for(complete.wait(), 2)
			await manager.stop(2)
		self.assertEqual(seen, ['a', 'b', 'a'])

	async def test_disabled(self):
		await db.execute('UPDATE users SET is_approved = 0 WHERE user_id=2')
		self.assertFalse(await session_manager.start_session(2))
		self.assertNotIn(2, session_manager.workers)
