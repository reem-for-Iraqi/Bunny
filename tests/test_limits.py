"""البنود 172 و174 و176 و193: حدود الانتظار والملفات بعميل وهمي وملفات مؤقتة."""
import asyncio
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, Mock, patch

from telethon import errors

from handlers.user import list_albums, list_cycle, list_media, upload_limits
from handlers.user import list_editor as editor
from handlers.user import sending_task as sender
from managers import limits
from tests.support import Case
from utils import localization as i18n
from utils import ui

MB = 1024 * 1024
FREE = upload_limits.free


def flood(seconds, kind=errors.FloodWaitError):
	return kind(None, capture=seconds)


class Waiting(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.notice = self.enterContext(patch.object(sender, 'send_notification', AsyncMock()))
		self.pause = self.enterContext(patch.object(limits.asyncio, 'sleep', AsyncMock()))
		self.client = Mock(send_message=AsyncMock(), get_entity=AsyncMock(return_value=Row(title='غرفة')), is_connected=Mock(return_value=True))

	async def run_list(self, items, results, forever=False):
		self.client.send_message.side_effect = results
		await sender.task_loop(self.client, 7, 2, items, '', '', forever, None, None, None, False, .5)
		return [call.args[1] for call in self.client.send_message.await_args_list]

	def reason(self, **values):
		return i18n.text(2, 'tasks.send_stopped', chat='غرفة', **values)

	async def test_short_waits_are_silent_and_resend_the_same_item(self):
		sent = await self.run_list(['a', 'b'], [flood(900), None, flood(5, errors.SlowModeWaitError), flood(3, errors.FloodPremiumWaitError), None])
		self.assertEqual(sent, ['a', 'a', 'b', 'b', 'b'])
		self.assertEqual([call.args[0] for call in self.pause.await_args_list], [901, .5, 6, 4, .5])
		self.notice.assert_not_awaited()

	async def test_wait_above_the_limit_stops_once_with_its_time(self):
		for seconds, time in ((901, '16 دقيقة'), (3600, '1 ساعة'), (7201, '2 ساعة و1 دقيقة')):
			self.client.send_message.reset_mock()
			self.notice.reset_mock()
			sent = await self.run_list(['a', 'b'], [flood(seconds)])
			self.assertEqual(sent, ['a'])
			self.notice.assert_awaited_once_with(2, self.reason(reason=i18n.text(2, 'tasks.reason_wait', time=time)), group='work')
		self.pause.assert_not_awaited()

	async def test_lost_write_permission_stops_with_its_reason(self):
		for problem in (errors.ChatWriteForbiddenError(None), errors.UserBannedInChannelError(None), errors.ChannelPrivateError(None), errors.ChatAdminRequiredError(None)):
			self.notice.reset_mock()
			await self.run_list(['a', 'b'], [problem])
			self.notice.assert_awaited_once_with(2, self.reason(reason=i18n.text(2, 'tasks.reason_rights')), group='work')

	async def test_three_timeouts_in_a_row_stop_without_resending(self):
		sent = await self.run_list(['a', 'b'], [TimeoutError(), TimeoutError(), None, errors.TimedOutError(None, 'x'), TimeoutError(), TimeoutError()], True)
		self.assertEqual(sent, ['a', 'b', 'a', 'b', 'a', 'b'])
		self.notice.assert_awaited_once_with(2, self.reason(reason=i18n.text(2, 'tasks.reason_timeout')), group='work')

	async def test_timed_out_item_stays_for_the_next_cycle(self):
		cycle = list_cycle.ListCycle(['a', 'b'])
		self.client.send_message.side_effect = [TimeoutError(), None]
		context = sender.ReplyContext(None, None, None)
		self.assertTrue(await sender.send_round(self.client, 7, 2, cycle, '', '', context, 0))
		self.assertEqual((cycle.source, context.timeouts), (('a', 'b'), 0))

	async def test_timeout_while_offline_ends_quietly(self):
		self.client.is_connected.return_value = False
		with self.assertLogs(level='ERROR') as logs:
			sent = await self.run_list(['a', 'b'], [TimeoutError()])
		self.assertEqual(sent, ['a'])
		self.assertIn('ConnectionError', logs.output[0])
		self.notice.assert_not_awaited()

	async def test_name_lookup_wait_is_not_reported_as_a_private_mention(self):
		self.client.get_entity.side_effect = [flood(2), Row(first_name='Dana')]
		await sender.task_loop(self.client, 7, 2, ['a'], '', '', False, None, 9, None, False, 0)
		self.assertEqual(self.client.send_message.await_args.args[1], 'Dana a')
		self.notice.assert_not_awaited()

	async def test_stop_works_during_a_wait(self):
		self.pause.side_effect = None
		gate = asyncio.Event()

		async def wait(_):
			await gate.wait()
		self.pause.side_effect = wait
		self.client.send_message.side_effect = flood(600)
		task = asyncio.create_task(sender.task_loop(self.client, 7, 2, ['a'], '', '', False, None, None, None, False, 0))
		while not self.pause.await_count:
			await asyncio.wait({task}, timeout=.001)
		task.cancel()
		await asyncio.gather(task, return_exceptions=True)
		self.assertTrue(task.cancelled())
		self.client.send_message.assert_awaited_once()

	async def test_chat_title_falls_back_to_the_identifier(self):
		for entity, name in ((Row(title='غرفة'), 'غرفة'), (Row(title=None, first_name='Dana'), 'Dana'), (Row(title=None), '7')):
			self.assertEqual(await limits.chat_title(AsyncMock(get_entity=AsyncMock(return_value=entity)), 7), name)
		self.assertEqual(await limits.chat_title(AsyncMock(get_entity=AsyncMock(side_effect=ValueError)), 7), '7')
		self.assertEqual([limits.duration(2, s) for s in (1, 60, 61)], ['1 دقيقة', '1 دقيقة', '2 دقيقة'])


def message(size, text=False, grouped=None, mid=1):
	return Row(id=mid, media='m', document=True, photo=None, sticker=None, voice=None, message='', grouped_id=grouped,
		file=Row(ext='.txt' if text else '.jpg', mime_type='text/plain' if text else 'image/jpeg', size=size), text='')


class Uploads(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(chdir(self.root))
		self.folder = Path('data/media/2')
		self.folder.mkdir(parents=True)
		self.disk = self.enterContext(patch.object(upload_limits, 'free', return_value=5000 * MB))
		self.enterContext(patch.object(upload_limits, 'reserved', {}))
		self.screens = []

		async def show(event, client, text, buttons=None, **_):
			self.screens.append((text, len(buttons)))
		self.enterContext(patch.object(editor, 'send_or_edit', show))
		self.data = dict(name='x', items=[])
		ui.set_state(2, 'list_ask_content', self.data)
		self.addCleanup(ui.set_state, 2, None)

	def event(self, msg, content=b'x', uid=2):
		client = Row(download_media=AsyncMock(return_value=content))
		return Row(sender_id=uid, chat_id=uid, message=msg, delete=AsyncMock(), client=client)

	async def add(self, msg, content=b'x'):
		event = self.event(msg, content)
		await editor.add_content(event, None, self.data, '')
		event.delete.assert_awaited_once_with()
		return event.client.download_media

	async def test_boundaries_and_reasons(self):
		for msg, uid, expected in ((message(MB, True), 2, None), (message(MB + 1, True), 2, 'text_size'), (message(50 * MB), 2, None),
				(message(50 * MB + 1), 2, 'media_size'), (message(50 * MB + 1), 1, 'media_size'), (message(None), 2, None)):
			self.assertEqual(await upload_limits.refusal(uid, msg), expected)
		with patch.object(upload_limits, 'used', return_value=450 * MB):
			self.assertIsNone(await upload_limits.refusal(2, message(50 * MB)))
			upload_limits.reserved[2] = 1
			self.assertEqual(await upload_limits.refusal(2, message(50 * MB)), 'member_size')
			self.assertIsNone(await upload_limits.refusal(1, message(50 * MB)))
		upload_limits.reserved.clear()
		self.disk.return_value = 2048 * MB + 10
		self.assertIsNone(await upload_limits.refusal(2, message(10)))
		self.assertEqual(await upload_limits.refusal(2, message(11)), 'disk_space')
		self.assertEqual(await upload_limits.refusal(1, message(11)), 'disk_space')

	async def test_slow_text_file_does_not_hold_the_screen(self):
		gate = asyncio.Event()

		async def slow(message, file):
			await gate.wait()
			return b'abc'
		event = self.event(message(3, True))
		event.client.download_media = slow
		with patch.object(editor, 'TEXT_WAIT', .01):
			await editor.add_content(event, None, self.data, '')
		self.assertEqual(self.screens[-1][0], i18n.text(2, 'lists.media_added', count=1))
		gate.set()
		await editor.draft_downloads.finish(self.data)
		self.assertEqual([item['content'] for item in self.data['items']], ['abc'])

	async def test_full_queue_and_cancelled_form(self):
		with patch.object(editor.draft_downloads, 'enqueue', return_value=None):
			await editor.add_content(self.event(message(3)), None, self.data, '')
		self.assertEqual(self.screens[-1][0], i18n.text(2, 'lists.failed'))
		event = self.event(message(50 * MB + 1))

		async def leave():
			ui.set_state(2, None)
		event.delete = leave
		count = len(self.screens)
		await editor.add_content(event, None, self.data, '')
		self.assertEqual(len(self.screens), count)

	async def test_free_space_is_read_from_the_data_disk(self):
		with patch.object(upload_limits.shutil, 'disk_usage', return_value=Row(free=7)) as usage:
			self.assertEqual(FREE(), 7)
		usage.assert_called_once_with(Path('data'))

	async def test_unknown_sizes_are_read_as_zero(self):
		self.assertEqual([upload_limits.size_of(message(size)) for size in (None, 0, -1, 1, True)], [0, 0, 0, 1, 0])
		self.assertEqual(upload_limits.size_of(Row()), 0)

	async def test_usage_counts_only_the_member_folder(self):
		(self.folder / 'a').write_bytes(b'123')
		(self.folder / 'sub').mkdir()
		Path('data/media/3').mkdir()
		Path('data/media/3/b').write_bytes(b'12345')
		self.assertEqual((upload_limits.used(2), upload_limits.used(3), upload_limits.used(4)), (3, 5, 0))

	async def test_refused_file_is_not_downloaded_and_the_screen_says_why(self):
		download = await self.add(message(50 * MB + 1))
		download.assert_not_awaited()
		self.assertEqual(self.screens, [(i18n.text(2, 'lists.media_size') + '\n' + i18n.text(2, 'lists.kept', count=0), 1)])
		self.assertEqual(self.data['items'], [])
		await self.add(message(3, True), b'a\nb')
		self.assertEqual(self.screens[-1], (i18n.text(2, 'lists.media_added', count=2), 2))

	async def test_refused_album_part_stays_visible_with_its_siblings(self):
		with patch.object(list_albums, 'BOT_ALBUM_DELAY', 0), patch.object(list_media, 'download', AsyncMock(return_value=[dict(type='media', file_path='a')])):
			await self.add(message(50 * MB + 1, grouped=5, mid=1))
			await self.add(message(10, grouped=5, mid=2))
			self.assertIn(i18n.text(2, 'lists.media_size'), self.screens[-1][0])
			self.assertEqual(upload_limits.reserved, {2: 10})
			await list_albums.flush_pending(2)
		await asyncio.sleep(0)
		self.assertEqual(upload_limits.reserved, {})
		self.assertEqual(len(self.data['items']), 1)

	async def test_reservations_release_together(self):
		first, second = (asyncio.get_running_loop().create_future() for _ in range(2))
		upload_limits.reserve(2, message(10), first)
		upload_limits.reserve(2, message(5), second)
		upload_limits.reserve(2, message(900, True), second)
		self.assertEqual(upload_limits.reserved, {2: 15})
		first.set_result(None)
		await asyncio.sleep(0)
		self.assertEqual(upload_limits.reserved, {2: 5})
		second.cancel()
		await asyncio.sleep(0)
		self.assertEqual(upload_limits.reserved, {})

	async def test_long_lines_in_a_text_file_are_left_out_quietly(self):
		content = ('a\n' + 'x' * 2501 + '\n' + 'y' * 2500 + '\n\nb').encode()
		await self.add(message(len(content), True), content)
		self.assertEqual([item['content'] for item in self.data['items']], ['a', 'y' * 2500, 'b'])
		self.assertEqual(self.screens, [(i18n.text(2, 'lists.media_added', count=3), 2)])
