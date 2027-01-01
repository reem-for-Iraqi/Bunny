import asyncio
import time
import uuid
from collections.abc import Callable, Coroutine
from functools import wraps
from typing import Any

from telethon import Button, types

import config
from database import db, models
from handlers.user import draft_downloads, list_albums, list_media, list_text, upload_limits
from handlers.user.list_items import MAX_ITEM_CHARS, count_chars
from utils import localization as i18n
from utils.kinds import Client, Event
from utils.ui import get_back_button, get_data, get_state, send_or_edit, set_state

editing: set[Any] = set()
TEXT_WAIT = 15

def protect(func: Callable[..., Any]) -> Callable[..., Any]:
	@wraps(func)
	async def run(event: Event, client: Client) -> Any:
		editing.add(event.sender_id)
		try:
			return await func(event,client)
		finally:
			editing.discard(event.sender_id)
	return run

async def create_list_start(event: Event, client: Client) -> None:
	user_id = event.sender_id
	is_ready = event.data == b'lists_create_ready'
	if is_ready and user_id != config.OWNER_ID:
		return

	set_state(user_id, 'list_ask_name', {'is_ready': is_ready})

	back_action = b'lists_ready' if is_ready else b'lists_custom'
	await send_or_edit(
		event, client,
		i18n.text(user_id, 'lists.ask_name'),
		buttons=[get_back_button(i18n.text(user_id, 'lists.cancel'), back_action)]
	)


def list_back(data: dict[str, Any]) -> bytes:
	if data.get('is_append'):
		return f"list_manage_{data['list_id']}".encode()
	return b'lists_ready' if data.get('is_ready') else b'lists_custom'

@protect
async def create_list_process(event: Event, client: Client) -> Any:
	user_id = event.sender_id
	state = get_state(user_id)

	if not state or not state.startswith('list_ask_'):
		return None

	text = event.message.text or getattr(event.message, "message", "") or ""
	data = get_data(user_id)
	back_action = list_back(data)
	if state == 'list_ask_name':
		await event.delete()
		name = list_text.list_name(text)
		if not name:
			buttons = [get_back_button(i18n.text(user_id, 'lists.cancel'), back_action)]
			return await send_or_edit(event, client, i18n.text(user_id, 'lists.invalid_name'), buttons)
		data['name'] = name
		data['items'] = []
		set_state(user_id, 'list_ask_content', data)
		buttons = [
			get_back_button(i18n.text(user_id, 'lists.cancel'), back_action)
		]
		await send_or_edit(event, client, i18n.text(user_id, 'lists.ask_content'), buttons)

	else:
		await add_content(event, client, data, text)
	return None


async def buffer_album_part(event: Event, client: Client, data: dict[str, Any], grouped: int) -> None:
	key = list_albums.album_key(event, grouped)
	entry: Any = list_albums.bot_albums.get(key)
	if entry and entry['data'] is not data:
		list_albums.drop_album(key)
		entry = None
	first = entry is None
	if first:
		set_state(event.sender_id, 'list_ask_content', data)
		task = draft_downloads.enqueue(event, data, list_media.download_album, lambda: list_albums.flush_album(key))
		if not task:
			return await show_count(event, client, data, 'failed', draft_downloads.count(data, 0))
		entry = dict(parts=[], ids=set(), data=data, client=client, task=task, busy=0, last=time.monotonic())
		list_albums.bot_albums[key] = entry
		task.add_done_callback(lambda done: list_albums.release_album(key, done))
	mid = getattr(event.message, 'id', None)
	if mid in entry['ids'] or len(entry['parts']) >= list_albums.MAX_ALBUM_PARTS:
		return None
	upload_limits.reserve(event.sender_id, event.message, entry['task'])
	if mid is not None:
		entry['ids'].add(mid)
	entry['parts'].append(event)
	late = first and draft_downloads.repeated(data, grouped)
	with list_albums.handling(entry):
		await event.delete()
		if first and not late and get_data(event.sender_id) is data:
			await show_count(event, client, data, 'media_added', draft_downloads.count(data, 1))
	return None


async def refused(event: Event, client: Client, data: dict[str, Any], grouped: int | None) -> bool:
	# البند 176: الرفض يظهر في شاشة الإضافة نفسها، ويبقى ظاهرًا لبقية أجزاء الألبوم نفسه.
	if data.get('refused_group') != grouped or grouped is None:
		data.pop('refusal', None)
	reason = await upload_limits.refusal(event.sender_id, event.message)
	if not reason:
		return False
	data.update(refusal=reason, refused_group=grouped)
	await event.delete()
	if get_data(event.sender_id) is data:
		await show_count(event, client, data, 'kept', draft_downloads.count(data, 0))
	return True


