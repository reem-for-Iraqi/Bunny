"""البند 89 (الشق الثاني): الألبوم الصادر عنصر واحد يُحفظ ويُرسل وحدة واحدة."""
import asyncio
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch

from handlers.user import list_editor, sending_task
from tests.support import Case


def media_part(name, caption=''):
	return {"type": "media", "file_path": f"/tmp/{name}.jpg", "caption": caption}


class AlbumCreate(Case):
	async def test_album_saved_as_one_item_in_order(self):
		parts = [Record(message=Record(media='a'), sender_id=2), Record(message=Record(media='b'), sender_id=2),
			Record(message=Record(media='c'), sender_id=2)]
		event = Record(parts=parts, sender_id=2, message=parts[0].message)
		data = {'items': []}

		async def fake_download(part, data):
			return [media_part(part.message.media, part.message.media.upper())]

		with patch.object(list_editor, 'download', fake_download):
			items = await list_editor.download_album(event, data)
		self.assertEqual(len(items), 1)
		self.assertEqual(items[0]['type'], 'album')
		self.assertEqual([part['file_path'] for part in items[0]['parts']],
			['/tmp/a.jpg', '/tmp/b.jpg', '/tmp/c.jpg'])

	async def test_failed_part_adds_nothing(self):
		parts = [Record(message=Record(media='a'), sender_id=2), Record(message=Record(media='b'), sender_id=2)]
		event = Record(parts=parts, sender_id=2, message=parts[0].message)
		data = {'items': []}

		async def fake_download(part, data):
			if part.message.media == 'b':
				raise OSError('download failed')
			return [media_part('a')]

		with patch.object(list_editor, 'download', fake_download), \
				patch.object(list_editor.Path, 'unlink') as unlink:
			with self.assertRaises(OSError):
				await list_editor.download_album(event, data)
		unlink.assert_called_once_with(missing_ok=True)

	async def test_bot_grouped_parts_buffer_into_one_album(self):
		# R11: مدخل البوت يستقبل NewMessage مجمّعة، فتُحجز خانة واحدة والأجزاء مرتبة بلا تكرار.
		data = {'items': []}
		client = AsyncMock()
		events = []
		for mid in (3, 1, 2, 1):
			message = Record(media=f'm{mid}', grouped_id=99, id=mid)
			events.append(Record(sender_id=2, chat_id=5, message=message, delete=AsyncMock()))

		async def fake_download(part, data):
			return [media_part(part.message.media)]

		with patch.object(list_editor, 'download', fake_download), patch.object(list_editor, 'show_count', AsyncMock()):
			for event in events:
				await list_editor.add_content(event, client, data, '')
			self.assertEqual(len(list_editor.bot_albums[(2, 5, 99)]['parts']), 3)
			await list_editor.bot_albums[(2, 5, 99)]['task']
			for task in list(data.get('downloads', ())):
				await task
		self.assertNotIn((2, 5, 99), list_editor.bot_albums)
		self.assertEqual(len(data['items']), 1)
		self.assertEqual(data['items'][0]['type'], 'album')
		self.assertEqual([part['file_path'] for part in data['items'][0]['parts']],
			['/tmp/m1.jpg', '/tmp/m2.jpg', '/tmp/m3.jpg'])

	async def test_save_flushes_pending_group(self):
		# R11: الحفظ يفرّغ المجموعة المعلّقة أولاً، فلا يُحفظ الألبوم ناقصاً.
		data = {'items': []}
		client = AsyncMock()
		event = Record(sender_id=2, chat_id=5, message=Record(media='m1', grouped_id=77, id=1), delete=AsyncMock())

		async def fake_download(part, data):
			return [media_part(part.message.media)]

		with patch.object(list_editor, 'download', fake_download), patch.object(list_editor, 'show_count', AsyncMock()):
			await list_editor.add_content(event, client, data, '')
			self.assertIn((2, 5, 77), list_editor.bot_albums)
			await list_editor.flush_pending(2)
			for task in list(data.get('downloads', ())):
				await task
		self.assertNotIn((2, 5, 77), list_editor.bot_albums)
		self.assertEqual(len(data['items']), 1)

	async def test_album_over_ten_parts_is_refused_not_sliced(self):
		# R11: لا اقتطاع صامت للألبوم فوق عشرة أجزاء.
		item = {"type": "album", "parts": [media_part(f'p{i}') for i in range(11)]}
		client = AsyncMock()
		with patch.object(sending_task.media, 'resolve', lambda path: path):
			with self.assertRaises(ValueError):
				await sending_task.send_item(client, 7, item)
		client.send_file.assert_not_awaited()

	async def test_logout_drops_buffered_parts(self):
		# R11: خروج الحساب يُسقط أجزاءه المجمّعة ويلغي مهمة التفريغ.
		from managers import session_manager
		data = {'items': []}
		client = AsyncMock()
		event = Record(sender_id=2, chat_id=5, message=Record(media='m1', grouped_id=88, id=1), delete=AsyncMock())
		with patch.object(list_editor, 'show_count', AsyncMock()):
			await list_editor.add_content(event, client, data, '')
		task = list_editor.bot_albums[(2, 5, 88)]['task']
		list_editor.drop_account(2)
		self.assertNotIn((2, 5, 88), list_editor.bot_albums)
		with self.assertRaises(asyncio.CancelledError):
			await task

	async def test_album_sent_as_one_media_group(self):
		client = AsyncMock()
		item = {"type": "album", "parts": [media_part('a', 'one'), media_part('b'), media_part('c', 'three')]}
		with patch.object(sending_task.media, 'resolve', lambda path: path):
			await sending_task.send_item(client, 7, item, prefix='<', suffix='>')
		client.send_file.assert_awaited_once()
		files = client.send_file.await_args.args[1]
		captions = client.send_file.await_args.kwargs['caption']
		self.assertEqual(files, ['/tmp/a.jpg', '/tmp/b.jpg', '/tmp/c.jpg'])
		self.assertEqual(captions[0], '<one')
		self.assertEqual(captions[1], None)
		self.assertEqual(captions[2], 'three>')

	async def test_drop_unavailable_keeps_order(self):
		from collections import deque
		from pathlib import Path
		import tempfile
		folder = Path(tempfile.mkdtemp())
		kept = folder / 'kept.jpg'
		kept.write_bytes(b'x')
		items = deque([media_part('missing'), {"type": "media", "file_path": str(kept)}])
		with patch.object(sending_task.media, 'resolve', lambda path: Path(path)):
			sending_task.drop_unavailable(items)
		self.assertEqual([item['file_path'] for item in items], [str(kept)])

	async def test_album_unavailable_when_a_part_is_missing(self):
		item = {"type": "album", "parts": [media_part('a'), media_part('missing')]}
		with patch.object(sending_task.media, 'resolve', lambda path: list_editor.Path(path)):
			self.assertFalse(sending_task.available(item))
