"""What the service actually connects at startup: access first, then every button and form."""
import asyncio
import os
import signal
import unittest
from contextlib import chdir
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, patch

from telethon import events

import config
import main
from database import db, models, restore
from handlers.common import guide, start
from handlers.owner import advanced, backup_job, commands, members
from handlers.user import auth, block_transfer, draft_downloads, list_contents, lists, monitor, monitor_notices, mute, settings
from handlers.user.report import REPORT_COMMENT, REPORT_LINKS, flow
from managers import backups, client_events, event_info, health, linking, list_notices, ownership, permissions, profile, recovery
from managers import session_manager as sessions
from tests.support import Case
from utils import localization as i18n
from utils import logger, ui


class Bot:
	"""Keeps handlers in registration order and delivers events the way Telethon does."""
	def __init__(self):
		self.handlers = []
		self.active = {}
		self.closing = False
		self.log = []
		self.send_message = AsyncMock(return_value=Row(id=123))
		self.edit_message = AsyncMock(return_value=Row(id=123))
		self.delete_messages = AsyncMock()
		self.connected = True

	def add_event_handler(self, callback, builder):
		self.handlers.append((callback, builder))

	async def start(self, bot_token):
		self.log.append(('start', bot_token))

	async def get_me(self):
		return Row(id=99)

	def is_connected(self):
		return self.connected

	async def disconnect(self):
		self.log.append(('disconnect', self.closing))

	async def deliver(self, event, kind):
		event.client = self
		for callback, builder in self.handlers:
			if not isinstance(builder, kind):
				continue
			await builder.resolve(self)
			if builder.filter(event):
				try:
					await callback(event)
				except events.StopPropagation:
					return


def click(data, uid=2):
	return Row(sender_id=uid, chat_id=uid, data=data, query=Row(data=data), is_private=True, out=False, message_id=123,
		answer=AsyncMock(), respond=AsyncMock(), delete=AsyncMock(), get_input_chat=AsyncMock())


def write(text, uid=2):
	event = click(None, uid)
	event.raw_text = text
	event.message = Row(message=text, text=text, out=False, fwd_from=None, from_id=None)
	return event


