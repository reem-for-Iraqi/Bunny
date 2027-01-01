"""البند 176: حدود ملفات القوائم. لا حد للعناصر ولا حذف لملف محفوظ."""
import asyncio
import shutil
from pathlib import Path
from typing import Any

import config

MEGABYTE = 1024 * 1024
TEXT_LIMIT = MEGABYTE
MEDIA_LIMIT = 50 * MEGABYTE
MEMBER_LIMIT = 500 * MEGABYTE
DISK_RESERVE = 2048 * MEGABYTE
# أحجام قيد التنزيل لكل حساب، فلا تتجاوز الملفات المتزامنة الحد معًا.
reserved: dict[Any, Any] = {}


def is_text(message: Any) -> bool:
	file = getattr(message, 'file', None)
	return bool(getattr(message, 'document', None) and ((getattr(file, 'ext', '') or '').lower() == '.txt' or getattr(file, 'mime_type', '') == 'text/plain'))


def size_of(message: Any) -> int:
	size = getattr(getattr(message, 'file', None), 'size', None)
	return size if type(size) is int and size > 0 else 0


def used(uid: int) -> int:
	folder = Path('data', 'media', str(uid))
	return sum(path.stat().st_size for path in folder.iterdir() if path.is_file()) if folder.is_dir() else 0


def free() -> int:
	return shutil.disk_usage(Path('data') if Path('data').is_dir() else Path('.')).free


async def refusal(uid: int, message: Any) -> str | None:
	"""مفتاح سبب الرفض، أو None عند القبول."""
	size = size_of(message)
	if is_text(message):
		return 'text_size' if size > TEXT_LIMIT else None
	if size > MEDIA_LIMIT:
		return 'media_size'
	if uid != config.OWNER_ID and await asyncio.to_thread(used, uid) + reserved.get(uid, 0) + size > MEMBER_LIMIT:
		return 'member_size'
	if await asyncio.to_thread(free) - sum(reserved.values()) - size < DISK_RESERVE:
		return 'disk_space'
	return None


def reserve(uid: int, message: Any, task: asyncio.Task[Any]) -> None:
	size = 0 if is_text(message) else size_of(message)
	if not size:
		return
	reserved[uid] = reserved.get(uid, 0) + size

	def release(_: asyncio.Future[Any] | asyncio.Task[Any]) -> None:
		left = reserved.get(uid, 0) - size
		if left > 0:
			reserved[uid] = left
		else:
			reserved.pop(uid, None)
	task.add_done_callback(release)
