import asyncio
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch
from telethon import types
from database import models
from managers import client_events, keywords, process_manager as manager
from managers import event_info
from handlers.user.delete import commands
from handlers.user import stop_cmd, interaction_reply, settings
from handlers.owner import commands as owner
from tests.support import Case
from utils import localization as i18n, ui

def event(text, chat_id=6):
	message = Record(id=20, chat_id=chat_id, message=text, reply_to_msg_id=None)
	return Record(message=message, id=20, sender_id=2, chat_id=chat_id, out=True, is_group=False, client=AsyncMock(), delete=AsyncMock())

class Commands(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.notice = self.enterContext(patch.object(manager, 'send_notification', AsyncMock()))
		self.addCleanup(commands.forget, (2, 6))

	async def test_cross(self):
		for word in ('delete', 'delete 2', 'delstart', 'delend', 'delexclude', 'delme'):
			m = types.Message(id=13, peer_id=types.PeerChannel(1234567890), out=True, message=word,
				reply_to=types.MessageReplyHeader(reply_to_peer_id=types.PeerChannel(1234567891), reply_to_msg_id=2))
			e = event(word, m.chat_id)
			e.message = m
			with patch.object(commands, 'send_notification', AsyncMock()) as send:
				await commands.process_delete_command(e, 2, {}, True)
				send.assert_awaited_once_with(2, 'يجب الرد على رسالة من نفس المحادثة.', group='delete')
			e.delete.assert_not_awaited()
			self.assertFalse(manager.is_running(2, m.chat_id))
			self.assertNotIn((2, m.chat_id), commands.range_starts)
			m.reply_to.reply_to_peer_id = m.peer_id
			self.assertFalse(commands.external_reply(e))

	async def test_conflict(self):
		e = Record(sender_id=1, message=Record(text='delete 2\nstop'), delete=AsyncMock(), client=AsyncMock())
		ui.set_state(1, 'cmds_edit_lists')
		self.addCleanup(ui.set_state, 1, None)
		with patch.object(owner, 'send_or_edit', AsyncMock()) as send:
			await owner.commands_process(e, None)
			self.assertEqual(send.await_args.args[2], 'هذا الامر مستخدم مسبقا')
		self.assertEqual((await models.get_commands())['start_keyword'], 'start')
		await models.update_commands(start_keyword='delete 2')
		await client_events._handle_message(event('delete 2'), 2)
		self.assertFalse(manager.active_processes)
		self.assertEqual((await models.get_commands())['start_keyword'], 'delete 2')

	async def test_patterns(self):
		cmds = await models.get_commands()
		for word in ('DELME 9', 'delete ٢', 'start_abc', 'Repeat test', 'منشن 4'):
			self.assertTrue(keywords.conflicts(dict(cmds, kickall_keyword=word)))
		self.assertFalse(keywords.conflicts(dict(cmds, kickall_keyword='two words')))

	async def test_stop_before_dispatch(self):
		for word in ('repeat ok', 'start', 'منشن 7', 'kickall'):
			e = event(word)
			inside = asyncio.Event()
			async def delay():
				inside.set()
				await asyncio.Event().wait()
			e.delete.side_effect = delay
			await client_events._handle_message(e, 2)
			await asyncio.wait_for(inside.wait(), 1)
			with patch.object(stop_cmd, 'send_notification', AsyncMock()) as alert:
				await client_events._handle_message(event('stop'), 2)
				alert.assert_not_awaited()
			self.assertFalse(manager.is_running(2, 6))
			e.client.send_message.assert_not_awaited()
			e.client.kick_participant.assert_not_awaited()

	async def test_spaces(self):
		e = event('  repeat   ok\nnext ')
		await client_events._handle_message(e, 2)
		await manager.active_processes[2][6]
		await asyncio.sleep(0)
		self.assertEqual(e.client.send_message.await_args.args[1], '  ok\nnext ')
		self.assertEqual(manager.kinds[2, 6], 'send')

	async def test_mode(self):
		await models.add_list(2, 'list', ['hi'])
		await models.update_settings(2, active_list_id=1, reply_status='interaction')
		await client_events._handle_message(event('start'), 2)
		await manager.active_processes[2][6]
		with patch.object(settings, 'settings_dashboard', AsyncMock()):
			await settings.settings_toggle(Record(sender_id=2, data=b'settings_status'), None)
		await client_events._handle_message(event('start', 8), 2)
		await manager.active_processes[2][8]
		self.assertEqual(manager.kinds[2, 8], 'send')
		e = event('hello')
		e.sender_id = 8
		self.assertTrue(await interaction_reply.process_interaction_reply(e, 2))
		self.assertFalse(manager.is_running(2, 6))
		self.assertTrue(manager.is_running(2, 8))
		e.client.send_message.assert_awaited_once()

	async def test_range(self):
		await commands.process_delete_command(event('delstart'), 2, {}, True)
		entry = commands.range_starts[2, 6]
		self.assertEqual(entry[0], 20)
		self.assertAlmostEqual(entry[1].when() - asyncio.get_running_loop().time(), 900, delta=1)
		for i in range(10, 15):
			await manager.start(2, i, 'send', asyncio.sleep(30))
		await commands.process_delete_command(event('delend'), 2, {}, True)
		self.notice.assert_awaited_once_with(2, i18n.text(2, 'tasks.limit'), topic='tasks.limit', group='work')
		self.assertIs(commands.range_starts[2, 6], entry)
		await manager.stop(2, 10)
		with patch.object(commands, 'handle_delete_range', AsyncMock()) as run:
			await commands.process_delete_command(event('delend'), 2, {}, True)
			await manager.active_processes[2][6]
			run.assert_awaited_once()
		self.assertNotIn((2, 6), commands.range_starts)
		self.assertTrue(entry[1].cancelled())

	async def test_expired(self):
		commands.remember((2, 6), 9)
		first = commands.range_starts[2, 6][1]
		commands.remember((2, 6), 10)
		self.assertTrue(first.cancelled())
		loop = asyncio.get_running_loop()
		with patch.object(loop, 'time', return_value=loop.time() + 901), patch.object(commands, 'send_notification', AsyncMock()):
			await commands.process_delete_command(event('delend'), 2, {}, True)
		self.assertNotIn((2, 6), commands.range_starts)
		self.assertFalse(manager.active_processes)

	async def test_bot_and_forwarded_messages_never_dispatch(self):
		with patch.object(event_info, 'bot_id', 99), patch.object(models,'get_commands',AsyncMock()) as commands_read:
			for word in ('stop', 'start', 'delme', 'repeat a', 'kickall', 'mute'):
				for chat in (99, 6, 8):
					e = event(word, chat)
					if chat == 6:
						e.message.fwd_from = Record()
					if chat == 8:
						e.chat = Record(bot=True)
					await client_events._handle_message(e, 2)
					e.delete.assert_not_awaited()
			commands_read.assert_not_awaited()

	async def test_inline_bot_message_dispatches_like_member(self):
		from managers import client_events
		from managers import event_info
		with patch.object(event_info, 'bot_id', 99), patch.object(models, 'get_commands', AsyncMock(return_value={})) as commands_read:
			e = event('start', 7)
			e.message.via_bot_id = 123
			await client_events._handle_message(e, 2)
		commands_read.assert_awaited()

	async def test_exact_field_count_and_forwarded_configuration(self):
		self.addCleanup(ui.set_state, 1, None)
		with patch.object(owner, 'send_or_edit', AsyncMock()), patch.object(models,'update_commands',AsyncMock()) as update:
			for action, fields in owner.COMMANDS.items():
				ui.set_state(1, 'cmds_edit_' + action)
				for count in (len(fields) - 1, len(fields) + 1):
					e = Record(sender_id=1, message=Record(text='x\n' * count), delete=AsyncMock())
					await owner.commands_process(e, None)
				e.message = Record(text='x\n' * len(fields), fwd_from=Record())
				await owner.commands_process(e, None)
			update.assert_not_awaited()
