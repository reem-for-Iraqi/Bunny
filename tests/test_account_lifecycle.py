"""One account from linking to removal: workers, reconnects, logout and what each step releases."""
import asyncio
import sqlite3
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, Mock, patch

from telethon import errors

import config
from database import db, models
from handlers.common import start
from handlers.owner import member_accounts, members
from handlers.user import auth, client_events, list_albums, mute_incoming, reply_target
from managers import health, keep_online, linking, media_cache, ownership, permissions, process_manager, session_link
from managers import session_manager as sessions
from tests import test_functional_ui as screens
from tests.support import Case
from utils import localization as i18n
from utils import ui


class Client:
	"""A connection that records the order of what reaches Telegram."""
	def __init__(self, log=None, name='client', fail=None):
		self.log = [] if log is None else log
		self.name = name
		self.fail = fail or {}
		self.events = []
		self.disconnected = asyncio.get_running_loop().create_future()

	def is_connected(self):
		return not self.disconnected.done()

	def add_event_handler(self, *args):
		self.events.append(args)

	async def act(self, step):
		self.log.append((self.name, step))
		if step in self.fail:
			raise self.fail[step]

	async def connect(self):
		await self.act('connect')

	async def disconnect(self):
		await self.act('disconnect')

	async def __call__(self, request):
		await self.act(type(request).__name__)


class Accounts(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(sessions, clients={}, workers={}, stalled=set(), stopped={}, bot_client=None))
		self.enterContext(patch.multiple(session_link, ready={}, offline={}, network=None))
		self.enterContext(patch.multiple(keep_online, _tasks={}, _recheck_tasks={}, _last_recheck={}))
		self.notice = self.enterContext(patch.object(sessions, 'send_notification', AsyncMock()))
		self.alarm = self.enterContext(patch.object(sessions, 'critical', AsyncMock()))
		await models.save_session(2, 'demo')
		self.addAsyncCleanup(self.finish)

	async def finish(self):
		for uid in list(sessions.tracked_users()):
			await sessions.stop_session(uid)


