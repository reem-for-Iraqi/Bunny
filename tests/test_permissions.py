import asyncio
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, Mock, patch

from telethon import events

import config
from database import db, models
from handlers.owner import advanced, advanced_view
from handlers.user import item_sender, lists, mute_incoming
from handlers.user.delete import commands
from handlers.user.interaction_reply import InteractionState
from managers import access, button_features, client_events, command_router, keep_online, session_manager
from managers import permissions as policy
from managers import process_manager as pm
from tests.support import Case
from tests.test_commands_v16 import event
from utils import localization as i18n
from utils import ui


class Permissions(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.object(policy, 'restricted', set()))
		self.enterContext(patch.object(policy, 'member_restricted', set()))
		self.enterContext(patch('config.ADMIN_USERNAME_TO_CONNECT', '@support'))
		self.enterContext(patch.object(policy, 'changes', asyncio.Lock()))
		self.enterContext(patch.dict(ui.recent, clear=True))
		self.enterContext(patch.object(i18n, 'english_users', set()))
		self.bot = AsyncMock()
		self.enterContext(patch.object(session_manager, 'bot_client', self.bot))
		self.enterContext(patch.dict(session_manager.clients, clear=True))
		self.enterContext(patch.dict(keep_online._tasks, clear=True))
		await policy.load()

	async def asyncTearDown(self):
		for uid in list(keep_online._tasks):
			await keep_online.stop(uid)
		for uid in (1, 2):
			ui.set_state(uid, None)
			await mute_incoming.unmuted(uid)
		policy.restricted.clear()
		client_events.refresh_hooks()
		await super().asyncTearDown()

	async def test_repeat_setting_is_hidden_as_off_without_resetting_preference(self):
		from handlers.user import settings
		await models.update_settings(2, repeat_list=True)
		event = Record(sender_id=2, data=b'settings_repeat_list', answer=AsyncMock())
		self.assertEqual(button_features.bot_feature(event), 'repeat_list')
		await policy.set_member(2, 'repeat_list', True)
		self.assertTrue(policy.allowed(2, 'repeat'))
		with patch.object(settings, 'send_or_edit', AsyncMock()) as screen:
			await settings.settings_dashboard(event, self.bot)
			self.assertIn(i18n.text(2,'settings.disabled'), screen.await_args.args[3][3][0].text)
			await settings.settings_toggle(event, self.bot)
			event.answer.assert_awaited_once()
			self.assertTrue((await models.get_settings(2))['repeat_list'])
			await policy.set_member(2, 'repeat_list', False)
			await settings.settings_dashboard(event, self.bot)
			self.assertIn(i18n.text(2,'settings.enabled'), screen.await_args.args[3][3][0].text)

	async def test_member_toggle_and_central(self):
		from managers import permissions as policy
		self.enterContext(patch.object(policy, 'member_restricted', set()))
		await policy.set_member(2, 'send', True)
		self.assertFalse(policy.allowed(2, 'send'))
		self.assertTrue(policy.allowed(2, 'kick'))
		self.assertTrue(policy.allowed(config.OWNER_ID, 'send'))
		self.assertIn((2, 'send'), policy.store_read())
		await policy.set_member(2, 'send', False)
		self.assertTrue(policy.allowed(2, 'send'))
		self.assertNotIn((2, 'send'), policy.store_read())
		# المنع المركزي أسبق من التفضيل الفردي، والتفضيل يبقى محفوظاً
		policy.restricted.add('send')
		await policy.set_member(2, 'send', False)
		self.assertFalse(policy.allowed(2, 'send'))
		policy.restricted.discard('send')
		self.assertTrue(policy.allowed(2, 'send'))

	async def test_member_restriction_cancels_only_target(self):
		from managers import permissions as policy
		self.enterContext(patch.object(policy, 'member_restricted', set()))
		mine = asyncio.create_task(asyncio.sleep(30))
		other = asyncio.create_task(asyncio.sleep(30))
		pm.active_processes.setdefault(2, {})[11] = mine
		pm.active_processes.setdefault(3, {})[11] = other
		pm.features_by_task[mine] = ('send',)
		pm.features_by_task[other] = ('send',)
		try:
			await policy.set_member(2, 'send', True)
			await asyncio.sleep(0)
			self.assertTrue(mine.cancelled())
			self.assertFalse(other.cancelled())
		finally:
			other.cancel()
			pm.active_processes.pop(2, None)
			pm.active_processes.pop(3, None)

	async def test_member_permissions_page(self):
		from handlers.owner import members
		row = dict(username="member", is_paused=0, is_approved=1)
		e = Record(sender_id=config.OWNER_ID, data=b"member_perms_2", answer=AsyncMock())
		with patch.object(members.models, "get_user", AsyncMock(return_value=row)), patch.object(members, "send_or_edit", AsyncMock()) as show:
			await members.member_manage(e, self.bot)
			buttons = show.await_args.args[3]
			rows = buttons[:-1]
			self.assertEqual(sum(len(item) for item in rows), len(policy.FEATURES))
			self.assertTrue(all(item[0].type.data.startswith(b"member_perm_2_") for item in rows))
			self.assertIn(b"member_perm_2_send", [item[0].type.data for item in rows])
			self.assertEqual(buttons[-1][0].text, i18n.text(config.OWNER_ID, "settings.back"))

	async def test_existing_store_upgrade_and_invalid_metadata(self):
		import sqlite3
		from contextlib import closing
		await policy.set_member(2, 'monitor', True)
		path = policy.store_path()
		marker = path.with_name(path.name + '.initialized')
		marker.unlink()
		with patch.object(policy, 'loaded_store', None):
			await policy.load()
		self.assertTrue(marker.exists())
		self.assertFalse(policy.allowed(2, 'monitor'))
		with closing(sqlite3.connect(path)) as conn, conn:
			conn.execute('DELETE FROM meta')
		await policy.load()
		self.assertFalse(policy.allowed(2, 'monitor'))
		with self.assertRaises(sqlite3.Error):
			await policy.clear_member(2)

	async def test_individual_range_revoke_drops_only_own_timer(self):
		commands.remember((2,17), 5)
		commands.remember((3,17), 8)
		self.addCleanup(commands.forget, (3,17))
		timer = commands.range_starts[2,17][1]
		await policy.set_member(2, 'delete_range', True)
		self.assertTrue(timer.cancelled())
		self.assertNotIn((2,17), commands.range_targets)
		self.assertIn((3,17), commands.range_targets)

	async def test_store_loss_does_not_lift_member_denial(self):
		import sqlite3
		await policy.set_member(2, 'mute', True)
		policy.store_path().unlink()
		await policy.load()
		with self.assertRaises(sqlite3.Error):
			await policy.set_member(2, 'mute', False)
		self.assertFalse(policy.allowed(2, 'mute'))
		self.assertFalse(policy.store_path().exists())
		with patch.object(policy, 'loaded_store', None), self.assertRaises(sqlite3.Error):
			await policy.load()
		self.assertFalse(policy.store_path().exists())

	async def test_cancel_after_commit_still_enforces(self):
		committed = asyncio.Event()
		release = asyncio.Event()
		async def write(fn, *args):
			fn(*args)
			committed.set()
			await release.wait()
		with patch.object(asyncio, 'to_thread', write), patch.object(pm, 'cancel_feature') as cancel:
			task = asyncio.create_task(policy.set_member(2, 'monitor', True))
			await committed.wait()
			task.cancel()
			release.set()
			with self.assertRaises(asyncio.CancelledError):
				await task
			cancel.assert_called_once_with('monitor', only=2)
		self.assertFalse(policy.allowed(2, 'monitor'))
		self.assertIn((2, 'monitor'), policy.store_read())

	async def test_member_lifecycle_and_reset(self):
		from managers import permissions as policy
		self.enterContext(patch.object(policy, 'member_restricted', set()))
		await policy.set_member(2, 'mute', True)
		await policy.set_member(2, 'send', True)
		await policy.set_member(3, 'kick', True)
		# البند 19: الإيقاف والإزالة وإعادة الإضافة لا تمسّ المنع الفردي.
		await db.execute('UPDATE users SET is_paused = 1 WHERE user_id = ?', (2,))
		self.assertIn((2, 'mute'), policy.member_restricted)
		self.assertEqual(await policy.clear_member(2), 2)
		self.assertNotIn((2, 'mute'), policy.member_restricted)
		self.assertNotIn((2, 'send'), policy.member_restricted)
		self.assertIn((3, 'kick'), policy.member_restricted)
		self.assertNotIn((2, 'mute'), policy.store_read())
		self.assertTrue(policy.allowed(2, 'mute'))

	async def test_member_colored_and_reset_by_press(self):
		from handlers.owner import members
		from managers import permissions as policy
		self.enterContext(patch.object(policy, 'member_restricted', {(2, 'mute')}))
		users = [dict(user_id=2, username='member', is_paused=0, is_approved=1)]
		e = Record(sender_id=config.OWNER_ID, data=b'owner_members', answer=AsyncMock())
		with patch.object(members.models, 'get_all_users', AsyncMock(return_value=users)), patch.object(members, 'send_or_edit', AsyncMock()) as show:
			await members.members_dashboard(e, self.bot)
			row = show.await_args.args[3][0][0]
			self.assertIsNotNone(row.style)
			self.assertTrue(row.style.to_dict()['bg_danger'])
			# قرار 24: النص لا يتغيّر بالتصفير، ويبقى اسم العضو كما هو.
			self.assertEqual(row.text, '1 - member')
		bot = Mock()
		members.register_owner_handlers(bot)
		self.assertTrue(any(callable(getattr(c.args[1], 'match', None)) and c.args[1].match(b'member_reset_2')
			for c in bot.add_event_handler.call_args_list))
		show.reset_mock()
		# R03: الزر الملوّن وحده يحمل إجراء التصفير؛ وshow تصفّح فقط.
		press = Record(sender_id=config.OWNER_ID, data=b'member_reset_2', answer=AsyncMock())
		row = dict(username='member', is_paused=0, is_approved=1)
		with patch.object(members.models, 'get_user', AsyncMock(return_value=row)), patch.object(members.models, 'get_all_users', AsyncMock(return_value=users)), patch.object(members, 'send_or_edit', AsyncMock()) as show:
			await members.member_manage(press, self.bot)
			after = show.await_args.args[3][0][0]
			self.assertEqual(after.text, '1 - member')
			self.assertIsNone(after.style.to_dict()['bg_danger'])
		self.assertFalse(policy.member_restricted)
		self.assertNotIn((2, 'mute'), policy.store_read())

	async def test_back_from_permissions_page_keeps_restrictions(self):
		# R03: الرجوع من صفحة الصلاحيات لا يمحو القيود الفردية.
		from handlers.owner import members
		from managers import permissions as policy
		self.enterContext(patch.object(policy, 'member_restricted', {(2, 'mute')}))
		users = [dict(user_id=2, username='member', is_paused=0, is_approved=1)]
		press = Record(sender_id=config.OWNER_ID, data=b'member_show_2', answer=AsyncMock())
		row = dict(username='member', is_paused=0, is_approved=1)
		with patch.object(members.models, 'get_user', AsyncMock(return_value=row)), patch.object(members.models, 'get_all_users', AsyncMock(return_value=users)), patch.object(members, 'send_or_edit', AsyncMock()) as show, patch.object(policy, 'store_clear') as clear:
			await members.member_manage(press, self.bot)
		self.assertIn((2, 'mute'), policy.member_restricted)
		clear.assert_not_called()
		self.assertEqual(show.await_args.args[2], 'member · 2')

	async def test_stale_reset_keeps_unrestricted_member(self):
		# R03: إجراء تصفير قديم على عضو بلا قيود لا يغيّر شيئاً.
		from handlers.owner import members
		from managers import permissions as policy
		self.enterContext(patch.object(policy, 'member_restricted', set()))
		users = [dict(user_id=2, username='member', is_paused=0, is_approved=1)]
		press = Record(sender_id=config.OWNER_ID, data=b'member_reset_2', answer=AsyncMock())
		with patch.object(members.models, 'get_user', AsyncMock(return_value=dict(users[0]))), patch.object(members.models, 'get_all_users', AsyncMock(return_value=users)), patch.object(members, 'send_or_edit', AsyncMock()), patch.object(policy, 'clear_member') as clear:
			await members.member_manage(press, self.bot)
		clear.assert_not_called()

	async def test_store_failure_keeps_previous_memory(self):
		# R03: فشل كتابة المخزن لا يغيّر الذاكرة.
		from managers import permissions as policy
		self.enterContext(patch.object(policy, 'member_restricted', set()))
		with patch.object(policy, 'store_write', side_effect=OSError('disk')), patch.object(policy, 'store_clear'):
			with self.assertRaises(OSError):
				await policy.set_member(2, 'mute', True)
		self.assertNotIn((2, 'mute'), policy.member_restricted)
		self.enterContext(patch.object(policy, 'member_restricted', {(2, 'mute')}))
		with patch.object(policy, 'store_clear', side_effect=OSError('disk')):
			with self.assertRaises(OSError):
				await policy.clear_member(2)
		self.assertIn((2, 'mute'), policy.member_restricted)

	async def test_dispatch_uses_individual_policy(self):
		# R04: الحجب الفردي يمنع التنفيذ عند الإرسال ولو بقي الخطّاف في الجدول المشترك.
		from managers import permissions as policy
		from managers import process_manager
		self.enterContext(patch.object(policy, 'member_restricted', {(2, 'mute')}))
		handler = AsyncMock(return_value=True)
		with patch.object(policy, 'require', AsyncMock()) as require:
			self.assertFalse(await process_manager.dispatch(2, 'mute', handler, object(), 2))
		handler.assert_not_called()
		require.assert_not_called()
		self.assertTrue(await process_manager.dispatch(config.OWNER_ID, 'mute', handler, object(), 2))
		self.assertEqual(handler.await_count, 1)

	async def test_member_mute_reply_denial_keeps_deletion(self):
		# R04: سحب mute_reply فردياً يترك الحذف المصرّح ويعطّل الرد وحده.
		from handlers.user import mute_incoming
		from managers import client_events
		from managers import permissions as policy
		self.enterContext(patch.object(policy, 'member_restricted', {(2, 'mute_reply')}))
		hooks = {'mute': mute_incoming.process_mute_incoming}
		self.assertIs(client_events.mute_hook(config.OWNER_ID, hooks), mute_incoming.process_mute_incoming)
		bound = client_events.mute_hook(2, hooks)
		self.assertEqual(bound.keywords.get('reply_enabled'), False)
		self.enterContext(patch.object(policy, 'member_restricted', set()))
		self.assertIs(client_events.mute_hook(2, hooks), mute_incoming.process_mute_incoming)

	async def test_individual_denial_enforces_only_that_member(self):
		# R04: سحب صلاحية فردياً يفرض على العضو نفسه وحده ويترك غيره.
		from handlers.user import mute_incoming
		from managers import keep_online
		from managers import permissions as policy
		self.enterContext(patch.object(policy, 'member_restricted', set()))
		self.enterContext(patch.object(policy, 'store_write', lambda *a: None))
		self.enterContext(patch.object(mute_incoming, 'queues', {(2, 1, 9): object(), (3, 1, 9): object()}))
		await policy.set_member(2, 'mute', True)
		self.assertNotIn((2, 1, 9), mute_incoming.queues)
		self.assertIn((3, 1, 9), mute_incoming.queues)
		self.assertIn((2, 'mute'), policy.member_restricted)
		self.assertNotIn((3, 'mute'), policy.member_restricted)
		with patch.object(keep_online, 'stop', AsyncMock()) as stop:
			await policy.set_member(2, 'online', True)
		stop.assert_awaited_once_with(2)

	async def test_logout_drops_buffered_album(self):
		# R04: ألبوم مجمّع أثناء الخروج لا يُكمل ولا يُوجَّه بعد إيقاف الجلسة.
		self.enterContext(patch.object(client_events, 'albums', {(2, 5): [object()], (3, 5): [object()]}))
		self.enterContext(patch.object(client_events, 'seen', {(2, 5, 1): 0.0, (3, 5, 1): 0.0}))
		with patch.object(client_events, 'cancel_handlers', AsyncMock()), patch.object(keep_online, 'stop', AsyncMock()), patch.object(pm, 'stop', AsyncMock()), patch.object(mute_incoming, 'clear_queues', AsyncMock()):
			await session_manager.clear_tasks(2)
		self.assertNotIn((2, 5), client_events.albums)
		self.assertIn((3, 5), client_events.albums)
		self.assertNotIn((2, 5, 1), client_events.seen)
		self.assertIn((3, 5, 1), client_events.seen)

	async def test_revocation_during_settings_read_blocks_send(self):
		# R04: سحب الإذن أثناء انتظار قراءة الإعدادات يمنع الإرسال القديم.
		from handlers.user import mention_cmd
		self.enterContext(patch.object(policy, 'member_restricted', set()))

		async def settings_then_revoke(user_id):
			policy.member_restricted.add((user_id, 'mention'))
			return dict(active_list_id=1)

		event = Record(chat_id=5, sender_id=2, message=Record(id=7))
		with patch.object(client_events.models, 'get_settings', settings_then_revoke), patch.object(mention_cmd, 'process_mention_command', AsyncMock()) as mention:
			await command_router.prepare_send(event, 2, 'mention_keyword', {'mention_keyword': 'x'}, 'x', 'x')
		mention.assert_not_called()

	async def test_lifting_individual_online_denial_resumes_only_eligible(self):
		# R04: رفع المنع الفردي عن online يعيد التشغيل للعضو المؤهل وحده.
		from managers import keep_online
		self.enterContext(patch.object(policy, 'member_restricted', {(2, 'online'), (3, 'online')}))
		self.enterContext(patch.object(policy, 'store_write', lambda *a: None))
		self.enterContext(patch.object(session_manager, 'clients', {2: object(), 3: object()}))
		self.enterContext(patch.object(pm, 'blocked', set()))
		rows = {2: (1,), 3: None}
		with patch.object(policy.db, 'fetchone', AsyncMock(side_effect=lambda q, p: rows.get(p[0]))), patch.object(keep_online, 'start') as start:
			await policy.set_member(2, 'online', False)
			await policy.set_member(3, 'online', False)
		start.assert_called_once_with(2)
		self.assertNotIn((2, 'online'), policy.member_restricted)

	async def test_central_panel_colored(self):
		from managers import permissions as policy
		policy.restricted.add('send')
		e = Record(sender_id=config.OWNER_ID, is_private=True, answer=AsyncMock(), data=b'advanced_permissions')
		with patch.object(advanced_view, 'show', AsyncMock()) as show:
			await advanced.handle(e, self.bot)
			rows = show.await_args.args[3]
			styles = {row[0].text.split(' · ')[0]: row[0].style.to_dict() for row in rows}
			self.assertTrue(styles[i18n.text(config.OWNER_ID, 'permissions.send')]['bg_danger'])
			self.assertTrue(styles[i18n.text(config.OWNER_ID, 'permissions.kick')]['bg_success'])

	async def test_owner_panel_and_persistence(self):
		e = Record(sender_id=2, is_private=True, answer=AsyncMock(), data=b'advanced_restrict_send')
		await advanced.handle(e, self.bot)
		self.assertFalse(policy.restricted)
		e.sender_id = 1
		with patch.object(advanced_view, 'show', AsyncMock()) as screen:
			await advanced.handle(e, self.bot)
			rows = screen.await_args.args[3]
			self.assertEqual(len(rows), len(policy.FEATURES))
			self.assertIn('للمالك فقط', rows[0][0].text)
			self.assertIn('للجميع', rows[1][0].text)
		policy.restricted.clear()
		await db.init_db()
		await policy.load()
		self.assertEqual(policy.restricted, {'send'})
		await policy.toggle('send')
		await policy.load()
		self.assertFalse(policy.restricted)

	async def test_all_features_default_and_owner(self):
		for feature in policy.FEATURES:
			self.assertTrue(policy.allowed(2, feature))
			await policy.toggle(feature)
			self.assertTrue(policy.allowed(1, feature))
			self.assertFalse(policy.allowed(2, feature))
			for lang in ('ar', 'en'):
				self.assertTrue(i18n.messages[lang]['permissions'][feature])
		self.bot.send_message.assert_not_awaited()
		with self.assertRaises(ValueError):
			await policy.toggle('unknown')

	async def test_old_buttons_and_stop(self):
		for feature, data in [('report', b'report_ab1234567890_skip'), ('monitor', b'monitor_add'),
				('online', b'settings_keep_online'), ('transfer', b'settings_block_transfer'),
				('create_list', b'lists_custom_create'), ('ready', b'lists_ready'),
				('unmute', b'mute_clear_all'), ('mute_reply', b'settings_mute_reply')]:
			await policy.toggle(feature)
			e = Record(sender_id=2, is_private=True, answer=AsyncMock(), data=data)
			with self.assertRaises(events.StopPropagation):
				await access.check(e)
			e.answer.assert_awaited_once()
		for data in (b'stop_all_processes', b'user_logout', b'language_menu', b'user_settings'):
			await access.check(Record(sender_id=2, is_private=True, data=data))

	async def test_private_notice_throttled(self):
		await policy.toggle('kick')
		self.bot.send_message.assert_not_awaited()
		for _ in range(2):
			e = event('kickall')
			await client_events._handle_message(e, 2)
			e.delete.assert_not_awaited()
			e.client.send_message.assert_not_awaited()
		self.bot.send_message.assert_awaited_once()
		call = self.bot.send_message.await_args
		self.assertEqual(call.args[0], 2)
		self.assertIn('طرد الكل', call.args[1])
		self.assertEqual(call.kwargs['buttons'][0][0].text, 'تواصل مع المالك')
		self.assertFalse(pm.active_processes)

	async def test_revoke_only_matching_work(self):
		for uid in (1, 2, 3):
			await pm.start(uid, 1, 'kick', asyncio.sleep(60))
			await pm.start(uid, 2, 'send', asyncio.sleep(60))
		tasks = [pm.active_processes[uid][1] for uid in (2, 3)]
		await policy.toggle('kick')
		self.assertTrue(pm.is_running(1, 1))
		for uid in (2, 3):
			self.assertFalse(pm.is_running(uid, 1))
			self.assertTrue(pm.is_running(uid, 2))
		await asyncio.gather(*tasks, return_exceptions=True)
		self.assertTrue(all(task.cancelled() for task in tasks))
		await policy.toggle('kick')
		self.assertFalse(pm.is_running(2, 1))
		self.bot.send_message.assert_not_awaited()

	async def test_prepared_tasks_keep_identity(self):
		await models.add_list(2, 'sample', ['sample'])
		await models.update_settings(2, active_list_id=1)
		with patch('handlers.user.item_sender.send_item', AsyncMock()):
			for chat, text in enumerate(('start', 'repeat hello'), 1):
				await client_events._handle_message(event(text, chat), 2)
				await pm.active_processes[2][chat]
			self.assertEqual(pm.kinds[2, 1], pm.kinds[2, 2])
			await policy.toggle('repeat')
			self.assertTrue(pm.is_running(2, 1))
			self.assertFalse(pm.is_running(2, 2))
			await policy.toggle('send')
			self.assertFalse(pm.is_running(2, 1))

	async def test_ready_list_and_interaction(self):
		await models.add_list(1, 'shared', ['a'], is_ready=True)
		await models.update_settings(2, active_list_id=1, reply_status='interaction')
		await client_events._handle_message(event('start'), 2)
		await pm.active_processes[2][6]
		state = pm.active_processes[2][6]
		self.assertIsInstance(state, InteractionState)
		await policy.toggle('ready')
		self.assertFalse(state.items)
		self.assertFalse(pm.is_running(2, 6))
		self.assertEqual((await models.get_settings(2))['active_list_id'], 1)
		e = Record(sender_id=2, data=b'list_select_1', answer=AsyncMock())
		await lists.select_list(e, self.bot)
		e.answer.assert_awaited_once()

	async def test_delete_scopes(self):
		for feature, text, reply in [('delete_own','delme 2',None), ('delete_count','delete 2',None),
				('delete_all','delete',None), ('delete_range','delete',3), ('exclude','delexclude',3)]:
			await policy.toggle(feature)
			e = event(text)
			e.message.reply_to_msg_id = reply
			self.assertTrue(await commands.process_delete_command(e, 2, {}, True))
			self.assertFalse(pm.active_processes)
			e.delete.assert_not_awaited()
			self.assertIn(i18n.text(2, 'permissions.' + feature), self.bot.send_message.await_args.args[1])
			await policy.toggle(feature)
		commands.remember((2, 6), 5)
		await policy.toggle('delete_range')
		self.assertNotIn((2, 6), commands.range_starts)

	async def test_background_preferences(self):
		await models.update_settings(2, keep_online=1)
		session_manager.clients[2] = Mock(is_connected=Mock(return_value=False))
		keep_online.start(2)
		await policy.toggle('online')
		keep_online.start(2)
		self.assertFalse(keep_online.is_running(2))
		await policy.toggle('online')
		self.assertTrue(keep_online.is_running(2))
		for feature in ('mute', 'monitor', 'transfer'):
			await policy.toggle(feature)
			self.assertNotIn(feature, client_events.member_hooks)
			self.assertIn(feature, client_events.owner_hooks)
			await policy.toggle(feature)
			self.assertIn(feature, client_events.member_hooks)

	async def test_cancel_pending_handler(self):
		started = asyncio.Event()
		async def wait():
			started.set()
			await asyncio.sleep(60)
		task = asyncio.create_task(client_events.dispatch(2, 'monitor', wait))
		await started.wait()
		await policy.toggle('monitor')
		with self.assertRaises(asyncio.CancelledError):
			await task
		self.assertNotIn(task, client_events.in_flight)

	async def test_no_change_on_storage_failure(self):
		with patch.object(db, 'execute', side_effect=OSError), self.assertRaises(OSError):
			await policy.toggle('send')
		self.assertTrue(policy.allowed(2, 'send'))

	async def test_no_policy_polling_in_running_task(self):
		from handlers.user import item_sender
		started, proceed, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()
		async def simulated(*args, **kwargs):
			if started.is_set():
				completed.set()
			started.set()
			await proceed.wait()
		await models.update_settings(2, interval_ms=1)
		with patch.object(item_sender, 'send_item', simulated):
			await client_events._handle_message(event('repeat test'), 2)
			await asyncio.wait_for(started.wait(), 2)
			with patch.object(policy, 'allowed', wraps=policy.allowed) as checks:
				proceed.set()
				await asyncio.wait_for(completed.wait(), 2)
				checks.assert_not_called()
			await policy.toggle('repeat')
			self.assertFalse(pm.is_running(2, 6))

	async def test_mute_revoke_during_pending_reply(self):
		await models.add_muted_user(2, 6, 'room', 5, 'member')
		await models.add_list(2, 'private', ['one', 'two'])
		await models.update_settings(2, active_list_id=1, mute_reply=1)
		started = asyncio.Event()
		async def wait(*args, **kwargs):
			started.set()
			await asyncio.sleep(60)
		e = Record(chat_id=6, sender_id=5, delete=AsyncMock(), client=None,
			out=False, message=Record(fwd_from=True))
		with patch.object(item_sender, 'send_item', wait):
			task = asyncio.create_task(client_events._handle_message(e, 2))
			await asyncio.wait_for(started.wait(), 2)
			await policy.toggle('mute')
			await asyncio.gather(task, return_exceptions=True)
		self.assertFalse(mute_incoming.pending)
		self.assertFalse(mute_incoming.queues)
		await client_events._handle_message(e, 2)
		e.delete.assert_awaited_once()
		self.assertTrue(await models.is_user_muted(2, 6, 5))
		await policy.toggle('mute')
		with patch.object(item_sender, 'send_item', AsyncMock()) as send:
			await client_events._handle_message(e, 2)
			send.assert_awaited_once()

	async def test_saved_policy_survives_old_backup(self):
		import sqlite3
		from contextlib import closing

		import config
		from database import restore
		with closing(sqlite3.connect(config.DB_PATH)) as current, closing(sqlite3.connect(':memory:')) as old:
			current.backup(old)
			old.execute('DROP TABLE restricted_features')
			await policy.toggle('monitor')
			restore.preserve_access(old, current)
			self.assertEqual(old.execute('SELECT feature FROM restricted_features').fetchone()[0], 'monitor')

	async def test_denial_while_in_form(self):
		ui.set_state(2, 'list_ask_name')
		await policy.toggle('create_list')
		with self.assertRaises(events.StopPropagation):
			await access.check(Record(sender_id=2, is_private=True, raw_text='new'))
		self.assertIsNone(ui.get_state(2))
		self.bot.send_message.assert_awaited_once()

	async def test_cancel_during_commit(self):
		execute = db.execute
		for expected in (True, False):
			entered, proceed = asyncio.Event(), asyncio.Event()
			async def delayed(*args):
				entered.set()
				await proceed.wait()
				return await execute(*args)
			with patch.object(db, 'execute', delayed):
				task = asyncio.create_task(policy.toggle('send'))
				await entered.wait()
				task.cancel()
				proceed.set()
				with self.assertRaises(asyncio.CancelledError):
					await task
			self.assertEqual('send' in policy.restricted, expected)
			self.assertEqual(bool(await db.fetchone('SELECT 1 FROM restricted_features')), expected)

	async def test_member_store_first_creation(self):
		import sqlite3
		from contextlib import closing

		from managers import permissions as policy
		path = policy.store_path()
		self.assertTrue(path.exists())
		with closing(sqlite3.connect(path)) as conn:
			self.assertEqual(conn.execute("SELECT value FROM meta WHERE key='initialized'").fetchone()[0], '1')
			self.assertEqual(conn.execute("SELECT COUNT(*) FROM member_restrictions").fetchone()[0], 0)
		self.assertTrue(policy.allowed(3, 'send'))

	async def test_member_store_survives_reload(self):
		from managers import permissions as policy
		policy.store_write(3, 'send', True)
		await policy.load()
		self.assertFalse(policy.allowed(3, 'send'))
		self.assertTrue(policy.allowed(2, 'send'))
		self.assertTrue(policy.allowed(config.OWNER_ID, 'send'))
		policy.store_write(3, 'send', False)
		await policy.load()
		self.assertTrue(policy.allowed(3, 'send'))

	async def test_missing_store_keeps_features(self):
		from managers import permissions as policy
		path = policy.store_path()
		path.unlink(missing_ok=True)
		await policy.load()
		self.assertTrue(policy.allowed(3, 'send'))
		self.assertFalse(policy.allowed(3, 'unknown_feature'))

	async def test_slot_reserved_until_cleanup(self):
		with patch.object(pm, 'send_notification', AsyncMock()):
			for _ in range(100):
				entered, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
				async def operation():
					try:
						entered.set()
						await asyncio.sleep(60)
					finally:
						closing.set()
						await release.wait()
				self.assertTrue(await pm.start(2, 1, 'send', operation()))
				await entered.wait()
				pm.cancel_feature('send')
				await closing.wait()
				try:
					self.assertFalse(await pm.start(2, 1, 'send', asyncio.sleep(0)))
					stopping = asyncio.create_task(pm.stop(2))
					await asyncio.sleep(0)
					self.assertFalse(stopping.done())
				finally:
					release.set()
				self.assertEqual(await stopping, 1)
				self.assertFalse(pm.is_running(2, 1))