# Every button the bot can show, with the function that must answer it.
BUTTONS = [
	(b'main_menu', start, 'start_handler'), (b'stop_all_processes', start, 'stop_all_handler'),
	(b'toggle_script', start, 'toggle_script_handler'), (b'refresh_dashboard', start, 'refresh_handler'),
	(b'close_notif', start, 'close_notif_handler'), (b'guide:open', guide, 'handle'),
	(b'user_auth', auth, 'auth_start'), (b'user_logout', auth, 'logout_handler'),
	(b'settings_warnings', settings, 'warnings'), (b'language_menu', settings, 'select_language'),
	(b'language_ar', settings, 'select_language'), (b'language_en', settings, 'select_language'),
	(b'user_settings', settings, 'settings_dashboard'), (b'settings_random', settings, 'settings_toggle'),
	(b'settings_status', settings, 'settings_toggle'), (b'settings_repeat_list', settings, 'settings_toggle'),
	(b'settings_mute_reply', settings, 'settings_toggle'), (b'settings_keep_online', settings, 'settings_toggle'),
	(b'settings_interval', settings, 'ask_interval'),
	(b'settings_block_transfer', block_transfer, 'toggle_block_transfer'),
	(b'transfer_ok_' + b'a' * 16, ownership, 'acknowledge'),
	(b'user_lists', lists, 'lists_dashboard'), (b'lists_ready', lists, 'view_ready_lists'),
	(b'lists_custom', lists, 'view_custom_lists'), (b'lists_create_ready', lists, 'create_list_start'),
	(b'lists_custom_create', lists, 'create_list_start'), (b'list_save', lists, 'save_list'),
	(b'list_save_partial', lists, 'save_list'), (b'list_manage_4', lists, 'manage_list'),
	(b'list_append_4', lists, 'append_to_list_start'), (b'list_select_4', lists, 'select_list'),
	(b'list_delete_4', lists, 'delete_list'), (b'list_items_4', list_contents, 'open_items'),
	(b'list_item_4_1_' + b'a' * 12, list_contents, 'view_item'), (b'list_drop_4_1_' + b'a' * 12, list_contents, 'drop_item'),
	(b'owner_members', members, 'members_dashboard'), (b'member_add', members, 'add_member_start'),
	*((f'member_{action}_7'.encode(), members, 'member_manage')
		for action in ('show', 'reset', 'perms', 'remove', 'pause', 'resume', 'purge', 'confirm')),
	(b'member_perm_7_mute_reply', members, 'member_manage'),
	(b'member_confirm_7_' + b'0' * 24, members, 'member_manage'),
	(b'owner_commands', commands, 'commands_dashboard'), (b'cmd_deletes', commands, 'deletes_dashboard'), (b'cmd_ask_lists', commands, 'commands_ask'),
	(b'mute_dashboard', mute, 'mute_dashboard'), (b'mute_clear_all', mute, 'clear_all_muted'),
	(b'mute_remove_4', mute, 'remove_muted'), (b'mute_group_yes_a1', mute, 'group_confirm'),
	(b'mute_group_no_a1', mute, 'group_confirm'),
	(b'report_start', flow, 'start_report_flow'), (b'report_opt_' + b'a' * 12 + b'_0', flow, 'choose'),
	(b'report_skip_' + b'a' * 12, flow, 'skip'), (b'report_stop', flow, 'stop'),
	(b'monitor_dashboard', monitor, 'monitor_dashboard'), (b'monitor_manage_4', monitor, 'manage_user_dashboard'),
	(b'monitor_toggle_4', monitor, 'toggle_monitor_status'), (b'monitor_delete_4', monitor, 'delete_monitored_user'),
	(b'monitor_add', monitor, 'add_monitor_start'), (b'delnotif', monitor_notices, 'delete_notification'),
	(b'advanced_menu', advanced, 'handle'),
]
FORMS = [
	('auth_phone', auth, 'auth_input'), ('auth_code', auth, 'auth_input'), ('auth_password', auth, 'auth_input'),
	('settings_interval', settings, 'set_interval'), ('list_ask_name', lists, 'create_list_process'),
	('list_ask_content', lists, 'create_list_process'), ('member_add', members, 'add_member_process'),
	('cmds_edit_lists', commands, 'commands_process'), (REPORT_LINKS, flow, 'handle_links_input'),
	(REPORT_COMMENT, flow, 'comment'), ('monitor_add', monitor, 'add_monitor_process'), ('guide_edit', guide, 'receive'),
	('backup_upload', advanced, 'receive'), ('backup_bind', advanced, 'receive'),
]
JOBS = [(health, 'monitor'), (health, 'network'), (backups, 'scheduler'), (profile, 'sync'), (monitor, 'names'),
	(recovery, 'janitor')]


