"""تجميع أجزاء الألبوم المرسل إلى البوت قبل حفظه."""
import asyncio
import time
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

from utils.kinds import Event

# R11: مدخل البوت يستقبل NewMessage لا AlbumEvent، فتُجمَّع أجزاء الألبوم هنا بمعرّف المجموعة.
BOT_ALBUM_DELAY = 0.4
# أقصى انتظار لألبوم واحد، فلا يتأخر الحفظ بسببه.
ALBUM_WAIT = 10
MAX_ALBUM_PARTS = 10
bot_albums: dict[Any, Any] = {}


def album_key(event: Event, grouped: int) -> Any:
	return event.sender_id, getattr(event, 'chat_id', None), grouped


def release_album(key: str | tuple[int, int, int], task: asyncio.Task[Any]) -> None:
	if bot_albums.get(key, {}).get('task') is task:
		bot_albums.pop(key, None)


def drop_album(key: str | tuple[int, int, int]) -> dict[str, Any]:
	entry = bot_albums.pop(key, None)
	if entry and entry.get('task') and not entry['task'].done():
		entry['task'].cancel()
	return entry


@contextmanager
def handling(entry: dict[str, Any]) -> Iterator[None]:
	"""الأجزاء تُعالج واحدًا بعد الآخر، فلا يُحسب زمن طلبات الجزء الحالي من مدة الهدوء."""
	entry['busy'] += 1
	try:
		yield
	finally:
		entry['busy'] -= 1
		entry['last'] = time.monotonic()


async def quiet(entry: dict[str, Any]) -> None:
	"""البند 209: ينتهي الألبوم بسكوت قصير بعد آخر جزء، أو باكتماله."""
	end = time.monotonic() + ALBUM_WAIT
	while len(entry['parts']) < MAX_ALBUM_PARTS:
		now = time.monotonic()
		left = entry['last'] + BOT_ALBUM_DELAY - now
		if now >= end or (left <= 0 and not entry['busy']):
			return
		await asyncio.sleep(min(max(left, .05), end - now))


async def flush_album(key: str | tuple[int, int, int]) -> Any:
	entry = bot_albums.get(key)
	if entry:
		await quiet(entry)
	entry = bot_albums.pop(key, None)
	if not entry:
		return None
	parts = sorted(entry['parts'], key=lambda part: getattr(part.message, 'id', 0) or 0)
	group = SimpleNamespace(client=entry['client'], sender_id=parts[0].sender_id,
		chat_id=getattr(parts[0], 'chat_id', None), parts=parts, message=parts[0].message)
	return group


def drop_account(user_id: int) -> None:
	# R11: لا يبقى جزء مجمّع ولا مهمة تفريغ بعد خروج الحساب أو إزالته.
	for key in [key for key in bot_albums if key[0] == user_id]:
		drop_album(key)


async def flush_pending(user_id: int) -> None:
	# R11: لا يُحفظ شيء قبل تفريغ المجموعات المعلّقة، فلا يضيع جزء وصل قبل الحفظ بلحظة.
	tasks = [entry['task'] for key, entry in list(bot_albums.items())
		if key[0] == user_id and entry.get('task') is not None]
	for task in tasks:
		if not task.done():
			await asyncio.gather(task, return_exceptions=True)