class Workers(Accounts):
	async def test_one_worker_connects_reports_ready_and_stops(self):
		client = Client()
		sessions.stopped[2] = 'old'
		with patch.object(session_link, 'make_client', return_value=client) as make:
			self.assertIs(await sessions.start_session(2), True)
			worker = sessions.workers[2]
			self.assertTrue(await session_link.wait_ready(2, 2))
			await sessions.start_session(2)
			self.assertIs(sessions.workers[2], worker)
			make.assert_called_once_with('demo')
		self.assertEqual(client.log, [('client', 'connect'), ('client', 'GetStateRequest')])
		self.assertEqual(len(client.events), 3)
		self.assertIs(await sessions.get_client(2), client)
		self.assertNotIn(2, sessions.stopped)
		self.assertIn(2, keep_online._recheck_tasks)
		recheck = keep_online._recheck_tasks[2]
		ui.last_messages[2] = 50
		await sessions.stop_session(2)
		await asyncio.gather(recheck, return_exceptions=True)
		self.assertTrue(worker.done())
		self.assertIn(('client', 'disconnect'), client.log)
		self.assertIsNone(await sessions.get_client(2))
		for store in (sessions.workers, sessions.clients, session_link.ready, session_link.offline, sessions.stalled,
				keep_online._recheck_tasks, ui.last_messages):
			self.assertNotIn(2, store)

	async def test_pending_logout_or_paused_member_never_connects(self):
		with patch.object(session_link, 'make_client') as make:
			await db.execute('UPDATE sessions SET logout_pending=1')
			self.assertIs(await sessions.start_session(2), False)
			await db.execute('UPDATE sessions SET logout_pending=0')
			await db.execute('UPDATE users SET is_paused=1 WHERE user_id=2')
			self.assertIs(await sessions.start_session(2), False)
			self.assertFalse(sessions.workers)
			make.assert_not_called()

	async def test_access_revoked_while_connecting_registers_nothing(self):
		for revoke in (lambda: db.execute('UPDATE users SET is_paused=1 WHERE user_id=2'),
				lambda: asyncio.sleep(0, process_manager.blocked.add(2))):
			client = Client()

			async def connect(change=revoke):
				await change()
			client.connect = connect
			self.assertFalse(await sessions.activate(client, 2))
			self.assertFalse(client.events)
			self.assertNotIn(2, sessions.clients)
			process_manager.blocked.discard(2)
			await models.add_user(2)

	async def test_disconnect_releases_work_then_reconnects(self):
		clients = [Client(name='first'), Client(name='second')]
		with patch.object(session_link, 'make_client', side_effect=clients), patch.object(session_link, 'backoff', AsyncMock()) as wait:
			await sessions.start_session(2)
			await session_link.wait_ready(2, 2)
			released = asyncio.Event()

			async def work():
				try:
					await asyncio.Event().wait()
				finally:
					released.set()
			await process_manager.start(2, 5, 'send', work())
			await asyncio.sleep(0)
			self.assertTrue(process_manager.has_processes(2))
			clients[0].disconnected.set_result(None)
			await self.reach(lambda: sessions.clients.get(2) is clients[1])
			self.assertTrue(released.is_set())
			self.assertFalse(process_manager.has_processes(2))
			self.assertIn(('first', 'disconnect'), clients[0].log)
			wait.assert_awaited_once_with(2, 0, 0)
		self.notice.assert_not_awaited()

	async def test_connection_error_waits_as_telegram_asks_and_grows(self):
		attempts = [Client(fail={'connect': errors.FloodWaitError(None, capture=40)}), Client(fail={'connect': OSError()}),
			Client(fail={'connect': errors.AuthKeyUnregisteredError(None)})]
		with patch.object(session_link, 'make_client', side_effect=attempts), patch.object(session_link, 'backoff', AsyncMock()) as wait, \
				patch.object(health, 'note_disconnect') as note, self.assertLogs(level='WARNING'):
			await sessions.watch(2)
		self.assertEqual([call.args for call in wait.await_args_list], [(2, 0, 40), (2, 1, 0)])
		self.assertEqual([call.args for call in note.call_args_list], [(2, 'FloodWaitError'), (2, 'OSError')])
		# انتهاء التفويض يحذف الجلسة المنتهية وحدها ويخبر العضو.
		self.assertIsNone(await models.get_session(2))
		self.assertEqual(sessions.stopped[2], 'expired')
		self.notice.assert_awaited_once_with(2, i18n.text(2, 'start.expired'), urgent=True, group='account')
		self.alarm.assert_not_awaited()

	async def test_long_connection_resets_the_retry_delay(self):
		clients = [Client(fail={'connect': OSError()}), Client(), Client(fail={'connect': errors.SessionRevokedError(None)})]
		rounds = []

		async def wait(tasks, timeout):
			self.assertEqual(timeout, 30)
			session_link.offline[2] = 1
			rounds.append(True)
			asyncio.get_running_loop().call_later(.05, clients[1].disconnected.set_result, None)
			return set(), set(tasks)
		with patch.object(session_link, 'make_client', side_effect=clients), patch.object(session_link, 'backoff', AsyncMock()) as delay, \
				patch.object(asyncio, 'wait', wait), self.assertLogs(level='WARNING'):
			await sessions.watch(2)
		self.assertEqual(len(rounds), 1)
		self.assertNotIn(2, session_link.offline)
		self.assertEqual([call.args[1] for call in delay.await_args_list], [0, 0])

	async def test_unknown_failure_stops_once_and_alerts(self):
		client = Client(fail={'connect': RuntimeError()})
		with patch.object(session_link, 'make_client', return_value=client) as make, self.assertLogs(level='WARNING'):
			await sessions.watch(2)
		make.assert_called_once()
		self.assertEqual(sessions.stopped[2], 'RuntimeError')
		self.assertEqual(await models.get_session(2), 'demo')
		self.notice.assert_awaited_once_with(2, i18n.text(2, 'start.connection'), urgent=True, group='account')
		self.alarm.assert_awaited_once_with('owner.session_fault', 2)

	async def test_crashed_worker_leaves_the_list_and_keeps_its_reason(self):
		with patch.object(sessions, 'watch', AsyncMock(side_effect=LookupError)), self.assertLogs(level='ERROR'):
			session_link.offline[2] = 5
			await sessions.start_session(2)
			await self.reach(lambda: 2 not in sessions.workers)
		self.assertEqual(sessions.stopped, {2: 'LookupError'})
		self.assertNotIn(2, session_link.offline)
		sessions.stopped.clear()
		with patch.object(sessions, 'watch', AsyncMock()):
			await sessions.start_session(2)
			await self.reach(lambda: 2 not in sessions.workers)
		self.assertFalse(sessions.stopped)

	async def test_storage_wait_returns_after_recovery(self):
		busy = sqlite3.OperationalError('database is locked')
		with patch.object(models, 'get_session', AsyncMock(side_effect=[busy, OSError(), 'demo'])), \
				patch.object(sessions.asyncio, 'sleep', AsyncMock()) as pause, self.assertLogs(level='WARNING') as log:
			self.assertEqual(await session_link.read_session(2), 'demo')
		self.assertEqual([call.args[0] for call in pause.await_args_list], [1, 2])
		self.assertEqual(len(log.records), 1)

	async def test_health_restarts_only_eligible_stalled_accounts(self):
		await models.add_user(3)
		await models.add_user(4)
		await models.save_session(3, 'a')
		await models.save_session(4, 'b')
		await models.update_settings(3, is_active=0)
		await db.execute('UPDATE sessions SET logout_pending=1 WHERE user_id=4')
		sessions.stalled.update((2, 3, 4))
		with patch.object(sessions, 'spawn_worker') as spawn:
			await sessions.retry_stalled()
			spawn.assert_called_once_with(2)
			self.assertFalse(sessions.stalled)
			sessions.stalled.add(2)
			await db.execute('UPDATE users SET is_paused=1 WHERE user_id=2')
			await sessions.retry_stalled()
			spawn.assert_called_once()

	async def test_stopping_releases_every_account_store(self):
		await models.add_user(3)
		for uid in (2, 3):
			client_events.seen[uid, 1, 1] = float('inf')
			reply_target.remember(uid, 7, 1, 9)
			session_link.ready[uid] = asyncio.Event()
		self.addCleanup(client_events.seen.clear)
		self.addCleanup(reply_target.drop_account, 3)
		with patch.object(list_albums, 'drop_account') as drafts, patch.object(mute_incoming, 'clear_queues', AsyncMock()) as mutes, \
				patch.object(linking, 'cancel', AsyncMock()) as link:
			await sessions.stop_session(2)
		drafts.assert_called_once_with(2)
		mutes.assert_awaited_once_with(2)
		link.assert_awaited_once_with(2)
		self.assertEqual([key[0] for key in client_events.seen], [3])
		self.assertEqual(set(session_link.ready), {3})
		self.assertIn(2, process_manager.blocked)

	async def test_closing_a_client_forgets_its_media(self):
		client = Client(fail={'disconnect': OSError()})
		with patch.object(media_cache, 'discard_client') as forget, self.assertLogs(level='WARNING'):
			await session_link.disconnect(client)
			await session_link.disconnect(None)
		forget.assert_called_once_with(client)

	async def test_client_never_retries_on_its_own(self):
		with patch.object(session_link, 'TelegramClient') as build, patch.multiple(config, API_ID=5, API_HASH='hash'):
			session_link.make_client('')
		self.assertEqual(build.call_args.args[1:], (5, 'hash'))
		self.assertEqual(build.call_args.kwargs, dict(auto_reconnect=False, connection_retries=0, request_retries=0,
			raise_last_call_error=True, flood_sleep_threshold=0))


