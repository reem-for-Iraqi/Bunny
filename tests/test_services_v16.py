import asyncio
import os
from pathlib import Path
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch

from telethon import TelegramClient, errors, events, types
from telethon.sessions import StringSession

from database import models
from handlers.user import list_editor, mute, mute_cmd, mute_incoming, sending_task
from handlers.user.report import REPORT_LINKS, flow
from managers import process_manager, session_link, session_manager
from tests.support import Case
from utils import localization as i18n
from utils import ui


class Services(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.addCleanup(ui.set_state, 2, None)
		self.addAsyncCleanup(mute_incoming.clear_queues)

	async def test_silent_reconnect(self):
		await models.save_session(2, 'fake')
		await models.update_settings(2, keep_online=1, is_active=1)
		delays = []
		async def pause(seconds):
			delays.append(seconds)
			if len(delays) == 3:
				await models.update_settings(2, is_active=0)
		client = AsyncMock(side_effect=[errors.TimedOutError(None, 'timeout'), errors.TimeoutError(None), errors.FloodWaitError(None, capture=80)])
		with patch.object(session_link, 'make_client', return_value=client), patch.object(asyncio, 'sleep', pause):
			with patch.object(session_manager, 'send_notification', AsyncMock()) as send:
				await session_manager.watch(2)
				send.assert_not_awaited()
		self.assertEqual(delays, [0, 1, 80])
		self.assertEqual(client.disconnect.await_count, 3)
		self.assertEqual(await models.get_session(2), 'fake')

	async def test_links(self):
		for name, uid in [('c/123456789', 123456789), ('c/1234567890', 1234567890), ('example', 90)]:
			client = AsyncMock(return_value=types.ReportResultReported())
			client.get_input_entity.return_value = types.InputPeerChannel(uid, 42)
			with patch.object(session_manager, 'get_client', AsyncMock(return_value=client)), \
					patch.object(flow, 'screen', AsyncMock()), patch.object(flow, 'launch', AsyncMock()) as launch:
				ui.set_state(2, REPORT_LINKS, {'links': []})
				e = Record(sender_id=2, message=Record(text=f'https://t.me/{name}/55'), delete=AsyncMock())
				with self.assertRaises(events.StopPropagation):
					await flow.handle_links_input(e, None)
				# R08: تأكيد نهائي مبكر لمعرّف واحد ينهي بلا عامل ولا إرسال آخر.
				launch.assert_not_awaited()
				self.assertEqual(client.await_count, 1)
			self.assertEqual(client.await_args.args[0].peer.channel_id, uid)
			if name.startswith('c/'):
				client.get_input_entity.assert_any_await(types.PeerChannel(uid))

	async def test_wrong_destination(self):
		client = AsyncMock()
		with patch.object(session_manager, 'get_client', AsyncMock(return_value=client)), patch.object(flow, 'screen', AsyncMock()) as screen:
			for peer in (types.InputPeerUser(42, 5), types.InputPeerChannel(43, 5), None):
				client.get_input_entity.return_value = peer
				ui.set_state(2, REPORT_LINKS, {'links': []})
				e = Record(sender_id=2, message=Record(text='https://t.me/c/42/7'), delete=AsyncMock())
				with self.assertRaises(events.StopPropagation):
					await flow.handle_links_input(e, None)
			client.assert_not_awaited()
			screen.assert_awaited()

	async def test_preview(self):
		client = TelegramClient(StringSession(), 1, 'dummy')
		msg = types.Message(id=8, message='https://example.org', peer_id=types.PeerUser(2),
			media=types.MessageMediaWebPage(types.WebPageEmpty(8)))
		ui.set_state(2, 'list_ask_content', {'items': [], 'name': 'demo'})
		e = Record(sender_id=2, client=client, message=msg, delete=AsyncMock())
		with patch.object(list_editor, 'send_or_edit', AsyncMock()):
			await list_editor.create_list_process(e, client)
		self.assertEqual(ui.get_data(2)['items'], [{'type': 'text', 'content': msg.message}])

	async def test_partial_file(self):
		self.addCleanup(os.chdir, os.getcwd())
		os.chdir(self.root)
		async def download(message, file):
			Path(file).write_bytes(b'partial')
			raise OSError
		ui.set_state(2, 'list_ask_content', {'items': ['first'], 'name': 'demo'})
		msg = Record(text='', media=True, document=True, file=Record(ext='.jpg'))
		e = Record(sender_id=2, client=Record(download_media=download), message=msg, delete=AsyncMock())
		with patch.object(list_editor, 'send_or_edit', AsyncMock()) as screen:
			await list_editor.create_list_process(e, e.client)
			self.assertEqual(i18n.text(2, 'lists.failed'), screen.await_args.args[2])
		self.assertEqual(ui.get_data(2)['items'], ['first'])
		self.assertFalse(list(self.root.rglob('*.jpg')))

	async def test_missing(self):
		e = Record(client=AsyncMock(), chat_id=6)
		item = {'type':'voice', 'file_path':str(self.root / 'missing')}
		settings = await models.get_settings(2)
		for items, loop in (([item], True), ([item, 'next'], False)):
			with patch.object(asyncio, 'sleep', AsyncMock()):
				await sending_task.start_sending_task(e, None, 2, settings, items, loop_forever=loop)
				await asyncio.wait_for(process_manager.active_processes[2][6], 1)
		e.client.send_file.assert_not_awaited()
		e.client.send_message.assert_awaited_once_with(6, 'next', reply_to=None, parse_mode=None)

	async def test_unmute(self):
		await models.add_list(2, 'reply', ['a', 'b'])
		await models.update_settings(2, active_list_id=1, mute_reply=1)
		for method in ('command', 'panel', 'all'):
			await models.add_muted_user(2, 6, 'chat', 5, 'name')
			inside = asyncio.Event()
			async def delay(*args):
				inside.set()
				try:
					await asyncio.Event().wait()
				except asyncio.CancelledError:
					return Record(first_name='name')
			client = AsyncMock()
			client.get_entity.side_effect = delay
			e = Record(sender_id=5, chat_id=6, client=client, delete=AsyncMock())
			work = asyncio.create_task(mute_incoming.process_mute_incoming(e, 2))
			await asyncio.wait_for(inside.wait(), 1)
			if method == 'command':
				cmd = Record(chat_id=6, chat=None, message=Record(reply_to_msg_id=8), delete=AsyncMock(),
					get_reply_message=AsyncMock(return_value=Record(sender_id=5, sender=None)))
				await mute_cmd.process_mute_command(cmd, 2, 'unmute', 'mute', 'unmute')
			else:
				row = (await models.get_muted_users(2))[0]
				panel = Record(sender_id=2, data=f"mute_remove_{row['id']}".encode())
				with patch.object(mute, 'send_or_edit', AsyncMock()), patch.object(asyncio, 'sleep', AsyncMock()):
					await (mute.remove_muted if method == 'panel' else mute.clear_all_muted)(panel, None)
			await asyncio.wait_for(work, 1)
			client.send_message.assert_not_awaited()
			self.assertFalse(await models.is_user_muted(2, 6, 5))
			self.assertFalse(mute_incoming.pending or mute_incoming.checking)
