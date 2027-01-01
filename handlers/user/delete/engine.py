import asyncio
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from typing import Any

from telethon.errors import ChatAdminRequiredError, MessageDeleteForbiddenError

import config
from database import exclusions
from managers import limits
from utils.kinds import Client
from utils.ui import send_notification

from .checks import has_delete_permission


async def batches(messages: Any, count: int | None) -> AsyncGenerator[Any, None]:
	batch: list[Any] = []
	used = 0
	size = 0
	previous = None
	async for msg in messages:
		if previous is not None and msg.id >= previous:
			continue
		previous = msg.id
		gid = getattr(msg, 'grouped_id', None)
		if gid and batch and batch[-1][0] == gid:
			batch[-1][1].append(msg.id)
		else:
			if count is not None and used >= count:
				break
			if size >= config.DELETE_BATCH_SIZE:
				yield batch
				batch = []
				size = 0
			batch.append((gid, [msg.id]))
			used += 1
		size += 1
	if batch:
		yield batch

async def send_batch(client: Client, chat: Any, chat_id: int, batch: list[tuple[int | None, list[Any]]], entry: Any, progress: Any, own: bool) -> bool:
	excluded = 0
	while True:
		if not await has_delete_permission(client, chat, chat_id, own):
			progress.reason = 'delete.permission'
			return False
		async with exclusions.lock(chat_id):
			_, ids, groups = entry
			eligible = [unit for gid, unit in batch if gid not in groups and ids.isdisjoint(unit)]
			selected = [mid for unit in eligible for mid in unit]
			progress.excluded += len(batch) - len(eligible) - excluded
			excluded = len(batch) - len(eligible)
		if not selected:
			return True
		units = {mid: ('g', gid) if gid else ('m', mid) for gid, unit in batch for mid in unit}
		progress.begin(selected, units)
		try:
			await client.delete_messages(chat_id, selected)
			return True
		except ChatAdminRequiredError:
			progress.discard(selected)
			progress.reason = 'delete.lost'
			return False
		except MessageDeleteForbiddenError:
			# البند 115: الرفض الصريح من تيليجرام يُصنَّف رفضاً، لا «غير مؤكد».
			progress.discard(selected)
			progress.reason = 'delete.refused'
			return False
		except limits.WAITS as exc:
			# البند 182: الطلب المرفوض بالانتظار لم يُنفّذ، فتُعاد الدفعة نفسها بعد المدة.
			progress.discard(selected)
			await limits.pause(exc)
		except Exception as exc:
			logging.warning("Deletion not confirmed: %s", type(exc).__name__)
			return True

async def execute_delete_units(client: Client, chat: Any, chat_id: int, user_id: int, progress: Any, messages: Any, count: int | None, own: bool, again: Callable[..., Any] | None = None) -> None:
	progress.attach(client, chat)
	try:
		async with exclusions.shared(chat_id) as entry, aclosing(batches(messages, count)) as stream:
			first = True
			async for batch in stream:
				if not first:
					await asyncio.sleep(config.DELETE_BATCH_DELAY)
				first = False
				if not await send_batch(client, chat, chat_id, batch, entry, progress, own):
					break
				progress.passed(batch)
	except limits.Stopped as stop:
		progress.halt(stop)
	except Exception as exc:
		logging.warning("Deletion stopped: %s", type(exc).__name__)
		progress.reason = 'delete.incomplete'
	finally:
		# البند 116 وR02: مهلة قصيرة قابلة للإلغاء للتأكيدات المتأخرة، وفصل المستمع مضمون حتى لو أُلغي الانتظار.
		try:
			await progress.settle()
		finally:
			progress.detach(client)
	progress.sent = True
	extra = {'rows': again(progress)} if again and progress.stop else {}
	notice = asyncio.create_task(send_notification(user_id, progress.summary(user_id=user_id), group='delete', chat_id=chat_id, **extra))
	try:
		await asyncio.shield(notice)
	except asyncio.CancelledError:
		await notice
		raise
