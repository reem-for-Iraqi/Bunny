"""تنزيل ملفات القوائم والتحقق من اكتمالها."""
import re
import uuid
from pathlib import Path
from typing import Any

from telethon import types

from handlers.user import list_text, upload_limits
from handlers.user.list_items import MAX_ITEM_CHARS, count_chars, regroup
from handlers.user.media_attributes import describe
from utils.kinds import Event


def expected_size(message: Any) -> int | None:
	document = message.document
	if isinstance(document, types.Document):
		return document.size
	photo = getattr(message, 'photo', None)
	if isinstance(photo, types.Photo) and not photo.video_sizes:
		# Only use a trustworthy byte count for the actual Telegram rendition.
		sizes = [size.size for size in photo.sizes if isinstance(size, types.PhotoSize)]
		if sizes and all(isinstance(size, (types.PhotoSize, types.PhotoSizeEmpty)) for size in photo.sizes):
			return max(sizes)
	return None


def check_size(actual: int, message: Any) -> None:
	expected = expected_size(message)
	if not actual or (expected and expected > 0 and expected != actual):
		raise ValueError('Incomplete media download')


async def download(event: Event, data: dict[str, Any]) -> list[dict[str, Any]]:
	message = event.message
	ext = getattr(message.file, 'ext', '') or ''
	if upload_limits.is_text(message):
		content = await event.client.download_media(message, file=bytes)
		check_size(len(content or b''), message)
		# البند 193: السطر الأطول من الحد لا يُحفظ، والشاشة تعرض العدد المحفوظ وحده.
		return [item for item in list_text.lines(content.decode('utf-8', errors='ignore')) if count_chars(item['content']) <= MAX_ITEM_CHARS]

	folder = Path('data', 'media', str(event.sender_id))
	folder.mkdir(parents=True, exist_ok=True)
	if not re.fullmatch(r'\.[A-Za-z0-9]{1,16}', ext):
		ext = '.bin'
	path = folder / (uuid.uuid4().hex + ext)
	try:
		saved = await event.client.download_media(message, file=str(path))
		if not saved or not path.is_file():
			raise ValueError
		check_size(path.stat().st_size, message)
		item = {"type": "media", "file_path": path.as_posix(), **describe(message)}
		if message.sticker:
			item.update(type='sticker', alt=getattr(message.file, 'emoji', '') or '')
		else:
			item.update(type='voice' if message.voice else 'media', caption=message.message or '')
		data.setdefault('drafts', set()).add(str(path))
		return [item]
	except BaseException:
		path.unlink(missing_ok=True)
		raise


async def download_album(event: Event, data: dict) -> list:
	# البند 89: ألبوم واحد يُحفظ عنصراً واحداً يحمل أجزاءه بترتيب وصولها.
	items = []
	try:
		for part in getattr(event, 'parts', [event]):
			items.extend(await download(part, data))
	except BaseException:
		for item in items:
			if item['type'] == 'text':
				continue
			path = Path(item['file_path'])
			path.unlink(missing_ok=True)
			# البند 171: المسودة تحفظ المسار بصيغة نظام التشغيل.
			data.setdefault('drafts', set()).discard(str(path))
		raise
	return regroup(items)
