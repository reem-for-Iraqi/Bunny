import asyncio
import unicodedata
from database import media
import random
import logging
from telethon import errors, types
from telethon.tl.types import MessageEntityMentionName
from managers import media_cache
from handlers.user.media_attributes import upload_options
from managers import process_manager
from handlers.user import reply_target

MAX_ITEM_CHARS = 2500

ENTITY_TYPES = {
	'bold': types.MessageEntityBold, 'italic': types.MessageEntityItalic,
	'underline': types.MessageEntityUnderline, 'strike': types.MessageEntityStrike,
	'code': types.MessageEntityCode, 'pre': types.MessageEntityPre,
	'texturl': types.MessageEntityTextUrl,
}


def utf16_len(text):
	return len(str(text).encode('utf-16-le')) // 2


def build_entities(item, mention_text, prefix, content, suffix, mention_id=None):
	# البند 164: إعادة بناء إزاحات الكيانات بعد المنشن والبادئة، وإسقاط أي كيان خارج نص العنصر.
	stored = item.get('entities') if isinstance(item, dict) else None
	if not stored:
		return None
	head = utf16_len(mention_text) + utf16_len(prefix)
	end = head + utf16_len(content)
	built = []
	for entry in stored:
		cls = ENTITY_TYPES.get(entry.get('type'))
		if cls is None:
			continue
		offset, length = head + entry['offset'], entry['length']
		if offset < head or length <= 0 or offset + length > end:
			return None
		extra = {'url': entry['url']} if entry.get('url') else {}
		built.append(cls(offset=offset, length=length, **extra))
	if mention_id:
		built.insert(0, types.MessageEntityMentionName(0, utf16_len(mention_text) - 1, mention_id))
	return built or None


def count_chars(text):
	# البند 105: العدّ لا يشمل علامات الترقيم ولا التشكيل ولا المسافات.
	return sum(1 for char in str(text) if unicodedata.category(char)[0] not in 'PZ' and unicodedata.category(char) != 'Mn')


def parse_item(item):
	if isinstance(item, dict):
		return item
	return {"type": "text", "content": str(item)}

def available(item, client=None):
	if not isinstance(item, dict) or item.get('type') not in ('voice', 'media', 'sticker'):
		return True
	try:
		path = media.resolve(item.get('file_path', ''))
		if client is not None and media_cache.lookup(client, path)[1]:
			return True
		return path.is_file() and path.stat().st_size > 0
	except (OSError, ValueError, TypeError):
		return False

async def send_item(client, chat_id, item, prefix="", suffix="", reply_to=None, mention_id=None, valid=None):
	parsed = parse_item(item)
	mention_text = ""
	parse_mode = None
	if mention_id:
		try:
			entity = await client.get_entity(mention_id)
			name = getattr(entity, 'first_name', '') or str(mention_id)
		except Exception:
			name = str(mention_id)
		mention_text = name + ' '
		length = len(name.encode('utf-16-le')) // 2

		# Only the generated name is formatted. The user's text stays literal.
		def parse_mode(text):
			return text, [MessageEntityMentionName(0, length, mention_id)]

	if valid and not valid():
		return
	content = parsed.get("content", "")
	final_msg = f"{mention_text}{prefix}{content}{suffix}"

	if parsed['type'] not in ('media', 'voice', 'sticker'):
		entities = build_entities(parsed, mention_text, prefix, content, suffix, mention_id)
		if entities:
			return await client.send_message(chat_id, final_msg, reply_to=reply_to, formatting_entities=entities)
		return await client.send_message(chat_id, final_msg, reply_to=reply_to, parse_mode=parse_mode)
	options = dict(reply_to=reply_to)
	if parsed['type'] != 'sticker':
		caption = parsed.get('caption', '')
		options.update(parse_mode=parse_mode, caption=f"{mention_text}{prefix}{caption}{suffix}".strip() or None)
	await send_media(client, chat_id, parsed, options, valid)


STALE = (errors.FileReferenceExpiredError, errors.FileReferenceInvalidError, errors.FileReferenceEmptyError)
REJECTED = STALE + (
	errors.MediaInvalidError, errors.MediaEmptyError, errors.DocumentInvalidError,
	errors.PhotoInvalidError, errors.PhotoInvalidDimensionsError, errors.ImageProcessFailedError,
	errors.PhotoContentTypeInvalidError, errors.PhotoExtInvalidError, errors.PhotoSaveFileInvalidError,
	errors.VideoContentTypeInvalidError, errors.StickerFileInvalidError, errors.StickerInvalidError,
	errors.StickerVideoBigError, errors.StickerVideoNowebmError, errors.StickerGifDimensionsError,
	errors.StickerPngDimensionsError, errors.StickerPngNopngError, errors.StickerTgsNotgsError,
	errors.MediaCaptionTooLongError, errors.SendMessageMediaInvalidError,
	errors.StickerMimeInvalidError, errors.StickerDocumentInvalidError, errors.StickersetInvalidError,
)


async def send_media(client, chat_id, item, options, valid):
	path = media.resolve(item['file_path'])
	key, handle = media_cache.lookup(client, path)
	if handle:
		try:
			return await client.send_file(chat_id, handle, **options)
		except STALE:
			media_cache.forget(key)
			if valid and not valid():
				return
			if not available(item):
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


async def try_item(client, chat_id, item, *args, **kwargs):
	# البند 105: العنصر الأطول من الحد يُتخطى وحده ولا يوقف بقية القائمة، ولا يُقصّ نصّه.
	parsed = parse_item(item)
	if parsed['type'] == 'text' and count_chars(parsed.get('content', '')) > MAX_ITEM_CHARS:
		logging.warning('Item skipped: too long')
		return False
	try:
		await send_item(client, chat_id, item, *args, **kwargs)
	except errors.MessageTooLongError as exc:
		logging.warning('Item skipped: %s', type(exc).__name__)
		return False
	except REJECTED as exc:
		if parse_item(item)['type'] not in ('media', 'sticker', 'voice'):
			raise
		logging.warning('Media skipped: %s', type(exc).__name__)
		return False
	except (OSError, ValueError):
		if available(item):
			raise
		return False
	return True


async def start_sending_task(event, reply_to, user_id, settings, items, prefix="", suffix="", loop_forever=False, mention_id=None, fallback_mention_id=None, use_list=True):
	if not items: return
	interval = max(100, settings['interval_ms']) / 1000.0
	is_random = settings['random_send']
	chat_id = event.chat_id
	client = event.client
	
	async def task_loop():
		nonlocal reply_to, mention_id
		try:
			send_list = list(items)
			if is_random:
				random.shuffle(send_list)
				
			rejected = set()
			while True:
				sent = False
				for index, item in enumerate(send_list):
					if index in rejected or not available(item, client):
						continue
					if reply_to and fallback_mention_id:
						reply_to, mention_id = await reply_target.resolve(client, chat_id, reply_to, fallback_mention_id)
						if asyncio.current_task().cancelling():
							return
					if not await try_item(client, chat_id, item, prefix, suffix, reply_to=reply_to, mention_id=mention_id):
						rejected.add(index)
						continue
					sent = True
					
					await asyncio.sleep(interval)
				if not sent or not loop_forever:
					break
			
		except Exception as e:
			logging.error("Send failed: %s", type(e).__name__)

	if await process_manager.start(user_id, chat_id, 'send', task_loop()):
		task = process_manager.active_processes[user_id][chat_id]
		task.list_id = settings['active_list_id'] if use_list else None