class Logout(Accounts):
	async def logout(self, *clients):
		with patch.object(session_link, 'make_client', side_effect=clients) as make:
			result = await sessions.logout_client(2)
		for call in make.call_args_list:
			self.assertEqual(call.args, ('demo',))
		return result

	async def test_request_reaches_telegram_then_a_new_connection_proves_it(self):
		log = []
		live = Client(log, 'live')
		sessions.clients[2] = live
		result = await self.logout(Client(log, 'exit'), Client(log, 'probe', {'GetStateRequest': errors.AuthKeyUnregisteredError(None)}))
		self.assertIs(result, True)
		self.assertEqual(log, [('live', 'disconnect'), ('exit', 'connect'), ('exit', 'LogOutRequest'), ('exit', 'disconnect'),
			('probe', 'connect'), ('probe', 'GetStateRequest'), ('probe', 'disconnect')])
		self.assertIsNone(await db.fetchone('SELECT 1 FROM sessions WHERE user_id=2'))

	async def test_session_still_valid_is_never_reported_as_signed_out(self):
		log = []
		self.assertIs(await self.logout(Client(log, 'exit'), Client(log, 'probe')), False)
		self.assertTrue((await db.fetchone('SELECT logout_pending FROM sessions WHERE user_id=2'))[0])
		self.assertIsNone(await models.get_session(2))
		self.assertEqual(log[-1], ('probe', 'disconnect'))

	async def test_failed_request_still_checks_the_real_state(self):
		log = []
		with self.assertLogs(level='WARNING'):
			result = await self.logout(Client(log, 'exit', {'LogOutRequest': TimeoutError()}),
				Client(log, 'probe', {'connect': errors.SessionRevokedError(None)}))
		self.assertIs(result, True)
		self.assertIn(('exit', 'disconnect'), log)

	async def test_session_linked_meanwhile_is_not_deleted(self):
		async def replaced(self_, request):
			await models.save_session(2, 'new')
			raise errors.AuthKeyUnregisteredError(None)
		with patch.object(Client, '__call__', replaced):
			self.assertIs(await self.logout(Client(), Client()), False)
		self.assertEqual(await models.get_session(2), 'new')

	async def test_nothing_linked_makes_no_connection(self):
		await db.execute('DELETE FROM sessions')
		self.assertIs(await self.logout(), False)

	async def test_member_sees_the_true_result(self):
		event = Row(sender_id=2)
		with patch.object(start, 'start_handler', AsyncMock()) as home, patch.object(auth, 'send_notification', AsyncMock()) as notify:
			for outcome, key, urgent in ((True, 'start.signed_out', False), (False, 'start.unconfirmed', True)):
				with patch.object(sessions, 'logout_client', AsyncMock(return_value=outcome)) as logout:
					await auth.logout_handler(event, 'bot')
				logout.assert_awaited_once_with(2)
				notify.assert_awaited_with(2, i18n.text(2, key), urgent=urgent, group='account')
				home.assert_awaited_with(event, 'bot')


