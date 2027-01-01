"""البند 37: تصفح عناصر القائمة وحذف عنصر واحد."""
import json
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, patch

from database import models
from handlers.common import pages
from handlers.user import item_sender, list_contents, lists, paging
from tests.test_functional_ui import event
from tests.test_screens import ScreenCase, colours, t
from utils import ui


class Contents(ScreenCase):
	async def add(self, items, uid=2, ready=0):
		await models.add_list(uid, 'mine', items, is_ready=ready)
		return max(row['list_id'] for row in await models.get_lists(uid, include_ready=bool(ready)))

	async def stored(self, key, uid=2):
		return json.loads((await models.get_list(key, uid))['content'])

	def file(self, name, uid=2):
		path = self.root / 'data' / 'media' / str(uid) / name
		path.parent.mkdir(parents=True, exist_ok=True)
		path.write_bytes(b'x')
		return path, dict(type='media', file_path=f'data/media/{uid}/{name}', caption='وصف')

	async def open(self, key, uid=2):
		await list_contents.open_items(event(uid, f'list_items_{key}'.encode()), self.bot)
		return [row[0] for row in self.rows() if row[0].startswith(b'list_item_')]

	async def drop(self, button, uid=2):
		click = event(uid, button.replace(b'list_item_', b'list_drop_'))
		await list_contents.drop_item(click, self.bot)
		return click

	async def test_page_shows_short_labels_and_keeps_its_place(self):
		key = await self.add(['سطر\nثاني', 'ب' * 40, *(f'text {number}' for number in range(3, 26))])
		ui.set_state(2, 'list_ask_content')
		buttons = await self.open(key)
		self.assertIsNone(ui.get_state(2))
		self.assertEqual(len(buttons), paging.PAGE_SIZE)
		shown = self.buttons()
		self.assertEqual([shown[data] for data in buttons[:2]], ['1. سطر ثاني', '2. ' + 'ب' * 30 + '…'])
		self.assertEqual(self.text(), f'#{key} · mine\n' + t(2, 'lists.count', count=25) + '\n' + t(2, 'paging.page', page=1, pages=2))
		self.assertEqual(self.rows()[-1], [f'list_manage_{key}'.encode()])
		await paging.turn(event(data=f'page_items-{key}_1'.encode()), self.bot, pages.SCREENS)
		second = self.rows()[1][0]
		self.assertEqual(self.buttons()[second], '22. text 22')
		click = await self.drop(second)
		click.answer.assert_awaited_once_with(t(2, 'lists.item_deleted'))
		self.assertEqual(self.buttons()[self.rows()[1][0]], '22. text 23')
		self.assertEqual(len(await self.stored(key)), 24)

	async def test_preview_then_delete(self):
		key = await self.add(['a', 'b' * 3001, 'c'])
		buttons = await self.open(key)
		await list_contents.view_item(event(data=buttons[1]), self.bot)
		drop = buttons[1].replace(b'list_item_', b'list_drop_')
		self.assertEqual(self.text(), t(2, 'lists.item', number=2, total=3) + '\n\n' + 'b' * 3000 + '…')
		self.assertEqual(self.rows(), [[drop], [f'list_items_{key}'.encode()]])
		self.assertEqual(colours(self.shown()[1]), {drop: 'bg_danger'})
		self.assertIsNone(self.shown()[2]['parse_mode'])
		self.assertEqual(len(await self.stored(key)), 3)
		await self.drop(buttons[1])
		self.assertEqual(await self.stored(key), ['a', 'c'])

	async def test_old_button_never_deletes_another_item(self):
		key = await self.add(['a', 'b', 'c'])
		buttons = await self.open(key)
		await self.drop(buttons[0])
		for action in (list_contents.drop_item, list_contents.view_item):
			click = event(data=buttons[0].replace(b'list_item_', b'list_drop_'))
			await action(click, self.bot)
			click.answer.assert_awaited_once_with(t(2, 'lists.changed'))
			self.assertEqual(await self.stored(key), ['b', 'c'])
			self.assertIn(t(2, 'lists.count', count=2), self.text())
		row = await models.get_list(key, 2)
		fresh = f'list_drop_{key}_1_{list_contents.mark(row["content"])}'.encode()
		await models.update_list(key, 2, 'mine', ['b', 'c', 'd'])
		with patch.object(models, 'get_list', AsyncMock(return_value=row)):
			await list_contents.drop_item(event(data=fresh), self.bot)
		self.assertEqual(await self.stored(key), ['b', 'c', 'd'])

	async def test_only_the_editor_reaches_the_items(self):
		mine, shared = await self.add(['a', 'b']), await self.add(['a', 'b'], uid=1, ready=1)
		for uid, key in ((1, mine), (2, shared)):
			self.assertEqual(await self.open_silently(uid, key), [])
			mark = list_contents.mark(json.dumps(['a', 'b']))
			click = event(uid, f'list_drop_{key}_1_{mark}'.encode())
			await list_contents.drop_item(click, self.bot)
			click.answer.assert_awaited_once_with(t(uid, 'lists.expired'))
		self.assertEqual((await self.stored(mine), await self.stored(shared)), (['a', 'b'], ['a', 'b']))
		buttons = await self.open(shared, 1)
		await self.drop(buttons[0], 1)
		self.assertEqual(await self.stored(shared), ['b'])

	async def open_silently(self, uid, key):
		self.bot.reset_mock()
		await list_contents.open_items(event(uid, f'list_items_{key}'.encode()), self.bot)
		return self.bot.mock_calls

	async def test_last_item_offers_the_whole_list(self):
		key = await self.add(['only'])
		button, = await self.open(key)
		await list_contents.view_item(event(data=button), self.bot)
		self.assertTrue(self.text().endswith(t(2, 'lists.last_item')))
		self.assertEqual(self.rows()[0], [f'list_delete_{key}'.encode()])
		await self.drop(button)
		self.assertEqual(await self.stored(key), ['only'])

	async def test_media_preview_is_removed_on_leaving(self):
		_, photo = self.file('a.JPG')
		_, other = self.file('b.pdf')
		album = dict(type='album', parts=[photo, other])
		key = await self.add([photo, album, 'text'])
		buttons = await self.open(key)
		shown = self.buttons()
		self.assertEqual([shown[data] for data in buttons], [f"1. {t(2, 'monitor.media_photo')} · وصف", f"2. {t(2, 'lists.album', count=2)} · وصف", '3. text'])
		self.bot.send_file.return_value = Row(id=70, media=None)
		await list_contents.view_item(event(data=buttons[0]), self.bot)
		self.bot.send_file.assert_awaited_once()
		self.assertEqual(list_contents.previews, {2: [70]})
		self.bot.send_file.return_value = [Row(id=71), Row(id=72)]
		await list_contents.view_item(event(data=buttons[1]), self.bot)
		self.bot.delete_messages.assert_awaited_once_with(2, [70])
		with patch.object(lists.list_notices, 'start'):
			await lists.delete_list(event(data=f'list_delete_{key}'.encode()), self.bot)
		self.bot.delete_messages.assert_awaited_with(2, [71, 72])
		self.assertEqual(list_contents.previews, {})

	async def test_unavailable_or_failed_preview_still_allows_deletion(self):
		path, photo = self.file('a.jpg')
		key = await self.add([photo, 'text'])
		buttons = await self.open(key)
		with patch.object(item_sender, 'send_item', AsyncMock(side_effect=OSError)), self.assertLogs(level='WARNING'):
			await list_contents.view_item(event(data=buttons[0]), self.bot)
		self.assertTrue(self.text().endswith(t(2, 'lists.preview_failed')))
		path.unlink()
		await list_contents.view_item(event(data=buttons[0]), self.bot)
		self.assertTrue(self.text().endswith(t(2, 'lists.preview_failed')))
		self.bot.send_file.assert_not_awaited()
		await self.drop(buttons[0])
		self.assertEqual(await self.stored(key), ['text'])
		list_contents.previews[2] = [1]
		self.bot.delete_messages.side_effect = OSError
		with self.assertLogs(level='WARNING'):
			await self.open(key)

	async def test_file_goes_only_when_nothing_uses_it(self):
		shared_path, shared = self.file('shared.jpg')
		path, photo = self.file('own.jpg')
		key, _ = await self.add([shared, photo, 'x', 'y']), await self.add([shared])
		await self.drop((await self.open(key))[1])
		await self.drop((await self.open(key))[0])
		self.assertEqual((path.exists(), shared_path.exists()), (False, True))

	async def test_running_cycle_keeps_its_items_then_refreshes(self):
		from handlers.user.list_cycle import ListCycle
		path, photo = self.file('a.jpg')
		key = await self.add([photo, 'x', 'y'])
		cycle = ListCycle(await self.stored(key), list_id=key)
		await self.drop((await self.open(key))[0])
		self.assertEqual(list(cycle), [photo, 'x', 'y'])
		self.assertTrue(path.exists())
		self.assertTrue(await cycle.refresh(2))
		self.assertEqual(cycle.source, ('x', 'y'))

	async def test_kinds_and_damaged_content(self):
		for info, name in (({'animated': {}, 'video': {}}, 'gif'), ({'video': {}}, 'video'), ({'audio': {}}, 'audio'), ({'mime': 'x'}, 'document')):
			self.assertEqual(list_contents.kind(dict(type='media', file_path='a.png', document=info)), name)
		for name in ('sticker', 'voice'):
			self.assertEqual(list_contents.kind(dict(type=name)), name)
		key = await self.add(['a'])
		await models.db.execute("UPDATE lists SET content='{' WHERE list_id=?", (key,))
		with self.assertLogs(level='WARNING'):
			self.assertEqual(await self.open(key), [])
