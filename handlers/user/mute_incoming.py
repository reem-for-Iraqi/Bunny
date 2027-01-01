import asyncio
import logging
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import config
from database import models
from handlers.user import mute_confirm, mute_order
from handlers.user.item_sender import send_from
from handlers.user.list_cycle import ListCycle
from handlers.user.list_items import stored_items
from managers import event_info, permissions, process_manager
from utils.kinds import Client, Event, Settings

# البند 128: هذا الملف يملك الطوابير والمعلّق والفحص، وmute_order يملك الترتيب وبداية الكتم، وmute_confirm التأكيد.
# تُنظّف كلها من هنا عند الإيقاف وسحب الصلاحية وإزالة العضو؛ ولا يمسّ مهام الحساب لأنها ملك process_manager.
queues: dict[Any, Any] = {}
pending: dict[Any, Any] = {}
checking: dict[Any, Any] = {}
# All exhausted cursors share two empty markers. No list or sender content is retained.
finished = {ready: ListCycle((), ready) for ready in (False, True)}


def affected(uid: int, only: int | None) -> bool:
	return uid != config.OWNER_ID and (only is None or uid == only)


def revoke_checks(only: int | None) -> None:
	for ticket, peer in list(checking.items()):
		if affected(peer[0], only):
			checking.pop(ticket)
	for token, record in list(mute_confirm.confirm.items()):
		if affected(record['user_id'], only):
			mute_confirm.confirm.pop(token, None)


def revoke(feature: str, only: int | None = None) -> None:
	# A reply may be waiting on the database and not yet have a pending task.
	# البند 48: سحب الكتم نفسه يلغي فحص الكتم؛ وسحب الرد وحده يترك الفحص والحذف يكتملان.
	if feature == 'mute':
		revoke_checks(only)
	for key, queue in list(queues.items()):
		if affected(key[0], only) and (feature != 'ready' or queue.ready):
			queues.pop(key)
	for task, key in list(pending.items()):
		if affected(key[0], only) and (feature != 'ready' or getattr(task, 'ready', False)):
			pending.pop(task)
			if not task.cancelling():
				task.cancel()


async def unmuted(user_id: int, chat_id: int | None = None, target_id: int | None = None) -> None:
	mute_order.drop_since(user_id, chat_id, target_id)
	mute_confirm.clear_confirms(user_id, chat_id, target_id)
	def matches(peer: Any) -> bool:
		return peer[0] == user_id and (chat_id is None or peer[1:] == (chat_id, target_id))
	for ticket, peer in list(checking.items()):
		if matches(peer):
			checking.pop(ticket)
	if chat_id is None:
		mute_order.drop_since(user_id)
		await clear_queues(user_id)
	else:
		for key in list(queues):
			if key[:2] == (user_id, chat_id) and key[3:] == (target_id,):
				queues.pop(key)
		await cancel_pending(lambda task, key: matches((key[0], key[1], task.target_id)))


async def clear_queues(user_id: int | None = None, list_id: int | None = None) -> None:
	def matches(key: tuple[int, ...]) -> bool:
		return (user_id is None or key[0] == user_id) and (list_id is None or key[2] == list_id)
	for key in list(queues):
		if matches(key):
			queues.pop(key, None)
	if user_id is not None:
		mute_confirm.clear_confirms(user_id)
		mute_order.drop_sequence(user_id)
	await cancel_pending(lambda task, key: matches(key))

async def cancel_pending(matches: Callable[..., Any]) -> None:
	waiting = []
	for task, key in list(pending.items()):
		if matches(task, key):
			pending.pop(task)
			if not task.cancelling():
				task.cancel()
			waiting.append(task)
	if waiting:
		await asyncio.gather(*waiting, return_exceptions=True)

locks: dict[Any, Any] = {}


async def reply(event: Event, key: tuple[int, int, int], settings: Settings, target_id: int) -> None:
	# البند 47: قفل لكل (حساب، محادثة، شخص) يضمن ترتيب ردود الشخص نفسه، ويُحذف مفتاحه في finally.
	user_id, chat_id, _ = key
	ticket = (user_id, chat_id, target_id)
	entry = locks.setdefault(ticket, [asyncio.Lock(), 0])
	entry[1] += 1
	try:
		async with entry[0]:
			await deliver(event, (*key, target_id), settings)
	finally:
		entry[1] -= 1
		if not entry[1]:
			locks.pop(ticket, None)


async def load_queue(key: tuple[int, int, int, int], settings: Settings, valid: Callable[..., Any]) -> Any:
	uid, _, list_id, _ = key
	row = await models.get_list(list_id, uid)
	if not row or not valid():
		return None
	if row['is_ready'] and not permissions.allowed(uid, 'ready'):
		return None
	items = stored_items(row['content'])
	if not items or sum(bool(queue) or queue.waiting for queue in queues.values()) >= 256:
		return None
	queue = ListCycle(items, row['is_ready'], list_id=list_id, shuffle=settings['random_send'])
	queues[key] = queue
	return queue


async def prepare_queue(queue: Any, key: tuple[int, int, int, int], client: Client, settings: Settings, valid: Callable[..., Any]) -> bool:
	waiting = queue.waiting
	if await queue.prepare_reply(key[0], client, settings):
		return valid()
	if valid():
		if waiting:
			queues[key] = finished[queue.ready]
		else:
			queues.pop(key, None)
	return False