class Removal(screens.ScreenCase):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(permissions, member_restricted=set(), loaded_store=None))
		await permissions.load()

	async def confirm(self, target=2, uid=1, key=None):
		if key is None:
			await members.member_manage(screens.event(1, f'member_purge_{target}'.encode()), self.bot)
			key = next(data for data in self.buttons() if data.startswith(b'member_confirm_'))
		event = screens.event(uid, key)
		self.bot.gate = lambda uid: self.enter_gate(uid)
		self.gated = []
		await members.member_manage(event, self.bot)
		return key, event

	def enter_gate(self, uid):
		self.gated.append(uid)
		return asyncio.Lock()

	async def test_purge_clears_restrictions_queues_and_state(self):
		await permissions.set_member(2, 'send', True)
		await permissions.set_member(3, 'send', True)
		process_manager.blocked.add(2)
		with patch.object(mute_incoming, 'unmuted', AsyncMock()) as release, patch.object(sessions, 'logout_client', AsyncMock()) as logout:
			await self.confirm()
		self.assertEqual(permissions.member_restricted, {(3, 'send')})
		self.assertEqual(permissions.store_read(), {(3, 'send')})
		release.assert_awaited_once_with(2)
		logout.assert_awaited_once_with(2)
		self.assertEqual(self.gated, [2])
		self.assertIsNone(await models.get_user(2))
		self.assertNotIn(2, process_manager.blocked)
		self.assertIn(b'member_add', self.buttons())

	async def test_restrictions_outlive_a_failed_purge(self):
		await permissions.set_member(2, 'send', True)
		with patch.object(member_accounts, 'purge_member', AsyncMock(return_value=False)):
			await self.confirm()
		self.assertEqual((permissions.member_restricted, permissions.store_read()), ({(2, 'send')},) * 2)
		with patch.object(permissions, 'clear_member', AsyncMock(side_effect=OSError)), patch.object(members, 'send_notification', AsyncMock()) as notice, \
				patch.object(sessions, 'logout_client', AsyncMock()), self.assertLogs(level='WARNING'):
			await self.confirm()
		notice.assert_awaited_once_with(1, i18n.text(1, 'owner.purge_restrictions', name='member'), urgent=True)
		self.assertIsNone(await models.get_user(2))
		self.assertIn((2, 'send'), permissions.member_restricted)

	async def test_confirmation_is_single_use_and_expires(self):
		with patch.object(member_accounts, 'purge_member', AsyncMock(return_value=True)) as purge:
			key, _ = await self.confirm()
			purge.assert_awaited_once_with(2)
			_, event = await self.confirm(key=key)
			event.answer.assert_awaited_once_with(i18n.text(1, 'owner.purge_expired'))
			await members.member_manage(screens.event(1, b'member_purge_2'), self.bot)
			for change in (dict(expires=0), dict(target=9), dict(token='other')):
				data = ui.get_data(1)
				ui.set_state(1, 'member_purge', dict(target=2, token='t' * 24, expires=float('inf')) | change)
				_, event = await self.confirm(key=b'member_confirm_2_' + b't' * 24)
				event.answer.assert_awaited_once()
				self.assertTrue(data)
			purge.assert_awaited_once()

	async def test_incomplete_purge_keeps_the_member_listed(self):
		with patch.object(sessions, 'logout_client', AsyncMock(side_effect=OSError)), self.assertLogs(level='WARNING'):
			self.assertIs(await member_accounts.purge_member(2), False)
		self.assertTrue(await models.get_user(2))
		self.assertFalse(await models.allowed(2))
		with patch.object(sessions, 'logout_client', AsyncMock()), patch.object(ownership, 'forget', AsyncMock(return_value=False)):
			self.assertIs(await member_accounts.purge_member(2), False)
		self.assertTrue(await models.get_user(2))

	async def test_linked_session_blocks_deleting_the_record(self):
		await models.save_session(2, 'demo')
		with self.assertRaisesRegex(RuntimeError, 'Session still present'):
			await models.remove_user(2, require_signed_out=True)
		self.assertTrue(await models.get_user(2))
		with patch.object(sessions, 'logout_client', AsyncMock()):
			self.assertIs(await member_accounts.purge_member(2), False)
		self.assertEqual(await models.get_session(2), 'demo')

	async def test_pause_remove_and_resume_change_access_and_session(self):
		for action, allowed, paused in (('pause', False, 1), ('resume', True, 0), ('remove', False, 0)):
			self.start.reset_mock()
			self.stop.reset_mock()
			await members.member_manage(screens.event(1, f'member_{action}_2'.encode()), self.bot)
			user = await models.get_user(2)
			self.assertEqual((await models.allowed(2), user['is_paused']), (allowed, paused))
			(self.start if action == 'resume' else self.stop).assert_awaited_once_with(2)
			(self.stop if action == 'resume' else self.start).assert_not_awaited()
			self.assertIn(b'member_add', self.buttons())
		self.assertFalse((await models.get_user(2))['is_approved'])
		# العضو المُزال لا يُدار من زر قديم.
		await members.member_manage(screens.event(1, b'member_resume_2'), self.bot)
		self.start.assert_not_awaited()

	async def test_member_card_and_permission_marks(self):
		await members.member_manage(screens.event(1, b'member_show_2'), self.bot)
		shown = self.bot.edit_message.await_args or self.bot.send_message.await_args
		colors = {button.type.data: bool(getattr(button.style, 'bg_danger', False)) for row in shown.kwargs['buttons'] for button in row}
		self.assertEqual({data for data, red in colors.items() if red}, {b'member_remove_2', b'member_purge_2'})
		self.assertIn(b'member_pause_2', colors)
		await permissions.toggle('kick')
		await members.member_manage(screens.event(1, b'member_perm_2_send'), self.bot)
		labels = self.buttons()
		self.assertIn('\u2717', labels[b'member_perm_2_send'])
		self.assertIn('\u2713', labels[b'member_perm_2_mute'])
		central = i18n.text(1, 'owner.perms_central')
		self.assertIn(central, labels[b'member_perm_2_kick'])
		self.assertNotIn(central, labels[b'member_perm_2_send'])
		await permissions.toggle('kick')

	async def test_adding_a_member(self):
		from telethon import types
		for text, target in (('55', 55), ('@dana', '@dana')):
			self.start.reset_mock()
			await members.add_member_start(screens.event(1), self.bot)
			entity = types.User(55, first_name='' if text == '55' else 'Dana', username='dana')
			with patch.object(member_accounts, 'lookup_target', AsyncMock(return_value=entity)) as lookup:
				event = screens.event(1, text=f' {text} ')
				await members.add_member_process(event, self.bot)
			event.delete.assert_awaited_once_with()
			lookup.assert_awaited_once_with(self.bot, target)
			self.assertEqual((await models.get_user(55))['username'], 'dana' if text == '55' else 'Dana')
			self.start.assert_awaited_once_with(55)
			self.assertIn(b'member_show_55', self.buttons())
			await models.remove_user(55)
		await members.add_member_start(screens.event(1), self.bot)
		for entity in (types.User(66, bot=True), types.User(66, deleted=True)):
			ui.set_state(1, 'member_add')
			with patch.object(member_accounts, 'lookup_target', AsyncMock(return_value=entity)):
				await members.add_member_process(screens.event(1, text='66'), self.bot)
			self.assertIsNone(await models.get_user(66))
		ui.set_state(1, 'member_add')
		with patch.object(member_accounts, 'lookup_target', AsyncMock(return_value=types.User(2, first_name='x'))):
			await members.add_member_process(screens.event(1, text='2'), self.bot)
		self.assertEqual(self.bot.edit_message.await_args.args[2], i18n.text(1, 'owner.member_exists'))
		self.assertIsNone(ui.get_state(1))

	async def test_failed_lookup_says_so_and_adds_nobody(self):
		for outcome in (dict(return_value=None), dict(side_effect=OSError)):
			ui.set_state(1, 'member_add')
			with patch.object(member_accounts, 'lookup_target', AsyncMock(**outcome)):
				await members.add_member_process(screens.event(1, text='@nobody'), self.bot)
			call = self.bot.edit_message.await_args or self.bot.send_message.await_args
			self.assertIn(i18n.text(1, 'owner.lookup_error'), call.args)
			self.assertIsNone(ui.get_state(1))
		self.assertEqual({row['user_id'] for row in await models.get_all_users()}, {2})
		self.start.assert_not_awaited()


