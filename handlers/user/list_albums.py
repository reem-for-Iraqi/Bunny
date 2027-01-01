"""تجميع أجزاء الألبوم المرسل إلى البوت قبل حفظه."""
import asyncio
from types import SimpleNamespace
from typing import Any

from utils.kinds import Event

# R11: مدخل البوت يستقبل NewMessage لا AlbumEvent، فتُجمَّع أجزاء الألبوم هنا بمعرّف المجموعة.
BOT_ALBUM_DELAY = 0.4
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


async def flush_album(key: str | tuple[int, int, int]) -> Any:
	await asyncio.sleep(BOT_ALBUM_DELAY)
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
