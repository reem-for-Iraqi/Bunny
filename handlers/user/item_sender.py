"""إرسال عنصر واحد من القائمة."""
import logging
from collections.abc import Callable
from typing import Any

from telethon import errors, types
from telethon.tl.types import MessageEntityMentionName

from database import media
from handlers.user import list_cycle, list_items
from handlers.user.media_attributes import upload_options
from managers import limits, media_cache
from utils.kinds import Client


async def send_from(items: Any, client: Client, chat_id: int, prefix: str = "", suffix: str = "", reply_to: int | None = None, mention_id: int | None = None, valid: Callable[..., Any] | None = None) -> bool:
	# البند 126: استهلاك عنصر واحد من طابور وإرساله خطوة واحدة يشاركها رد الكتم والرد التفاعلي.
	if not items:
		return False
	item = items.popleft()
	# R12: نفس فحص الأهلية والطول في كل أوضاع الإرسال، فالزائد عن الحد يُتخطى بلا قصّ ولا حذف.
	if list_items.too_long(item):
		logging.warning('Item skipped: too long')
		return False
	await send_item(client, chat_id, item, prefix, suffix, reply_to=reply_to, mention_id=mention_id, valid=valid)
	if isinstance(items, list_cycle.ListCycle):
		items.last = item
	return True


class MentionUnavailable(Exception):
	pass


async def resolve_name(client: Client, mention_id: int, entities: dict[int, str] | None = None) -> str:
	# البند 100: الاسم يُجلب مرة واحدة لكل عملية إرسال؛ التجديد مرة واحدة يقع عند خطأ الكيان في try_item.
	if entities is not None and mention_id in entities:
		return entities[mention_id]
	try:
		entity = await client.get_entity(mention_id)
		# R12: لا يُستبدل الاسم الغائب برقم؛ يُجرَّب الاسم ثم اللقب ثم المعرّف النصي، وإلا يتوقف الإرسال.
		name = (getattr(entity, 'first_name', '') or getattr(entity, 'title', '')
			or getattr(entity, 'username', '') or '')
		if not isinstance(name, str) or not name.strip():
			raise ValueError('No usable name')
	except limits.WAITS:
		raise
	except Exception as exc:
		# البند 101: لا يُرسل رقم مكان الاسم؛ تعذّر التحقق يوقف الإرسال برسالة للمالك.
		raise MentionUnavailable(str(mention_id)) from exc
	if entities is not None:
		entities[mention_id] = name
	return name


async def send_item(client: Client, chat_id: int, item: dict[str, Any] | str, prefix: str = "", suffix: str = "", reply_to: int | None = None, mention_id: int | None = None, valid: Any = None, entities: dict[int, str] | None = None) -> Any:
	parsed = list_items.parse_item(item)
	mention_text = ""
	parse_mode = None
	if mention_id:
		name = await resolve_name(client, mention_id, entities)
		mention_text = name + ' '
		length = len(name.encode('utf-16-le')) // 2

		# Only the generated name is formatted. The user's text stays literal.
		def parse_mode(text: str) -> tuple[str, list[Any]]:
			return text, [MessageEntityMentionName(0, length, mention_id)]

	if valid and not valid():
		return None
	content = parsed.get("content", "")
	final_msg = f"{mention_text}{prefix}{content}{suffix}"

	if parsed['type'] == 'album':
		return await send_album(client, chat_id, parsed, mention_text, prefix, suffix, reply_to, parse_mode, valid)
	if parsed['type'] not in ('media', 'voice', 'sticker'):
		formatting = list_items.build_entities(parsed, mention_text, prefix, content, suffix)
		if formatting:
			if mention_id:
				formatting = [*await mention_mark(client, parse_mode), *formatting]
			return await client.send_message(chat_id, final_msg, reply_to=reply_to, formatting_entities=formatting)
		return await client.send_message(chat_id, final_msg, reply_to=reply_to, parse_mode=parse_mode)
	options: dict[str, Any] = dict(reply_to=reply_to)
	if parsed['type'] != 'sticker':
		caption = parsed.get('caption', '')
		options.update(parse_mode=parse_mode, caption=f"{mention_text}{prefix}{caption}{suffix}".strip() or None)
	return await send_media(client, chat_id, parsed, options, valid)


