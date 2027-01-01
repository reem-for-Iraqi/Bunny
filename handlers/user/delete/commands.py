import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

from telethon import utils

from handlers.user import confirmation
from managers import client_events, event_info, permissions, process_manager
from managers.keywords import parse_count_arg
from utils import localization as i18n
from utils.kinds import Event
from utils.ui import discard, send_notification

from .exclusions import handle_toggle_exclude
from .tasks import handle_delete_messages, handle_delete_my_messages, handle_delete_range

range_starts: dict[Any, Any] = {}
range_targets: dict[Any, Any] = {}

def forget(key: tuple[int, int]) -> None:
	range_targets.pop(key, None)
	entry = range_starts.pop(key, None)
	if entry:
		entry[1].cancel()

def remember(key: tuple[int, int], edge: int, target: int | None = None, topic: int | None = None) -> None:
	forget(key)
	# R01: الحدّ والمستهدف والموضوع تُخزَّن معاً، فلا يُستهلك نطاق في موضوع آخر.
	range_targets[key] = {'target': target, 'topic': topic}
	loop = asyncio.get_running_loop()
	range_starts[key] = edge, loop.call_later(900, forget, key)

UNRESOLVED = object()


async def reply_sender(event: Event, bounds: list[Any] | None = None) -> Any:
	# البند 106: نطاق الحذف يستهدف رسائل الشخص المردود عليه وحده، لا كل رسائل النطاق.
	# R01: «لا رد» و«رد لم يُحلّ صاحبه» حالتان مختلفتان، فلا يتحول فشل البحث إلى حذف بلا تقييد.
	fetch = getattr(event, 'get_reply_message', None)
	if fetch is None:
		return UNRESOLVED
	try:
		message = await fetch()
	except Exception:
		return UNRESOLVED
	if message is None or getattr(message, 'id', reply_target(event)) != reply_target(event):
		return UNRESOLVED
	if getattr(message, 'chat_id', event.chat_id) != event.chat_id:
		return UNRESOLVED
	if range_topic(event.message) and range_topic(message) != range_topic(event.message):
		return UNRESOLVED
	if bounds is not None and getattr(message, 'grouped_id', None):
		from .checks import resolve_message_group
		try:
			ids, gid = await resolve_message_group(event.client, event.chat_id, message.id)
		except Exception:
			return UNRESOLVED
		if gid != message.grouped_id:
			return UNRESOLVED
		bounds.extend((min(ids), max(ids)))
	return event_info.identity(message) or UNRESOLVED


def reply_target(event: Event) -> int | None:
	"""مرجع الردّ على شخص؛ مرجع الموضوع لا يُعدّ ردّاً (البندان 106 و109)."""
	header = getattr(event.message, 'reply_to', None)
	if header is None:
		return getattr(event.message, 'reply_to_msg_id', None)
	top = getattr(header, 'reply_to_top_id', None)
	if (top and top == getattr(header, 'reply_to_msg_id', None)) or (not top and getattr(header, 'forum_topic', False)):
		return None
	return getattr(event.message, 'reply_to_msg_id', None)

def external_reply(event: Event) -> bool:
	header = getattr(event.message, 'reply_to', None)
	peer = getattr(header, 'reply_to_peer_id', None)
	if peer is None:
		return False
	try:
		return utils.get_peer_id(peer) != event.chat_id
	except (TypeError, ValueError):
		return True

async def _start_delete_task(db_user_id: int, chat_id: int, coro: Coroutine[Any, Any, Any], feature: str) -> bool | None:
	await confirmation.supersede(db_user_id, chat_id)
	return await process_manager.start(db_user_id, chat_id, 'delete', coro, feature=feature)

async def process_delete_command(event: Event, db_user_id: int, cmds_dict: dict[str, Any] | None, is_outgoing: bool) -> bool:
	if not is_outgoing:
		return False

	text = event.message.message or ""
	clean_text = text.strip().lower()
	if not clean_text:
		return False

	cmds_dict = cmds_dict or {}
	delete_kw = (cmds_dict.get('delete_keyword') or 'delete').strip().lower()
	range_start_kw = (cmds_dict.get('delete_start_keyword') or 'delstart').strip().lower()
	range_end_kw = (cmds_dict.get('delete_end_keyword') or 'delend').strip().lower()
	delete_me_kw = (cmds_dict.get('delete_me_keyword') or 'delme').strip().lower()
	exclude_kw = (cmds_dict.get('delete_exclude_keyword') or 'delexclude').strip().lower()

	commands = (delete_kw, range_start_kw, range_end_kw, delete_me_kw, exclude_kw)
	feature = classify(clean_text, commands, reply_target(event))
	if not feature:
		return False
	if clean_text == range_start_kw:
		forget((db_user_id, event.chat_id))
	if not await permissions.require(db_user_id, feature):
		return True
	if feature == 'delete_all' and getattr(event, 'is_private', False) is True:
		# البند 183: حذف السجل الكامل معطّل في الخاص. يُحذف الأمر وحده.
		await discard(event, 'Command message')
		await send_notification(db_user_id, i18n.text(db_user_id, 'delete.private_full'), group='delete')
		return True
	if external_reply(event):
		await send_notification(db_user_id, i18n.text(db_user_id, 'delete.same'), group='delete')
		return True
	return await run_delete(event, db_user_id, clean_text, commands, feature)

