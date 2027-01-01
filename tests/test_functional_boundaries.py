"""Small, deterministic fixtures. No Telegram connection, real messages or recipients."""
import asyncio
import json
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, Mock, patch

from telethon import types, TelegramClient
from database import models
from handlers.user import kick_all, sending_task
from handlers.user import item_sender, list_cycle
from handlers.user.delete import commands, engine
from handlers.user.delete.progress import Progress
from managers import process_manager as jobs
from tests.support import Case
from tests.test_operations import History
from utils import localization as i18n


class LocalPreview(Case):
	async def test_f42_order_and_copy(self):
		original = ['one', 'two', 'three']
		settings = await models.get_settings(2)
		for random_order in (False, True):
			with self.subTest(random_order=random_order):
				seen = []
				complete = asyncio.Event()

				async def capture(client, chat, item, *args, **kwargs):
					seen.append(item)
					if len(seen) == 4:
						complete.set()
						await asyncio.Event().wait()

				options = dict(settings, random_send=random_order)
				clock = Record(sleep=AsyncMock(side_effect=[None, None, None, asyncio.CancelledError()]))
				with patch.object(item_sender, 'send_item', capture), patch.object(sending_task, 'asyncio', clock), \
						patch.object(list_cycle, 'random', Record(shuffle=list.reverse)):
					await sending_task.start_sending_task(Record(client=None, chat_id=7), None, 2, options,
						original, loop_forever=True)
					try:
						await asyncio.wait_for(complete.wait(), 2)
					finally:
						await jobs.stop(2, 7)
				self.assertEqual(original, ['one', 'two', 'three'])
				order = original[::-1] if random_order else original
				self.assertEqual(seen, order + order[:1])

	async def test_f43_text_unchanged(self):
		item = {'type': 'text', 'content': 'مثال\nsecond'}
		before = item.copy()
		for left, right in [('', ''), ('[', ''), ('', ']'), ('[', ']')]:
			client = AsyncMock()
			await item_sender.send_item(client, 7, item, left, right)
			client.send_message.assert_awaited_once_with(7, left + before['content'] + right, reply_to=None, parse_mode=None)
			self.assertEqual(item, before)

	async def test_literal_links_and_mentions(self):
		client = AsyncMock()
		client.get_entity.return_value = Record(first_name='😀[x]')
		parser = TelegramClient(None, 123, 'offline')
		parser.get_input_entity = AsyncMock(return_value=types.InputPeerUser(12, 1))
		literal = 'https://example.org/a__test__b **example**'
		for uid in (None, 12):
			await item_sender.send_item(client, 7, literal, mention_id=uid)
			call = client.send_message.await_args
			text, entities = await parser._parse_message_text(call.args[1], call.kwargs['parse_mode'])
			self.assertEqual(text, ('😀[x] ' if uid else '') + literal)
			self.assertEqual(len(entities), int(bool(uid)))
			if uid:
				self.assertIsInstance(entities[0], types.InputMessageEntityMentionName)
				self.assertEqual(entities[0].length, 5)

	async def test_command_extraction_uses_the_original_text(self):
		# R13: الاستخراج من النص الأصلي بمطابقة حالة الأحرف، والبادئة تُستهلك كاملة قبل البحث عن اللاحقة.
		from handlers.user import active_list, start_cmd
		captured = {}
		async def fake_start(event, reply_to, user_id, settings, items, prefix, suffix, **kw):
			captured["prefix"], captured["suffix"] = prefix, suffix
		event = Record(chat_id=7, sender_id=2, message=Record(id=5, reply_to_msg_id=None), delete=AsyncMock())
		settings = {"active_list_id": 1, "reply_status": "continuous", "random_send": False}
		with patch.object(active_list.models, "get_list", AsyncMock(return_value={"content": json.dumps(["a"])})), \
			patch.object(active_list.permissions, "list_allowed", AsyncMock(return_value=True)), \
			patch.object(start_cmd, "start_sending_task", fake_start):
			await start_cmd.process_start_command(event, 2, "start[Ab//C/D]", "START[Ab//C/D]", "start", "[", "]", settings)
		self.assertEqual(captured["prefix"], "Ab/C/D")
		self.assertEqual(captured["suffix"], "")
	async def test_f48_identity_and_revocation(self):
		client = AsyncMock()
		client.get_entity.return_value = Record(first_name='Fixture')
		await item_sender.send_item(client, 7, 'preview', mention_id=12)
		client.get_entity.assert_awaited_once_with(12)
		call = client.send_message.await_args
		self.assertEqual(call.args, (7, 'Fixture preview'))
		text, entities = call.kwargs['parse_mode'](call.args[1])
		self.assertEqual(text, 'Fixture preview')
		self.assertEqual((entities[0].user_id, entities[0].length), (12, 7))
		client.reset_mock()
		await item_sender.send_item(client, 7, 'preview', mention_id=12, valid=lambda: False)
		client.send_message.assert_not_awaited()
		await item_sender.send_item(client, 7, 'preview')
		client.send_message.assert_awaited_once_with(7, 'preview', reply_to=None, parse_mode=None)

	async def test_f47_stop_during_wait(self):
		from handlers.user import repeat_cmd
		waiting = asyncio.Event()
		gate = asyncio.Event()

		async def wait_for_cancel(*args):
			waiting.set()
			await gate.wait()

		event = Record(chat_id=7, message=Record(reply_to_msg_id=None), client=AsyncMock(), delete=AsyncMock())
		with patch.object(sending_task, 'asyncio', Record(sleep=wait_for_cancel)):
			await repeat_cmd.process_repeat_command(event, 2, 'repeat fixture', 'repeat fixture',
				'repeat', await models.get_settings(2))
			await asyncio.wait_for(waiting.wait(), 2)
			task = jobs.active_processes[2][7]
			event.client.send_message.assert_awaited_once()
			await jobs.stop(2, 7)
			self.assertTrue(task.done())
			self.assertFalse(jobs.is_running(2, 7))
			gate.set()
			await asyncio.sleep(0)
			event.client.send_message.assert_awaited_once()