async def settled_empty(task: asyncio.Task[Any], data: dict[str, Any], text: bool) -> bool:
	"""صحيح إذا انتهى التنزيل دون إضافة شيء."""
	await asyncio.sleep(0)
	if text:
		# البند 193: الملف النصي صغير، فيُنتظر ليظهر العدد المحفوظ فعلًا.
		await asyncio.wait({task}, timeout=TEXT_WAIT)
		if task.done():
			data['correction'] = data.get('adjustment', 0)
	return task.done() and not task.cancelled() and not task.result()


async def add_media(event: Event, client: Client, data: dict[str, Any], album: bool) -> asyncio.Task[Any] | None:
	task = draft_downloads.enqueue(event, data, list_media.download_album if album else list_media.download)
	if task is None:
		await show_count(event, client, data, 'failed', draft_downloads.count(data, 0))
		return None
	if not album:
		upload_limits.reserve(event.sender_id, event.message, task)
	return task


async def add_content(event: Event, client: Client, data: dict[str, Any], text: str) -> None:
	uid = event.sender_id
	media = event.message.media
	grouped = getattr(event.message, 'grouped_id', None)
	album = bool(getattr(event, 'parts', None))
	attached = bool(media) and not isinstance(media, types.MessageMediaWebPage)
	if attached and not album and await refused(event, client, data, grouped):
		return None
	if grouped is not None and not album:
		return await buffer_album_part(event, client, data, grouped)
	if album or attached:
		task = await add_media(event, client, data, album)
		if task is None:
			return None
		added, key = 1, 'media_added'
	else:
		task = None
		candidates = list_text.lines_with_entities(event.message)
		if candidates is None:
			candidates = list_text.lines(text)
		# البند 105: لا يُقبل عنصر أطول من 2500 حرف عند الإنشاء، ويُخبر المالك بالعدد المتجاهَل.
		items = [item for item in candidates if count_chars(item['content']) <= MAX_ITEM_CHARS]
		dropped = len(candidates) - len(items)
		data['items'].extend(items)
		added, key = len(items), 'added_success' if items else 'failed'
		if dropped and items:
			key = 'too_long'
	set_state(uid, 'list_ask_content', data)
	await event.delete()
	# Yield to ready downloads without waiting on network I/O.
	if task and await settled_empty(task, data, not album and upload_limits.is_text(event.message)):
		key = 'failed'
	if get_data(uid) is data:
		await show_count(event, client, data, key, draft_downloads.count(data, added))
	return None


async def show_count(event: Event, client: Client, data: dict[str, Any], key: str, count: int) -> None:
	uid = event.sender_id
	msg = i18n.text(uid, 'lists.' + key).replace('{count}', str(count))
	if data.get('refusal'):
		msg = i18n.text(uid, 'lists.' + data['refusal']) + '\n' + msg
	buttons = []
	if count > 0:
		data['save_button'] = b'list_save_' + uuid.uuid4().hex.encode()
		buttons.append([Button.inline(i18n.text(uid, 'lists.save'), data['save_button'])])
	else:
		data.pop('save_button', None)
	buttons.append(get_back_button(i18n.text(uid, 'lists.cancel'), list_back(data)))
	await send_or_edit(event, client, msg, buttons)


async def commit_list(write: Coroutine[Any, Any, Any], data: dict[str, Any]) -> None:
	await write
	data.pop('drafts', None)

@protect
async def save_list(event: Event, client: Client) -> None:
	user_id = event.sender_id
	data = get_data(user_id)

	from handlers.user.lists import view_custom_lists, view_ready_lists
	if get_state(user_id) != 'list_ask_content' or event.data != data.get('save_button'):
		await event.answer(i18n.text(user_id, 'lists.expired'))
		return None
	if data.get('is_ready') and user_id != config.OWNER_ID:
		return None
	await list_albums.flush_pending(user_id)
	await draft_downloads.finish(data)
	if get_data(user_id) is not data:
		return None
	if data.pop('failed', False):
		return await show_count(event, client, data, 'incomplete', len(data['items']))
	is_ready = False
	if data and 'name' in data and data['items']:
		is_ready = data.get('is_ready', False)

		if data.get('is_append') and 'list_id' in data:
			from handlers.user.lists import can_edit
			if not can_edit(await models.get_list(data['list_id'], user_id), user_id):
				return None
			write = models.update_list(data['list_id'], user_id, data['name'], data['items'])
		else:
			write = models.add_list(user_id, data['name'], data['items'], is_ready=is_ready)

		await db.finish(asyncio.create_task(commit_list(write, data)))
	set_state(user_id, None)

	if is_ready:
		await view_ready_lists(event, client)
	else:
		await view_custom_lists(event, client)
	return None