def classify(clean_text: str, commands: tuple[str, str, str, str, str], reply_id: int | None) -> str | None:
	delete_kw, range_start_kw, range_end_kw, delete_me_kw, exclude_kw = commands
	if clean_text in commands or any(parse_count_arg(clean_text, kw) for kw in (delete_kw, delete_me_kw)):
		if clean_text in (range_start_kw, range_end_kw):
			return 'delete_range'
		elif clean_text == exclude_kw:
			return 'exclude'
		elif clean_text == delete_me_kw or parse_count_arg(clean_text, delete_me_kw):
			return 'delete_own'
		elif clean_text != delete_kw:
			return 'delete_count'
		return 'delete_range' if reply_id else 'delete_all'
	return None

def range_topic(message: Any) -> int | None:
	from .scan import message_topic
	header = getattr(message, 'reply_to', None)
	if getattr(header, 'forum_topic', False) or getattr(header, 'reply_to_top_id', None):
		return message_topic(message)
	return None


async def end_range(event: Event, db_user_id: int, feature: str) -> bool:
	# R17: نهاية النطاق في دالة واحدة، بكل رفض مقصود قبل أي حذف.
	edge_id = reply_target(event) or event.message.id
	key = (db_user_id, event.chat_id)
	entry = range_starts.get(key)
	if not entry or entry[1].when() <= asyncio.get_running_loop().time():
		forget(key)
		await send_notification(db_user_id, i18n.text(db_user_id, 'delete.range_no_start'), group='delete')
		return True
	low, high = sorted((entry[0], edge_id))
	stored = range_targets.get(key) or {}
	if stored.get('bounds'):
		low = min(low, stored['bounds'][0])
		high = max(high, stored['bounds'][1])
	current = range_topic(event.message)
	if stored.get('topic') != current:
		# R01: زوج العلامتين عبر موضوعين مختلفين مرفوض، ولا يبقى النطاق القديم متاحاً.
		forget(key)
		await send_notification(db_user_id, i18n.text(db_user_id, 'delete.topic'), group='delete')
		return True
	target_id = stored.get('target')
	work = handle_delete_range(event, db_user_id, low, high, cmd_msg_id=event.message.id, target_id=target_id)
	if await _start_delete_task(db_user_id, event.chat_id, work, feature):
		forget(key)
	return True


async def mark_start(event: Event, db_user_id: int) -> None:
	edge_id = reply_target(event) or event.message.id
	key = db_user_id, event.chat_id
	bounds: list[Any] = []
	target_id = await reply_sender(event, bounds) if reply_target(event) else None
	if target_id is UNRESOLVED:
		# R01: علامة بداية مربوطة بردّ لم يُحلّ صاحبه لا تُخزَّن، ولا يبقى بديلها القديم متاحاً بالخطأ.
		forget(key)
	else:
		remember(key, edge_id, target_id, range_topic(event.message))
		range_targets[key]['bounds'] = bounds
	await discard(event, 'Command message')


async def exclude_reply(event: Event, db_user_id: int) -> None:
	async def exclude() -> None:
		await discard(event, 'Command message')
		await handle_toggle_exclude(event, db_user_id, reply_target(event))
	await client_events.dispatch(db_user_id, 'exclude', exclude)


async def delete_from_reply(event: Event, db_user_id: int, feature: str) -> None:
	mid = event.message.id
	target_id = await reply_sender(event)
	if target_id is UNRESOLVED:
		# R01: ردّ بلا صاحب محدد لا يُنشئ أي حذف، ولا يسقط إلى حذف الكل.
		await discard(event, 'Command message')
		return
	work = handle_delete_range(event, db_user_id, reply_target(event), mid, cmd_msg_id=mid, target_id=target_id)
	await _start_delete_task(db_user_id, event.chat_id, work, feature)


async def delete_counted(event: Event, db_user_id: int, clean_text: str, word: str, feature: str, handler: Callable[..., Any]) -> bool:
	"""أمر الحذف وحده أو مع عدد. يعيد False إذا لم يكن النص أمرًا لهذه الكلمة."""
	count = parse_count_arg(clean_text, word)
	if count is None and (not word or clean_text != word):
		return False
	work = handler(event, db_user_id, count=count, cmd_msg_id=event.message.id, start=reply_target(event))
	await _start_delete_task(db_user_id, event.chat_id, work, feature)
	return True


async def run_delete(event: Event, db_user_id: int, clean_text: str, commands: tuple[str, str, str, str, str], feature: str) -> bool:
	delete_kw, range_start_kw, range_end_kw, delete_me_kw, exclude_kw = commands
	replied = bool(reply_target(event))
	if replied and clean_text and clean_text == exclude_kw:
		await exclude_reply(event, db_user_id)
		return True
	if clean_text and clean_text == range_start_kw:
		await mark_start(event, db_user_id)
		return True
	if clean_text and clean_text == range_end_kw:
		return await end_range(event, db_user_id, feature)
	if await delete_counted(event, db_user_id, clean_text, delete_me_kw, feature, handle_delete_my_messages):
		return True
	if replied and clean_text and clean_text == delete_kw:
		await delete_from_reply(event, db_user_id, feature)
		return True
	return await delete_counted(event, db_user_id, clean_text, delete_kw, feature, handle_delete_messages)