class Protection(Case):
	async def test_f61_do_not_cross_boundaries(self):
		await models.toggle_excluded_messages(10, [8])
		for text, reply, expected in [('delete 3', None, [9, 7]), ('delete', 6, [9, 7, 6])]:
			with self.subTest(text=text):
				client = History(12)
				if reply:
					for mid in (6, 7, 8, 9):
						client.data[mid].sender_id = 5
				# R01: شكل حدث حقيقي — الردّ يُحلّ صاحبه، فلا يسقط المسار إلى حذف بلا تقييد.
				event = Record(client=client, chat_id=10, delete=AsyncMock(),
					message=Record(id=10, message=text, reply_to_msg_id=reply),
					get_reply_message=AsyncMock(return_value=Record(sender_id=5) if reply else None))
				with patch.object(engine, 'send_notification'), patch.object(jobs, 'send_notification'):
					self.assertTrue(await commands.process_delete_command(event, 2, {}, True))
					await asyncio.wait_for(jobs.active_processes[2][10], 2)
					await asyncio.sleep(0)
				self.assertEqual(client.targets(), expected)

	async def test_f65_summary_matches_received_events(self):
		for size in (81, 1541):
			with self.subTest(size=size):
				progress = Progress('test', 10)
				ids = list(range(1, size + 1))
				progress.begin(ids)
				await progress.update(Record(chat_id=11, deleted_ids=ids))
				self.assertEqual((progress.deleted, progress.unknown), (0, size))
				self.assertIn(i18n.text(2, 'delete.unknown', count=size), progress.summary(user_id=2))
				await progress.update(Record(chat_id=10, deleted_ids=ids[:-1] + [1]))
				self.assertEqual((progress.deleted, progress.unknown), (size - 1, 1))
				await progress.update(Record(chat_id=10, deleted_ids=ids))
				self.assertEqual((progress.deleted, progress.unknown), (size, 0))
				self.assertFalse(progress.pending)
				self.assertIn(i18n.text(2, 'delete.confirmed', count=size), progress.summary(user_id=2))

	async def test_f66_deny_without_rights(self):
		client = AsyncMock()
		client.iter_participants = Mock()
		client.get_permissions.return_value = Record(is_creator=False, ban_users=False)
		event = Record(client=client, chat_id=7, get_chat=AsyncMock(return_value=object.__new__(types.Chat)))
		with patch.object(kick_all, 'send_notification') as notice:
			await kick_all.handle_kickall(event, 2)
		notice.assert_awaited_once_with(2, i18n.text(2, 'kickall.no_permission'), group='kick')
		client.iter_participants.assert_not_called()
		client.assert_not_awaited()

	async def test_f66_exempt_accounts(self):
		async def exempt(chat):
			yield Record(id=2, bot=False)
			yield Record(id=3, bot=True)

		client = AsyncMock()
		client.get_me.return_value = Record(id=2)
		client.get_permissions.return_value = Record(is_creator=True)
		client.iter_participants = Mock(side_effect=exempt)
		event = Record(client=client, chat_id=7, get_chat=AsyncMock(return_value=object.__new__(types.Chat)))
		with patch.object(kick_all, 'send_notification', return_value=None), patch.object(kick_all, 'finish') as finish, \
				patch.object(kick_all.confirmation, 'in_bot', AsyncMock(return_value=Record(id=5))):
			await kick_all.handle_kickall(event, 2)
		client.iter_participants.assert_called_once()
		client.assert_not_awaited()
		finish.assert_awaited_once_with(2, Record(id=5), i18n.text(2, 'kickall.done', chat='7', kicked=0, skipped=2, before='?', after='?'))
