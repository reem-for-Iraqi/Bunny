"""الرسالة المردود عليها وصاحبها وموضوعها."""
from typing import Any

from telethon import utils

from managers import event_info
from utils.kinds import Event

from .scan import message_topic

UNRESOLVED = object()


async def reply_sender(event: Event, bounds: list[Any] | None = None) -> Any:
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
	if message_topic(event.message) and message_topic(message) != message_topic(event.message):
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


async def sender_name(event: Event, target: int) -> str:
	try:
		person = await (await event.get_reply_message()).get_sender()
		return getattr(person, 'first_name', None) or getattr(person, 'title', None) or str(target)
	except Exception:
		return str(target)
