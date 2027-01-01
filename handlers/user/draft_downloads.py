"""Bounded download queue. Only the editor commits completed slots to SQLite."""
import asyncio
import logging
from collections.abc import Callable
from typing import Any

from handlers.user.list_albums import MAX_ALBUM_PARTS
from handlers.user.list_items import album_parts
from utils import ui
from utils.kinds import Event

PER_DRAFT = 64
TOTAL = 256
slots = asyncio.Semaphore(4)
active: set[Any] = set()


def enqueue(event: Event, data: dict[str, Any], download: Any, prepare: Callable[..., Any] | None = None) -> asyncio.Task[Any] | None:
	if len(active) >= TOTAL or len(data.get('downloads', ())) >= PER_DRAFT:
		return None
	pending = data.setdefault('downloads', set())
	if 'parallel' not in data:
		data['parallel'] = asyncio.Semaphore(2)
	index = len(data['items'])
	data['items'].append(None)
	task = asyncio.create_task(fill(event, data, index, download, prepare))
	active.add(task)
	pending.add(task)
	task.add_done_callback(active.discard)
	task.add_done_callback(pending.discard)
	return task


async def fill(event: Event, data: dict[str, Any], index: int, download: Any, prepare: Callable[..., Any] | None = None) -> bool | None:
	try:
		if prepare:
			event = await prepare()
			if ui.get_data(event.sender_id) is not data:
				return None
		async with data['parallel'], slots:
			items = await download(event, data)
	except Exception as exc:
		logging.warning('List download failed: %s', type(exc).__name__)
		items = []
	if ui.get_data(event.sender_id) is not data:
		return None
	# Text attachments can expand into many lines. Never shift another worker's slot.
	if not items:
		data['failed'] = True
	if index == len(data['items']) - 1:
		data['items'][index:] = items
	else:
		data['items'][index] = items[0] if items else None
		if len(items) != 1:
			data.setdefault('expanded', {})[index] = items
			data['adjustment'] = data.get('adjustment', 0) + len(items) - 1
	note_group(event, data, index, items)
	return bool(items)


def note_group(event: Event, data: dict[str, Any], index: int, items: list[Any]) -> None:
	groups = data.setdefault('groups', {})
	groups.pop(index, None)
	grouped = getattr(getattr(event, 'message', None), 'grouped_id', None)
	if grouped is not None and len(items) == 1 and items[0]['type'] != 'text':
		groups[index] = grouped


def repeated(data: dict[str, Any], grouped: int) -> bool:
	"""البند 209: جزء وصل بعد إغلاق ألبومه. يُحسب معه ولا يزيد العدد."""
	seen = data.setdefault('albums', set())
	if grouped not in seen:
		seen.add(grouped)
		return False
	data['adjustment'] = data.get('adjustment', 0) - 1
	data['correction'] = data.get('correction', 0) - 1
	return True


def join_groups(data: dict[str, Any], expanded: dict[int, list[Any]]) -> None:
	"""الأجزاء المتأخرة تلحق بألبومها الأول قبل الحفظ، ما لم يتجاوز حد تيليجرام."""
	first: dict[int, int] = {}
	for index, grouped in sorted(data.pop('groups', {}).items()):
		start = first.setdefault(grouped, index)
		if start == index:
			continue
		parts = [part for slot in (start, index) for part in album_parts(data['items'][slot]) or [data['items'][slot]]]
		if len(parts) <= MAX_ALBUM_PARTS:
			data['items'][start] = {'type': 'album', 'parts': parts}
			expanded[index] = []


def count(data: dict[str, Any], added: int) -> int:
	before = data.get('added', 0)
	data['added'] = before + added
	if before // 10 != data['added'] // 10 or not data.get('downloads'):
		data['correction'] = data.get('adjustment', 0)
	return len(data['items']) + data.get('correction', 0)


async def finish(data: dict[str, Any]) -> None:
	if data.get('downloads'):
		await asyncio.wait(tuple(data['downloads']))
	if 'downloads' in data:
		expanded = data.pop('expanded', {})
		join_groups(data, expanded)
		data.pop('albums', None)
		if expanded:
			data['items'] = [item for index, slot in enumerate(data['items']) for item in expanded.get(index, (slot,))]
		data.pop('downloads')
		data.pop('parallel')
		data.pop('adjustment', None)
		data.pop('correction', None)


async def stop_all() -> None:
	for uid, data in list(ui.user_data.items()):
		if 'downloads' in data:
			ui.set_state(uid, None)
	if active:
		await asyncio.gather(*tuple(active), return_exceptions=True)
