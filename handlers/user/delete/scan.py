"""قراءة رسائل المحادثة ومعرفة إن كان العدد يغطي سجلها."""
from collections.abc import AsyncGenerator
from contextlib import aclosing, nullcontext
from typing import Any

from managers import limits
from utils.kinds import Client

PREVIEW_LIMIT = 1000


def message_topic(msg: Any) -> int | None:
	reply = getattr(msg, 'reply_to', None)
	if reply is None:
		return None
	return getattr(reply, 'reply_to_top_id', None) or getattr(reply, 'reply_to_msg_id', None)


def matches(msg: Any, chat_id: int, low: int, high: int, cmd_id: int | None, sender: int | str | None) -> bool:
	if msg.id == cmd_id or msg.id < low or (high and msg.id >= high):
		return False
	if getattr(msg, 'chat_id', chat_id) != chat_id:
		return False
	return sender in (None, 'me') or getattr(msg, 'sender_id', None) == sender


async def history(client: Client, chat_id: int, options: dict[str, Any]) -> AsyncGenerator[Any, None]:
	# البند 182: انتظار القراءة صامت ضمن الحد، ثم تُستأنف من آخر رسالة وصلت.
	while True:
		stream = client.iter_messages(chat_id, **options)
		try:
			async with aclosing(stream) if hasattr(stream, 'aclose') else nullcontext(stream):
				async for msg in stream:
					options['max_id'] = msg.id
					yield msg
			return
		except limits.WAITS as exc:
			await limits.pause(exc)


async def messages_in_range(client: Client, chat_id: int, low: int, high: int, cmd_id: int | None, own: bool, topic: int | None = None, from_user: Any = None) -> AsyncGenerator[Any, None]:
	me = await client.get_me() if own and not from_user else None
	options = {'min_id': max(0, low - 1), 'max_id': high}
	if from_user:
		options['from_user'] = from_user
	async with aclosing(history(client, chat_id, options)) as rows:
		async for msg in rows:
			if not matches(msg, chat_id, low, high, cmd_id, from_user):
				continue
			if topic is not None and message_topic(msg) != topic:
				continue
			if own and not (msg.out or (me is not None and msg.sender_id == me.id)):
				continue
			yield msg


async def history_state(client: Client, chat_id: int, count: int, high: int = 0, cmd_id: int | None = None, topic: int | None = None) -> str:
	# Read the same scope and album units as execution, with a fixed work ceiling.
	try:
		seen = set()
		async with aclosing(messages_in_range(client, chat_id, 0, high, cmd_id, False, topic)) as rows:
			scanned = 0
			async for msg in rows:
				gid = getattr(msg, 'grouped_id', None)
				seen.add(('g', gid) if gid else ('m', msg.id))
				if len(seen) > count:
					return 'smaller'
				scanned += 1
				if scanned >= 10000:
					return 'unknown'
		return 'covers'
	except Exception:
		return 'unknown'