class LinkStart(screens.ScreenCase):
	async def test_new_link_replaces_the_previous_attempt(self):
		ui.set_state(2, 'auth_code')
		event = screens.event()
		with patch.object(linking, 'cancel', AsyncMock()) as cancel:
			await auth.auth_start(event, self.bot)
			event.answer.assert_awaited_once_with()
			cancel.assert_awaited_once_with(2)
			self.assertEqual(ui.get_state(2), 'auth_phone')
			await models.save_session(2, 'demo')
			await auth.auth_start(screens.event(), self.bot)
		self.assertIsNone(ui.get_state(2))
		self.assertEqual(self.bot.edit_message.await_args.args[2], i18n.text(2, 'auth.already'))

	async def test_linking_turns_the_account_on(self):
		await models.update_settings(2, is_active=0)
		client = AsyncMock()
		client.get_me.return_value = Row(id=2, bot=False)
		client.session = Row(save=Mock(return_value='linked'))
		with patch.object(session_link, 'wait_ready', AsyncMock(return_value=True)):
			await auth.complete(screens.event(), self.bot, dict(client=client))
		self.assertTrue((await models.get_settings(2))['is_active'])
		client.log_out.assert_not_awaited()

	async def test_unsent_progress_is_visible_while_waiting(self):
		shown = []
		with patch.object(auth, 'screen', AsyncMock(side_effect=lambda event, client, text, *rest: shown.append(text))):
			client = AsyncMock()
			client.sign_in.side_effect = errors.SessionPasswordNeededError(None)
			attempt = dict(client=client, phone='+1', hash='h')
			with patch.object(linking, 'begin', AsyncMock(return_value=attempt)), patch.object(linking, 'attempts', {2: attempt}):
				await auth.send_phone(screens.event(), None, '+9647700000000')
				await auth.send_code(screens.event(), None, '12345')
				client.sign_in.side_effect = errors.PasswordHashInvalidError(None)
				await auth.send_password(screens.event(), None, 'fixture')
		keys = ('auth.loading_phone', 'auth.ask_code', 'auth.loading_code', 'auth.ask_two_step', 'auth.loading_two_step',
			'errors.auth_two_step_invalid')
		self.assertEqual(shown, [i18n.text(2, key) for key in keys])
