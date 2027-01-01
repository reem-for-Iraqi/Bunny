"""Check that actions stop safely when context changes after a user starts a flow."""

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, Mock, patch

from telethon import types

from database import models, vault
from handlers.common import guide as editor
from handlers.owner import advanced, commands
from handlers.user import block_transfer, list_editor, lists, repeat_cmd, reply_target, stop_cmd
from handlers.user.delete import commands as deletion
from handlers.user.delete import tasks
from managers import access, client_events, command_router, event_info, linking, permissions
from managers import process_manager as jobs
from tests import test_functional_ui as screens
from tests.test_events import notice
from utils import guide, install_storage, setup_env, ui
from utils import localization as lang


class GuardPaths(screens.ScreenCase):
	async def test_no_reply_to_wrong_speaker_or_chat(self):
		for result in (Row(chat_id=7, id=15, sender_id=10), Row(chat_id=8, id=15, sender_id=9)):
			self.bot.get_messages.side_effect = [None, [result]]
			with self.assertRaises(ValueError):
				await reply_target.resolve(self.bot, 2, 7, 12, 9)
		self.bot.get_messages.side_effect = [Row(chat_id=7, id=12, sender_id=10)]
		with self.assertRaises(ValueError):
			await reply_target.resolve(self.bot, 2, 7, 12, 9)
		self.bot.send_message.assert_not_awaited()

	async def test_repeat_requires_message_and_known_reply_target(self):
		event = screens.event()
		event.chat_id = 7
		event.message.reply_to_msg_id = 5
		event.get_reply_message = AsyncMock(side_effect=ValueError)
		for text, expected in [('other', False), ('repeat hello', True), ('repeat', True)]:
			event.message.reply_to_msg_id = None if text == 'repeat' else 5
			self.assertEqual(
				await repeat_cmd.process_repeat_command(event, 2, text, text, 'repeat', {}), expected
			)
		self.assertFalse(jobs.is_running(2, 7))

	async def test_stop_in_idle_chat_and_failed_command_cleanup(self):
		event = Row(chat_id=7, delete=AsyncMock(side_effect=OSError))
		with patch.object(stop_cmd, 'send_notification') as notify:
			await stop_cmd.process_stop_command(event, 2, 'stop', 'stop')
			notify.assert_awaited_once()
			await jobs.start(2, 7, 'send', asyncio.sleep(30))
			await stop_cmd.process_stop_command(event, 2, 'stop', 'stop')
			self.assertFalse(jobs.is_running(2, 7))
			notify.assert_awaited_once()

	async def test_unavailable_album_or_missing_rights_prevent_delete(self):
		event = Row(chat_id=7, client=self.bot, delete=AsyncMock(side_effect=OSError))
		self.bot.get_entity.return_value = types.Channel(7, 'room', types.ChatPhotoEmpty(), None)
		self.bot.get_permissions.return_value = Row(is_creator=False, delete_messages=False)
		with patch.object(tasks, 'send_notification') as notify:
			await tasks.run_delete(event, 2, 3, 40)
			notify.assert_awaited_with(2, lang.text(2, 'delete.permission'), group='delete')
			event.delete.assert_not_awaited()
			self.bot.get_permissions.return_value.is_creator = True
			self.bot.get_messages.side_effect = ValueError
			await tasks.run_delete(event, 2, None, 40, edges=(40, 52))
			notify.assert_awaited_with(2, lang.text(2, 'delete.album'), group='delete')
			event.delete.assert_awaited_once()
		self.bot.delete_messages.assert_not_awaited()

	async def test_reply_delete_is_bounded_by_command(self):
		event = Row(
			chat_id=7,
			delete=AsyncMock(side_effect=OSError),
			message=Row(id=20, reply_to_msg_id=10, message='delete'),
		)
		event.get_reply_message = AsyncMock(return_value=Row(sender_id=9))
		with patch.object(deletion, 'handle_delete_range') as run:
			await deletion.process_delete_command(event, 2, {}, True)
			await jobs.active_processes[2][7]
			run.assert_awaited_once_with(event, 2, 10, 20, cmd_msg_id=20, target_id=9)
		event.message.message = 'delstart'
		try:
			await deletion.process_delete_command(event, 2, {}, True)
			self.assertEqual(deletion.range_starts[2, 7][0], 10)
			# R01: المستهدف والموضوع يُخزَّنان معاً مع الحدّ.
			self.assertEqual(deletion.range_targets[2, 7]['target'], 9)
		finally:
			deletion.forget((2, 7))

	async def test_service_notification_without_accessible_peer(self):
		await models.update_settings(2, block_transfer=1)
		event = Row(message=notice(), client=self.bot, get_input_chat=AsyncMock(side_effect=OSError))
		with (
			patch.object(block_transfer, 'critical') as alert,
			patch.object(block_transfer, 'send_notification') as notify,
		):
			await block_transfer.check_block_transfer(event, 2)
			alert.assert_awaited_once_with('owner.transfer_fault', 2)
			self.assertTrue(notify.await_args.kwargs['urgent'])
			event.message = notice(title='Unrelated announcement')
			await block_transfer.check_block_transfer(event, 2)
			notify.assert_awaited_once()
		self.bot.assert_not_awaited()

	async def test_commands_and_guide_reject_non_owner_edits(self):
		before = await models.get_commands()
		await commands.commands_ask(screens.event(2, b'cmd_ask_lists'), self.bot)
		await commands.commands_ask(screens.event(1, b'cmd_ask_unknown'), self.bot)
		await commands.commands_process(screens.event(2, text='unwanted'), self.bot)
		await editor.receive(Row(sender_id=2, is_private=True), self.bot)
		await editor.handle(Row(sender_id=1, is_private=False), self.bot)
		await editor.manage(screens.event(1), self.bot, ['edit', 'unknown', 'stop'])
		self.assertEqual(before, await models.get_commands())
		self.assertFalse(ui.user_states)
		self.bot.send_message.assert_not_awaited()

	async def test_guide_validation_and_safe_heading(self):
		with self.assertRaises(ValueError):
			await guide.save('en', 'missing', 'example')
		with self.assertRaises(ValueError):
			guide.bodies('unknown')
		self.assertEqual(guide.render_line('## <note>', {}), '<h3>&lt;note&gt;</h3>')
		before = await guide.pages('en', True)
		with self.assertRaisesRegex(ValueError, 'too long'):
			await guide.render('en', True, lang.messages['en']['guide'], draft=('stop', 'a' * 33000))
		self.assertEqual(before, await guide.pages('en', True))
		ui.set_state(1, 'guide_edit')
		await editor.receive(Row(sender_id=1, is_private=True, raw_text='/start'), self.bot)
		self.bot.send_message.assert_not_awaited()

	async def test_foreign_list_and_shared_list_restrictions(self):
		await models.add_list(1, 'private', ['one'])
		await models.add_list(1, 'shared', ['two'], is_ready=True)
		await lists.manage_list(screens.event(data=b'list_manage_1'), self.bot)
		await lists.append_to_list_start(screens.event(data=b'list_append_2'), self.bot)
		await list_editor.create_list_start(screens.event(data=b'lists_create_ready'), self.bot)
		self.assertFalse(ui.user_states)
		self.bot.send_message.assert_not_awaited()
		permissions.restricted.add('ready')
		with patch.object(ui, 'send_notification') as denied:
			self.assertFalse(await permissions.list_allowed(2, await models.get_list(2, 2)))
			denied.assert_awaited_once()
		self.assertFalse(await permissions.list_allowed(2, None))
		self.assertEqual(len(await models.get_lists(1)), 1)

	async def test_no_commit_if_append_target_deleted(self):
		await models.add_list(2, 'own', ['one'])
		await lists.append_to_list_start(screens.event(data=b'list_append_1'), self.bot)
		await list_editor.create_list_process(screens.event(text='more'), self.bot)
		save = ui.get_data(2)['save_button']
		await models.remove_list(1, 2)
		await list_editor.save_list(screens.event(data=save), self.bot)
		self.assertFalse(await models.get_lists(2))

	async def test_empty_draft_offers_no_save(self):
		await list_editor.create_list_start(screens.event(), self.bot)
		await list_editor.create_list_process(screens.event(text='notes'), self.bot)
		await list_editor.create_list_process(screens.event(text='  '), self.bot)
		self.assertNotIn('save_button', ui.get_data(2))
		self.assertFalse(await models.get_lists(2))

	async def test_user_removal_requires_confirmed_logout(self):
		await models.save_session(2, 'fixture')
		await models.add_list(2, 'notes', ['important'])
		with self.assertRaisesRegex(RuntimeError, 'Session still present'):
			await models.remove_user(2, require_signed_out=True)
		self.assertEqual(await models.get_session(2), 'fixture')
		self.assertEqual(len(await models.get_lists(2)), 1)
		self.assertTrue(await models.allowed(2))

	async def test_superseded_timer_and_disconnect_failure(self):
		client = AsyncMock()
		client.disconnect.side_effect = OSError
		timer = Mock()
		with (
			patch.object(linking, 'attempts', {2: dict(timer=timer, client=client)}),
			patch.object(linking, 'lifetime', 0),
		):
			ui.set_state(2, 'auth_password')
			await linking.expire(2)
			self.assertIn(2, linking.attempts)
			self.assertEqual(ui.get_state(2), 'auth_password')
			with self.assertLogs(level='WARNING'):
				await linking.close()
			timer.cancel.assert_called_once()
			self.assertFalse(linking.attempts)

	async def test_deny_start_after_policy_change(self):
		permissions.restricted.add('send')
		await models.update_settings(2, reply_status='continuous')
		with patch.object(ui, 'send_notification') as warn:
			await command_router.prepare_send(Row(chat_id=7), 2, 'start_keyword', {}, 'start', 'start')
			warn.assert_awaited_once()
			await command_router.prepare_send(Row(chat_id=7), 999, 'start_keyword', {}, 'start', 'start')
			warn.assert_awaited_once()
		self.assertFalse(jobs.is_running(2, 7))

	async def test_bot_and_forwarded_messages_are_not_commands(self):
		e = Row(chat_id=7, message=Row(fwd_from=True), out=True, sender_id=2)
		with patch.object(command_router, 'outgoing') as outgoing, patch.object(event_info, 'bot_id', 7):
			await client_events.user_message_handler(e, 2)
			await client_events._handle_message(e, 2)
			e.chat_id = 8
			await client_events._handle_message(e, 2)
			outgoing.assert_not_awaited()

	async def test_unapproved_start_and_close_do_not_change_user(self):
		await models.remove_user(2)
		event = Row(sender_id=2, is_private=True, raw_text='/start')
		await access.authorize(event)
		self.assertIsNone(await models.get_user(2))
		await advanced.receive(event, self.bot)
		self.bot.send_message.assert_not_awaited()

	async def test_invalid_setup_never_overwrites_files(self):
		path = Path('.env')
		path.mkdir()
		with self.assertRaisesRegex(SystemExit, 'Invalid'):
			setup_env.configure()
		path.rmdir()
		path.write_bytes(b'LOCAL=changed')
		with self.assertRaisesRegex(SystemExit, 'changed'):
			setup_env.save({'LOCAL': 'new'}, original=b'LOCAL=old')
		self.assertEqual(path.read_bytes(), b'LOCAL=changed')
		install_storage.SETUP_PENDING.parent.mkdir(exist_ok=True, parents=True)
		install_storage.SETUP_PENDING.write_text('other', encoding='utf8')
		with self.assertRaisesRegex(SystemExit, 'key path'):
			install_storage.prepare_storage(False)
		self.assertTrue(install_storage.SETUP_PENDING.exists())

	async def test_invalid_key_rejected_without_replacing_original(self):
		old = vault.key_path().read_bytes()
		with patch.dict(os.environ, BUNNY_KEY_FILE=str(self.root / 'other')):
			vault.key_path().write_bytes(b'bad')
			with self.assertRaisesRegex(ValueError, 'Invalid Bunny key'):
				vault.cipher()
		self.assertEqual(old, vault.key_path().read_bytes())
