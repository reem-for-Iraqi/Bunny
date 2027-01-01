"""البند 37: تصفح عناصر القائمة ومعاينتها وحذف عنصر واحد."""
import asyncio
import hashlib
import logging
from pathlib import Path
from typing import Any

from telethon import Button, events

from database import models
from handlers.user import item_sender, list_items, lists, paging
from utils import localization as i18n
from utils.kinds import Client, Event, Row
from utils.ui import get_back_button, send_or_edit, set_state, styled_button

LABEL = 30
PREVIEW = 3000
SEND_TIMEOUT = 20
PHOTOS = ('.jpg', '.jpeg', '.png', '.webp')
# رسائل معاينة الوسائط المعروضة لكل حساب، وتُحذف عند مغادرة العنصر.
previews: dict[int, list[int]] = {}


def mark(content: str) -> str:
	# بصمة المحتوى داخل الزر. أي تعديل على القائمة يبطل الأزرار السابقة.
	return hashlib.sha256(content.encode()).hexdigest()[:12]


def kind(item: dict[str, Any]) -> str:
	if item['type'] in ('sticker', 'voice'):
		return item['type']
	info = item.get('document', {})
	for key, name in (('animated', 'gif'), ('video', 'video'), ('audio', 'audio')):
		if key in info:
			return name
	return 'photo' if not info and Path(item.get('file_path', '')).suffix.lower() in PHOTOS else 'document'


def describe(uid: int, item: dict[str, Any], limit: int) -> str:
	if item['type'] == 'text':
		text, name = item.get('content', ''), ''
	elif item['type'] == 'album':
		parts = list_items.album_parts(item)
		name = i18n.text(uid, 'lists.album', count=len(parts))
		text = next((part['caption'] for part in parts if part.get('caption')), '')
	else:
		name, text = i18n.text(uid, 'monitor.media_' + kind(item)), item.get('caption', '')
	if len(text) > limit:
		text = text[:limit] + '…'
	return ' · '.join(part for part in (name, text) if part)


def read(row: Row) -> list[dict[str, Any]]:
	try:
		return [list_items.parse_item(item) for item in list_items.stored_items(row['content'] or '[]')]
	except (ValueError, TypeError):
		logging.warning('List content unreadable: %s', row['list_id'])
		return []


async def clear_preview(client: Client, uid: int) -> None:
	shown = previews.pop(uid, None)
	if shown:
		try:
			await client.delete_messages(uid, shown)
		except Exception as exc:
			logging.warning('List preview cleanup failed: %s', type(exc).__name__)


async def view_items(event: Event, client: Client, list_id: int) -> None:
	uid = event.sender_id
	row = await models.get_list(list_id, uid)
	if not lists.can_edit(row, uid):
		return
	set_state(uid, None)
	await clear_preview(client, uid)
	items = read(row)
	suffix = mark(row['content'] or '')
	rows = [[Button.inline(f"{number}. {' '.join(describe(uid, item, LABEL).split())}", f'list_item_{list_id}_{number}_{suffix}'.encode())]
		for number, item in enumerate(items, 1)]
	title = lists.list_label(row) + '\n' + i18n.text(uid, 'lists.count', count=len(items))
	text, buttons = paging.layout(uid, f'items-{list_id}', title, rows, after=[get_back_button(i18n.text(uid, 'settings.back'), f'list_manage_{list_id}'.encode())])
	await send_or_edit(event, client, text, buttons, parse_mode=None)


async def open_items(event: Event, client: Client) -> None:
	await event.answer()
	await view_items(event, client, int(event.data.decode().split('_')[2]))


async def pressed(event: Event, client: Client) -> tuple[Row, list[dict[str, Any]], int] | None:
	"""القائمة وعناصرها ورقم العنصر. الزر القديم يُرفض وتُحدَّث الصفحة."""
	uid = event.sender_id
	_, _, list_id, number, suffix = event.data.decode().split('_')
	row = await models.get_list(int(list_id), uid)
	if not lists.can_edit(row, uid):
		await event.answer(i18n.text(uid, 'lists.expired'))
		return None
	items = read(row)
	if suffix != mark(row['content'] or '') or not 1 <= int(number) <= len(items):
		await event.answer(i18n.text(uid, 'lists.changed'))
		await view_items(event, client, int(list_id))
		return None
	return row, items, int(number)


async def send_preview(client: Client, uid: int, item: dict[str, Any]) -> bool:
	try:
		if not list_items.available(item):
			return False
		async with asyncio.timeout(SEND_TIMEOUT):
			sent = await item_sender.send_item(client, uid, item)
		previews[uid] = [message.id for message in (sent if isinstance(sent, list) else [sent])]
		return True
	except Exception as exc:
		logging.warning('List preview failed: %s', type(exc).__name__)
		return False


async def view_item(event: Event, client: Client) -> None:
	found = await pressed(event, client)
	if not found:
		return
	row, items, number = found
	uid, item = event.sender_id, items[number - 1]
	await event.answer()
	await clear_preview(client, uid)
	text = i18n.text(uid, 'lists.item', number=number, total=len(items)) + '\n\n' + describe(uid, item, PREVIEW)
	action = ('lists.delete_item', event.data.replace(b'list_item_', b'list_drop_', 1))
	if len(items) == 1:
		text += '\n\n' + i18n.text(uid, 'lists.last_item')
		action = ('lists.delete', f"list_delete_{row['list_id']}".encode())
	buttons = [[styled_button(i18n.text(uid, action[0]), action[1], bg_danger=True)],
		get_back_button(i18n.text(uid, 'settings.back'), f"list_items_{row['list_id']}".encode())]
	await send_or_edit(event, client, text, buttons, parse_mode=None)
	if item['type'] != 'text' and not await send_preview(client, uid, item):
		await send_or_edit(event, client, text + '\n\n' + i18n.text(uid, 'lists.preview_failed'), buttons, parse_mode=None)


async def drop_item(event: Event, client: Client) -> None:
	found = await pressed(event, client)
	if not found:
		return
	row, _, number = found
	uid = event.sender_id
	# تُحذف من النص المحفوظ نفسه، فتبقى صيغة العناصر القديمة كما هي.
	kept = list_items.stored_items(row['content'])
	del kept[number - 1]
	# العنصر الأخير لا يُحذف وحده، فلا تبقى قائمة فارغة.
	removed = bool(kept) and await models.replace_content(row['list_id'], uid, row['content'], kept)
	await event.answer(i18n.text(uid, 'lists.item_deleted' if removed else 'lists.changed'))
	await view_items(event, client, row['list_id'])


def register_list_contents(bot: Client) -> None:
	bot.add_event_handler(lambda e: open_items(e, bot), events.CallbackQuery(pattern=br'^list_items_[0-9]+$'))
	bot.add_event_handler(lambda e: view_item(e, bot), events.CallbackQuery(pattern=br'^list_item_[0-9]+_[0-9]{1,9}_[0-9a-f]{12}$'))
	bot.add_event_handler(lambda e: drop_item(e, bot), events.CallbackQuery(pattern=br'^list_drop_[0-9]+_[0-9]{1,9}_[0-9a-f]{12}$'))