STALE = (errors.FileReferenceExpiredError, errors.FileReferenceInvalidError, errors.FileReferenceEmptyError)
REJECTED = (
	*STALE,
	errors.MediaInvalidError, errors.MediaEmptyError, errors.DocumentInvalidError,
	errors.PhotoInvalidError, errors.PhotoInvalidDimensionsError, errors.ImageProcessFailedError,
	errors.PhotoContentTypeInvalidError, errors.PhotoExtInvalidError, errors.PhotoSaveFileInvalidError,
	errors.VideoContentTypeInvalidError, errors.StickerFileInvalidError, errors.StickerInvalidError,
	errors.StickerVideoBigError, errors.StickerVideoNowebmError, errors.StickerGifDimensionsError,
	errors.StickerPngDimensionsError, errors.StickerPngNopngError, errors.StickerTgsNotgsError,
	errors.MediaCaptionTooLongError, errors.SendMessageMediaInvalidError, errors.StickerMimeInvalidError,
	errors.StickerDocumentInvalidError, errors.StickersetInvalidError,
)


async def mention_mark(client: Client, parse_mode: Callable[..., Any]) -> list[Any]:
	"""رابط الاسم كما يطلبه تيليجرام عند إرسال التنسيق جاهزًا. إذا تعذّر يبقى الاسم نصًا."""
	(mark,) = parse_mode('')[1]
	try:
		return [types.InputMessageEntityMentionName(mark.offset, mark.length, await client.get_input_entity(mark.user_id))]
	except (ValueError, TypeError):
		return []


async def send_album(client: Client, chat_id: int, item: dict[str, Any], mention_text: str, prefix: str, suffix: str, reply_to: int | None, parse_mode: Callable[..., Any] | None, valid: Callable[..., Any] | None) -> Any:
	parts = list_items.album_parts(item)
	if not parts:
		return None
	if len(parts) == 1:
		return await send_item(client, chat_id, parts[0], prefix, suffix, reply_to=reply_to)
	if valid and not valid():
		return None
	files, captions = [], []
	for index, part in enumerate(parts):
		files.append(media.resolve(part['file_path']))
		caption = part.get('caption', '')
		head = f"{mention_text}{prefix}" if index == 0 else ''
		tail = suffix if index == len(parts) - 1 else ''
		captions.append(f"{head}{caption}{tail}".strip() or None)
	# البند 89 مع R11: الألبوم يُرسل وحدة واحدة بترتيبه، ولا يُقتطع صامتاً فوق حدّ تيليجرام.
	if len(files) > 10:
		raise ValueError('Album exceeds the ten-part limit')
	if parse_mode:
		# البند 212: رابط المنشن لوصف الجزء الأول وحده، وبقية الأوصاف نص عادي.
		marks: list[list[Any]] = [await mention_mark(client, parse_mode), *([] for _ in files[1:])]
		return await client.send_file(chat_id, files, caption=[text or '' for text in captions], reply_to=reply_to, formatting_entities=marks)
	return await client.send_file(chat_id, files, caption=captions, reply_to=reply_to, parse_mode=None)


async def send_media(client: Client, chat_id: int, item: dict[str, Any], options: dict[str, Any], valid: Any) -> Any:
	path = media.resolve(item['file_path'])
	key, handle = media_cache.lookup(client, path)
	if handle:
		try:
			return await client.send_file(chat_id, handle, **options)
		except STALE:
			media_cache.forget(key)
			if valid and not valid():
				return None
			if not list_items.available(item):
				raise
	upload = upload_options(item)
	try:
		message = await client.send_file(chat_id, str(path), **upload, **options)
	except errors.StickersetInvalidError:
		if item['type'] != 'sticker' or (valid and not valid()):
			raise
		if isinstance(upload['attributes'][-1].stickerset, types.InputStickerSetEmpty):
			raise
		upload['attributes'][-1].stickerset = types.InputStickerSetEmpty()
		message = await client.send_file(chat_id, str(path), **upload, **options)
	media_cache.remember(key, message)
	return message