class Service(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(chdir(self.root))
		self.enterContext(patch.multiple(ui, user_states={}, user_data={}, touched={}, last_messages={}))
		self.enterContext(patch.multiple(permissions, restricted=set(), member_restricted=set(), loaded_store=None))
		self.enterContext(patch.object(i18n, 'english_users', set()))
		self.enterContext(patch.object(recovery, 'rescue', False))
		self.enterContext(patch.dict(os.environ, BACKUP_PASSWORD=''))
		self.enterContext(patch.multiple(client_events, owner_hooks={}, member_hooks={}))
		self.addCleanup(os.umask, os.umask(0o077))
		self.resumed = self.enterContext(patch.object(sessions, 'start_session', AsyncMock()))
		self.setup_logging = self.enterContext(patch.object(main, 'setup_logging'))
		self.jobs = {name: self.enterContext(patch.object(module, name, AsyncMock())) for module, name in JOBS}
		self.addAsyncCleanup(db.close_pool)
		self.bot = Bot()

	async def serve(self, check=None):
		"""Run the real startup and shutdown around a check that sees the live service."""
		inspected = []

		async def running(bot):
			self.assertIs(bot, self.bot)
			await asyncio.sleep(0)
			if check:
				await check()
			inspected.append(True)
		with patch.object(main, 'TelegramClient', return_value=self.bot) as client, patch.object(main, 'serve', running):
			await main.main()
		self.assertTrue(inspected, 'The service never started')
		return client

	async def test_non_member_is_stopped_before_any_feature(self):
		async def check():
			with patch.object(settings, 'settings_dashboard', AsyncMock()) as screen:
				await self.bot.deliver(click(b'user_settings', 77), events.CallbackQuery)
				screen.assert_not_awaited()
				self.assertEqual(self.bot.send_message.await_args.args, (77, i18n.text(77, 'start.inactive')))
				await db.execute('UPDATE users SET is_paused=1 WHERE user_id=2')
				await self.bot.deliver(click(b'user_settings'), events.CallbackQuery)
				screen.assert_not_awaited()
				self.assertEqual(self.bot.send_message.await_args.args, (2, i18n.text(2, 'start.paused')))
				await db.execute('UPDATE users SET is_paused=0 WHERE user_id=2')
				await self.bot.deliver(click(b'user_settings'), events.CallbackQuery)
				screen.assert_awaited_once()
			ui.set_state(77, 'list_ask_name')
			with patch.object(lists, 'create_list_process', AsyncMock()) as form:
				await self.bot.deliver(write('name', 77), events.NewMessage)
				form.assert_not_awaited()
			self.assertIsNone(ui.get_state(77))
		await self.serve(check)

	async def test_every_button_reaches_its_function_once(self):
		async def check():
			targets = {(module, name) for _, module, name in BUTTONS}
			with patch.object(permissions, 'require', AsyncMock(return_value=True)):
				spies = {target: self.enterContext(patch.object(*target, AsyncMock())) for target in targets}
				for data, module, name in BUTTONS:
					with self.subTest(data=data):
						for spy in spies.values():
							spy.reset_mock()
						event = click(data)
						await self.bot.deliver(event, events.CallbackQuery)
						called = [target for target, spy in spies.items() if spy.await_count]
						self.assertEqual(called, [(module, name)])
						spies[module, name].assert_awaited_once()
						self.assertEqual(spies[module, name].await_args.args[:2], (event, self.bot))
				# نعم ولا يصلان للدالة نفسها، والفرق في القرار الممرَّر وحده.
				group = spies[mute, 'group_confirm']
				for data, decision in ((b'mute_group_yes_a1', True), (b'mute_group_no_a1', False)):
					await self.bot.deliver(click(data), events.CallbackQuery)
					self.assertIs(group.await_args.args[2], decision)
				for spy in spies.values():
					spy.reset_mock()
				for data in (b'member_show_x', b'member_confirm_7_short', b'report_opt_bad_0', b'settings_unknown',
						b'language_fr', b'transfer_ok_123', b'unknown'):
					await self.bot.deliver(click(data), events.CallbackQuery)
				self.assertFalse([target for target, spy in spies.items() if spy.await_count])
		await self.serve(check)

	async def test_every_form_reads_only_its_own_state(self):
		async def check():
			targets = {(module, name) for _, module, name in FORMS}
			with patch.object(permissions, 'require', AsyncMock(return_value=True)):
				spies = {target: self.enterContext(patch.object(*target, AsyncMock())) for target in targets}
				for state, module, name in [*FORMS, (None, None, None), ('unrelated', None, None)]:
					with self.subTest(state=state):
						for spy in spies.values():
							spy.reset_mock()
						ui.set_state(2, state)
						event = write('sample')
						await self.bot.deliver(event, events.NewMessage)
						called = [target for target, spy in spies.items() if spy.await_count]
						self.assertEqual(called, [(module, name)] if module else [])
						if module:
							self.assertEqual(spies[module, name].await_args.args, (event, self.bot))
				with patch.object(start, 'start_handler', AsyncMock()) as home:
					for text, expected in (('/start', 1), ('/start ref', 1), ('/started', 0), ('hi /start', 0)):
						home.reset_mock()
						await self.bot.deliver(write(text), events.NewMessage)
						self.assertEqual(home.await_count, expected, text)
		await self.serve(check)

	async def test_startup_loads_saved_policy_then_runs_and_releases_everything(self):
		await db.execute("INSERT INTO restricted_features(feature) VALUES ('monitor')")
		await models.update_settings(2, language='en')
		stale = backups.directory() / 'bunny-save-12345678'
		stale.mkdir(parents=True)

		async def check():
			self.assertEqual(permissions.restricted, {'monitor'})
			self.assertEqual(i18n.language(2), 'en')
			self.assertFalse(stale.exists())
			self.assertEqual(event_info.bot_id, 99)
			self.assertIs(sessions.bot_client, self.bot)
			for name, job in self.jobs.items():
				self.assertEqual(job.call_count, 1, name)
			self.assertEqual({call.args[0] for call in self.resumed.await_args_list}, {1, 2})
		with patch.multiple(config, BOT_TOKEN='fixture', API_ID=5, API_HASH='hash'):
			client = await self.serve(check)
		client.assert_called_once_with('bot_session', 5, 'hash', sequential_updates=False)
		self.setup_logging.assert_called_once_with()
		self.assertEqual(self.bot.log, [('start', 'fixture'), ('disconnect', True)])
		self.assertIsNone(sessions.bot_client)
		self.assertIsNone(event_info.bot_id)
		self.assertIsNone(db.pool)

	async def test_saved_command_conflict_is_reported_once_to_owner(self):
		await models.update_commands(mute_keyword='same', unmute_keyword='same')
		await self.serve()
		self.bot.send_message.assert_awaited_once()
		self.assertEqual(self.bot.send_message.await_args.args, (1, i18n.text(1, 'owner.command_conflict', commands='«same»')))
		self.bot.send_message.reset_mock()
		await models.update_commands(unmute_keyword='other')
		self.bot.handlers.clear()
		await self.serve()
		self.bot.send_message.assert_not_awaited()

	async def test_lost_connection_during_startup_still_cleans_up(self):
		self.bot.connected = False
		with self.assertRaises(ConnectionError):
			await self.serve()
		self.assertEqual(self.bot.log[-1], ('disconnect', True))
		self.assertIsNone(sessions.bot_client)
		self.assertIsNone(db.pool)

	async def test_recovered_startup_clears_the_incident(self):
		incident = AsyncMock()
		with patch.object(main.startup, 'initialize', AsyncMock(return_value=incident)) as initialize:
			await self.serve()
		initialize.assert_awaited_once_with(main.setup_logging)
		incident.recovered.assert_awaited_once_with()

	async def test_rescue_needs_original_key_and_offers_owner_panel_only(self):
		with patch.object(config, 'DB_PATH', str(self.root / 'absent.db')), patch.dict(os.environ, BACKUP_PASSWORD='x'):
			async def check():
				self.setup_logging.assert_called_once_with()
				with patch.object(advanced, 'panel', AsyncMock()) as panel, patch.object(start, 'start_handler') as home:
					await self.bot.deliver(write('/start', 2), events.NewMessage)
					panel.assert_not_awaited()
					await self.bot.deliver(write('/start', 1), events.NewMessage)
					panel.assert_awaited_once()
					home.assert_not_called()
				self.resumed.assert_not_awaited()
			await self.serve(check)
			with patch.object(main, 'TelegramClient') as client, patch.dict(os.environ, BUNNY_KEY_FILE=str(self.root / 'lost')):
				with self.assertRaises(FileNotFoundError):
					await main.main()
				client.assert_not_called()

	async def test_missing_or_invalid_database_never_starts_fresh(self):
		self.assertFalse(main.recovery_mode())
		with patch.object(config, 'DB_PATH', str(self.root / 'absent.db')):
			with self.assertRaisesRegex(SystemExit, 'Missing database'):
				main.recovery_mode()
		with patch.object(config, 'DB_PATH', str(self.root)), self.assertRaisesRegex(SystemExit, 'Empty database'):
			main.recovery_mode()


class Shutdown(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.bot = Bot()

	async def test_sessions_and_downloads_are_released(self):
		stopped = AsyncMock(side_effect=[OSError, None])
		with (patch.object(sessions, 'tracked_users', return_value=[2, 3]), patch.object(sessions, 'stop_session', stopped),
				patch.object(draft_downloads, 'stop_all', AsyncMock()) as downloads,
				patch.object(linking, 'close', AsyncMock()) as links, patch.object(list_notices, 'close', AsyncMock()) as notices):
			await main.cleanup_sessions()
		# فشل حساب واحد لا يمنع إيقاف الحساب التالي.
		self.assertEqual([call.args[0] for call in stopped.await_args_list], [2, 3])
		for released in (downloads, links, notices):
			released.assert_awaited_once_with()

	async def test_drain_waits_for_owner_work_then_cancels_the_rest(self):
		finished, forever = asyncio.Event(), asyncio.Event()

		async def quick():
			await asyncio.sleep(0)
			finished.set()

		async def failing():
			raise OSError

		background = asyncio.create_task(forever.wait())
		slow = asyncio.create_task(forever.wait())
		short = asyncio.create_task(quick())
		broken = asyncio.create_task(failing())
		self.bot.active = {1: slow, 3: broken}
		with patch.object(backup_job, 'jobs', {short}):
			late = await main.drain(self.bot, [background], .05, asyncio.get_running_loop().time() + 5)
		self.assertEqual(late, set())
		self.assertTrue(finished.is_set())
		self.assertTrue(background.cancelled())
		self.assertTrue(slow.cancelled())
		self.assertFalse(short.cancelled())

	async def test_late_protected_job_is_awaited_and_discarded_after(self):
		release = asyncio.Event()

		async def protected():
			try:
				await asyncio.Event().wait()
			except asyncio.CancelledError:
				await release.wait()
		job = asyncio.create_task(protected())
		await asyncio.sleep(0)
		asyncio.get_running_loop().call_later(.3, release.set)
		with patch.object(recovery, 'discard') as discard, patch.object(main, 'cleanup_sessions', AsyncMock()) as clean:
			discard.side_effect = lambda: self.assertTrue(job.done())
			await main.shutdown(self.bot, [job], budget=2)
		discard.assert_called_once_with()
		clean.assert_awaited_once_with()
		self.assertTrue(job.done())

	async def test_work_beyond_the_budget_is_cancelled(self):
		ignored = []

		async def stubborn():
			while len(ignored) < 2:
				try:
					await asyncio.Event().wait()
				except asyncio.CancelledError:
					ignored.append(True)
		job = asyncio.create_task(stubborn())
		await asyncio.sleep(0)
		with patch.object(main, 'cleanup_sessions', AsyncMock()):
			await main.shutdown(self.bot, [job], budget=.5)
		self.assertTrue(job.done())
		self.assertEqual(len(ignored), 2)

	@unittest.skipIf(os.name == 'nt', 'POSIX signal')
	async def test_service_stops_on_sigterm_and_removes_the_handler(self):
		waiting = asyncio.Event()

		class Connected:
			async def run_until_disconnected(self):
				waiting.set()
				await asyncio.Event().wait()
		service = asyncio.create_task(main.serve(Connected()))
		await waiting.wait()
		os.kill(os.getpid(), signal.SIGTERM)
		await asyncio.wait_for(service, 3)
		loop = asyncio.get_running_loop()
		self.assertFalse(loop.remove_signal_handler(signal.SIGTERM))


class Entry(unittest.TestCase):
	def test_run_settles_a_pending_restore_before_storage(self):
		order = []
		for pending in (None, {'phase': 'files'}):
			order.clear()
			with (patch.object(restore, 'read_marker', return_value=pending),
					patch.object(main.startup, 'restore_report', AsyncMock(side_effect=lambda: order.append('restore'))),
					patch('utils.install_storage.prepare_storage', side_effect=lambda first: order.append(('storage', first))),
					patch.object(main, 'main', AsyncMock(side_effect=lambda: order.append('main'))),
					patch.object(logger, 'close', side_effect=lambda: order.append('log'))):
				main.run(True)
			self.assertEqual(order, [*(['restore'] if pending else []), ('storage', True), 'main', 'log'])

	def test_logs_close_when_startup_fails(self):
		with (patch.object(restore, 'read_marker', return_value={}), patch.object(logger, 'close') as close,
				patch.object(main.startup, 'restore_report', AsyncMock(side_effect=ValueError)),
				patch('utils.install_storage.prepare_storage') as storage, self.assertRaises(ValueError)):
			main.run(False)
		storage.assert_not_called()
		close.assert_called_once_with()