async def deliver(event: Event, key: tuple[int, int, int, int], settings: Settings) -> None:
	user_id, chat_id, _, _ = key
	task = asyncio.current_task()
	def valid() -> bool:
		return pending.get(task) == key[:3] and user_id not in process_manager.blocked

	queue = queues.get(key)
	if queue is None:
		queue = await load_queue(key, settings, valid)
	if queue is None or queue is finished[queue.ready] or not valid():
		return
	task.ready = queue.ready
	if not await prepare_queue(queue, key, event.client, settings, valid):
		return
	mention = None if getattr(event, 'is_group', False) and event.sender_id == chat_id else event.sender_id
	try:
		await send_from(queue, event.client, chat_id, mention_id=mention, valid=valid)
	finally:
		if valid():
			await queue.end_reply(user_id, event.client)
			if not queue and not queue.waiting and valid():
				queues[key] = finished[queue.ready]


async def answer(event: Event, key: tuple[int, int, int], settings: Settings, target_id: int, ticket: Any = None) -> None:
	# R17: مهمة الرد تُسجَّل وتُنظَّف في مكان واحد، والإلغاء لا يُبتلع.
	task: Any = asyncio.create_task(reply(event, key, settings, target_id))
	task.target_id = target_id
	pending[task] = key
	if ticket is not None:
		checking.pop(ticket)
	try:
		await task
	except asyncio.CancelledError:
		if asyncio.current_task().cancelling():
			raise
	except Exception as e:
		logging.warning("Mute reply failed: %s", type(e).__name__)
	finally:
		pending.pop(task, None)


async def confirm_group(record: dict[str, Any]) -> None:
	if record.get('command'):
		return await mute_confirm.accept_mute(record)
	# البند 86: بعد «نعم» تُحذف الرسالة وتُعالج كالمسار العادي، وبفشل الحذف لا رد (البند 45).
	try:
		await record['client'].delete_messages(record['chat_id'], [record['message_id']])
	except Exception as e:
		logging.warning("Mute delete failed: %s", type(e).__name__)
		return None
	settings = record['settings']
	if not settings or not settings['mute_reply'] or not settings['active_list_id'] or record['user_id'] in process_manager.blocked:
		return None
	event = SimpleNamespace(client=record['client'], chat_id=record['chat_id'], sender_id=None,
		message=SimpleNamespace(id=record['message_id']))
	key = (record['user_id'], record['chat_id'], settings['active_list_id'])
	await answer(event, key, settings, record['target_id'])
	return None


async def process_mute_incoming(event: Event, db_user_id: int, *, reply_enabled: bool = True) -> bool:
	ticket = object()
	target_id = event_info.identity(event)
	checking[ticket] = (db_user_id, event.chat_id, target_id)
	key = (db_user_id, event.chat_id, target_id)
	number = mute_order.reserve(ticket, key)
	try:
		return await handle_muted(event, db_user_id, ticket, reply_enabled, target_id)
	finally:
		mute_order.release(key, number)
		mute_order.numbers.pop(ticket, None)
		checking.pop(ticket, None)


async def send_reply(event: Event, db_user_id: int, chat_id: int, target_id: int, settings: Settings, ticket: Any) -> None:
	key = (db_user_id, chat_id, settings['active_list_id'])
	# R06: الرد ينتظر دوره قبل إنشاء المهمة، فلا يسبق ردُّ رسالةٍ متأخرةٍ ردَّ رسالةٍ أقدم.
	entry = mute_order.numbers.get(ticket)
	if entry is not None:
		await mute_order.turn((db_user_id, chat_id, target_id), entry[1])
	if ticket in checking:  # البند 205: فك الكتم أثناء انتظار الدور يلغي الرد.
		await answer(event, key, settings, target_id, ticket)


async def handle_muted(event: Event, db_user_id: int, ticket: Any, reply_enabled: bool, target_id: int | None) -> bool:
	chat_id = event.chat_id
	if not target_id or not await models.is_user_muted(db_user_id, chat_id, target_id):
		return False
	if ticket not in checking:
		return True
	# البند 84: رسالة سابقة للحظة تنفيذ الكتم لا تُحذف ولا تستهلك عنصراً من القائمة.
	start = mute_order.since.get((db_user_id, chat_id, target_id))
	date = getattr(getattr(event, 'message', None), 'date', None)
	mid = getattr(getattr(event, 'message', None), 'id', None)
	if mute_order.before_start(start, date, mid):
		return True
	if target_id == chat_id and getattr(event, 'is_group', False) and start is None and reply_enabled:
		return await mute_confirm.ask_group(db_user_id, event, target_id)
	try:
		await event.delete()
	except Exception as e:
		# البند 45: عند فشل الحذف أو فقدان الصلاحية أو الانقطاع لا رد ولا استهلاك لعنصر،
		# وسجل الكتم لا يتغيّر؛ تُحاول الرسالة التالية الحذف من جديد بلا فحص مسبق.
		logging.warning("Mute delete failed: %s", type(e).__name__)
		return True
	if not reply_enabled:
		return True
	settings = await models.get_settings(db_user_id)
	if ticket not in checking or not settings or not settings['mute_reply'] or not settings['active_list_id'] or db_user_id in process_manager.blocked:
		return True
	await send_reply(event, db_user_id, chat_id, target_id, settings, ticket)
	return True
