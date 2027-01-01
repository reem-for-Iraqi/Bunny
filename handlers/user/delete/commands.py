import asyncio
from collections.abc import Callable, Coroutine
from typing import Any, NamedTuple

from handlers.user import confirmation
from handlers.user.delete import replies
from managers import client_events, permissions, process_manager
from managers.keywords import parse_count_arg
from utils import localization as i18n
from utils.kinds import Event
from utils.ui import discard, send_notification

from .exclusions import handle_toggle_exclude
from .scan import message_topic
from .tasks import handle_delete_messages, handle_delete_my_messages, handle_delete_person, handle_delete_range


class Words(NamedTuple):
	delete: str
	start: str
	end: str
	own: str
	exclude: str
	user: str = ''


def accepts(text: str, word: str) -> bool:
	return bool(word) and (text == word or parse_count_arg(text, word) is not None)


range_starts: dict[Any, Any] = {}
range_targets: dict[Any, Any] = {}

def forget(key: tuple[int, int]) -> None:
	range_targets.pop(key, None)
	entry = range_starts.pop(key, None)
	if entry:
		entry[1].cancel()

def remember(key: tuple[int, int], edge: int, topic: int | None = None) -> None:
	forget(key)
	# R01: الحدّ والموضوع يُخزَّنان معاً، فلا يُستهلك نطاق في موضوع آخر.
	range_targets[key] = {'topic': topic}
	loop = asyncio.get_running_loop()
	range_starts[key] = edge, loop.call_later(900, forget, key)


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

	user_kw = (cmds_dict.get('delete_user_keyword') or '').strip().lower()
	commands = Words(delete_kw, range_start_kw, range_end_kw, delete_me_kw, exclude_kw, user_kw)
	feature = classify(clean_text, commands, replies.reply_target(event))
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
	if replies.external_reply(event):
		await send_notification(db_user_id, i18n.text(db_user_id, 'delete.same'), group='delete')
		return True
	return await run_delete(event, db_user_id, clean_text, commands, feature)

def classify(clean_text: str, commands: tuple[str, ...], reply_id: int | None) -> str | None:
	words = Words(*commands)
	if not clean_text:
		return None
	if clean_text in (words.start, words.end) or accepts(clean_text, words.user):
		return 'delete_range'
	if clean_text == words.exclude:
		return 'exclude'
	if accepts(clean_text, words.own):
		return 'delete_own'
	if clean_text == words.delete:
		return 'delete_range' if reply_id else 'delete_all'
	return 'delete_count' if accepts(clean_text, words.delete) else None


async def end_range(event: Event, db_user_id: int, feature: str) -> bool:
	# R17: نهاية النطاق في دالة واحدة، بكل رفض مقصود قبل أي حذف.
	edge_id = replies.reply_target(event) or event.message.id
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
	current = message_topic(event.message)
	if stored.get('topic') != current:
		# R01: زوج العلامتين عبر موضوعين مختلفين مرفوض، ولا يبقى النطاق القديم متاحاً.
		forget(key)
		await send_notification(db_user_id, i18n.text(db_user_id, 'delete.topic'), group='delete')
		return True
	work = handle_delete_range(event, db_user_id, low, high, cmd_msg_id=event.message.id)
	if await _start_delete_task(db_user_id, event.chat_id, work, feature):
		forget(key)
	return True


async def mark_start(event: Event, db_user_id: int) -> None:
	edge_id = replies.reply_target(event) or event.message.id
	key = db_user_id, event.chat_id
	bounds: list[Any] = []
	if replies.reply_target(event) and await replies.reply_sender(event, bounds) is replies.UNRESOLVED:
		# R01: علامة بداية مربوطة برسالة لم تُقرأ لا تُخزَّن، ولا يبقى بديلها القديم متاحاً بالخطأ.
		forget(key)
	else:
		remember(key, edge_id, message_topic(event.message))
		range_targets[key]['bounds'] = bounds
	await discard(event, 'Command message')


async def exclude_reply(event: Event, db_user_id: int) -> None:
	async def exclude() -> None:
		await discard(event, 'Command message')
		await handle_toggle_exclude(event, db_user_id, replies.reply_target(event))
	await client_events.dispatch(db_user_id, 'exclude', exclude)


async def delete_from_reply(event: Event, db_user_id: int, feature: str) -> None:
	"""البند 218: رسائل الجميع من الرسالة المردود عليها حتى الأمر."""
	mid = event.message.id
	if await replies.reply_sender(event) is replies.UNRESOLVED:
		# R01: رسالة لم تُقرأ لا تُنشئ أي حذف، ولا يسقط الأمر إلى حذف الكل.
		await discard(event, 'Command message')
		return
	work = handle_delete_range(event, db_user_id, replies.reply_target(event), mid, cmd_msg_id=mid)
	await _start_delete_task(db_user_id, event.chat_id, work, feature)


async def delete_person(event: Event, db_user_id: int, count: int | None, feature: str) -> None:
	"""البند 218: رسائل شخص واحد في المحادثة كلها، أو آخر عدد منها."""
	target = await replies.reply_sender(event) if replies.reply_target(event) else None
	if target is None or target is replies.UNRESOLVED:
		await discard(event, 'Command message')
		await send_notification(db_user_id, i18n.text(db_user_id, 'delete.user_reply' if target is None else 'delete.user_unknown'), group='delete')
		return
	work = handle_delete_person(event, db_user_id, target, await replies.sender_name(event, target), count, event.message.id)
	await _start_delete_task(db_user_id, event.chat_id, work, feature)


async def delete_counted(event: Event, db_user_id: int, clean_text: str, word: str, feature: str, handler: Callable[..., Any]) -> bool:
	"""أمر الحذف وحده أو مع عدد. يعيد False إذا لم يكن النص أمرًا لهذه الكلمة."""
	if not accepts(clean_text, word):
		return False
	work = handler(event, db_user_id, count=parse_count_arg(clean_text, word), cmd_msg_id=event.message.id, start=replies.reply_target(event))
	await _start_delete_task(db_user_id, event.chat_id, work, feature)
	return True


async def run_delete(event: Event, db_user_id: int, clean_text: str, commands: tuple[str, ...], feature: str) -> bool:
	words = Words(*commands)
	replied = bool(replies.reply_target(event))
	if not clean_text:
		return False
	if replied and clean_text == words.exclude:
		await exclude_reply(event, db_user_id)
		return True
	if clean_text == words.start:
		await mark_start(event, db_user_id)
		return True
	if clean_text == words.end:
		return await end_range(event, db_user_id, feature)
	if accepts(clean_text, words.user):
		await delete_person(event, db_user_id, parse_count_arg(clean_text, words.user), feature)
		return True
	if await delete_counted(event, db_user_id, clean_text, words.own, feature, handle_delete_my_messages):
		return True
	if replied and clean_text == words.delete:
		await delete_from_reply(event, db_user_id, feature)
		return True
	return await delete_counted(event, db_user_id, clean_text, words.delete, feature, handle_delete_messages)
