import asyncio
import json
from collections import deque
from database import models
from managers import limits, permissions
import unicodedata
from database import media
import random
import logging
from telethon import errors, types
from telethon.tl.types import MessageEntityMentionName
from managers import media_cache
from handlers.user.media_attributes import upload_options
from managers import process_manager
from utils import localization as i18n
from utils.ui import send_notification
from handlers.user import reply_target

MAX_ITEM_CHARS = 2500
# البند 196: حدّا السرعة بالملي ثانية، ويُطبّقان أيضًا على قيمة محفوظة قبل اعتمادهما.
MIN_INTERVAL = 50
MAX_INTERVAL = 30 * 60 * 1000
# البند 174: ثلاثة تأخرات متتالية دون تأكيد توقف الإرسال.
MAX_TIMEOUTS = 3
UNKNOWN = 'unknown'

ENTITY_TYPES = {
	'bold': types.MessageEntityBold, 'italic': types.MessageEntityItalic,
	'underline': types.MessageEntityUnderline, 'strike': types.MessageEntityStrike,
	'code': types.MessageEntityCode, 'pre': types.MessageEntityPre,
	'texturl': types.MessageEntityTextUrl,
}


def utf16_len(text):
	return len(str(text).encode('utf-16-le')) // 2


def entity_fields(entry):
	if not isinstance(entry, dict) or not isinstance(entry.get('type'), str):
		return None
	cls = ENTITY_TYPES.get(entry['type'])
	if cls is types.MessageEntityPre:
		language = entry.get('language')
		return cls, dict(language=language if isinstance(language, str) else '')
	if cls is types.MessageEntityTextUrl:
		url = entry.get('url')
		if not isinstance(url, str) or not url.strip():
			return None
		return cls, dict(url=url)
	return (cls, {}) if cls else None


def build_entities(item, mention_text, prefix, content, suffix, mention_id=None):
	stored = item.get('entities') if isinstance(item, dict) else None
	if not isinstance(stored, list) or not stored:
		return None
	head = utf16_len(mention_text) + utf16_len(prefix)
	bounds = {0}
	end = 0
	for char in content:
		end += 2 if ord(char) > 65535 else 1
		bounds.add(end)
	built = []
	for entry in stored:
		fields = entity_fields(entry)
		if not fields:
			return None
		offset, length = entry.get('offset'), entry.get('length')
		if type(offset) is not int or type(length) is not int or length <= 0:
			return None
		if offset not in bounds or offset + length not in bounds:
			return None
		cls, extra = fields
		built.append(cls(offset=head + offset, length=length, **extra))
	if mention_id:
		built.insert(0, types.MessageEntityMentionName(0, utf16_len(mention_text) - 1, mention_id))
	return built or None


def count_chars(text: str) -> int:
	# البند 105: العدّ لا يشمل علامات الترقيم ولا التشكيل ولا المسافات.
	return sum(1 for char in str(text) if unicodedata.category(char)[0] not in 'PZ' and unicodedata.category(char) != 'Mn')


def parse_item(item) -> dict:
	if isinstance(item, dict):
		return item
	return {"type": "text", "content": str(item)}

class ListCycle(deque):
	"""A private cursor over one snapshot. Refresh only at a cycle boundary."""
	def __init__(self, items, ready=False, *, list_id=None, shuffle=False):
		super().__init__()
		self.list_id = list_id
		self.ready = ready
		self.version = models.list_version(list_id)
		self.source = tuple(items)
		self.last = None
		self.waiting = False
		self.begin(shuffle)

	def begin(self, shuffle):
		order = list(self.source)
		if shuffle and order:
			random.shuffle(order)
			if order[0] == self.last:
				for i, item in enumerate(order):
					if item != self.last:
						order[0], order[i] = item, order[0]
						break
		self.extend(order)

	async def refresh(self, uid):
		version = models.list_version(self.list_id)
		if self.version is not version:
			row = await models.get_list(self.list_id, uid)
			if not row:
				return False
			self.version = version
			self.source = tuple(stored_items(row['content']))
			self.ready = row['is_ready']
		return not self.ready or permissions.allowed(uid, 'ready')

	async def preferences(self, uid, settings=None):
		if not self.list_id or not permissions.allowed(uid, 'repeat_list'):
			return None
		if settings is None:
			settings = await models.get_settings(uid)
		if settings and settings.get('repeat_list') and permissions.allowed(uid, 'repeat_list'):
			return settings

	async def end_reply(self, uid, client):
		drop_unavailable(self, client)
		if not self and not asyncio.current_task().cancelling():
			self.waiting = bool(await self.preferences(uid))
			if not self.waiting:
				self.finish()

	async def prepare_reply(self, uid, client, settings=None):
		# A reply cycle starts only on the next eligible incoming event.
		if self.waiting:
			self.waiting = False
			if not await self.advance(uid, client, settings):
				self.finish()
		drop_unavailable(self, client)
		return bool(self)

	async def advance(self, uid, client, settings=None):
		settings = await self.preferences(uid, settings)
		if not settings or not await self.refresh(uid):
			return False
		if not permissions.allowed(uid, 'repeat_list'):
			return False
		self.source = tuple(item for item in self.source if available(item, client) and not too_long(item))
		self.begin(settings['random_send'])
		return bool(self)

	def finish(self):
		self.waiting = False
		self.clear()
		self.source = ()
		self.last = None


async def send_from(items, client, chat_id, prefix="", suffix="", reply_to=None, mention_id=None, valid=None) -> bool:
	# البند 126: استهلاك عنصر واحد من طابور وإرساله خطوة واحدة يشاركها رد الكتم والرد التفاعلي.
	if not items:
		return False
	item = items.popleft()
	# R12: نفس فحص الأهلية والطول في كل أوضاع الإرسال، فالزائد عن الحد يُتخطى بلا قصّ ولا حذف.
	if too_long(item):
		logging.warning('Item skipped: too long')
		return False
	await send_item(client, chat_id, item, prefix, suffix, reply_to=reply_to, mention_id=mention_id, valid=valid)
	if isinstance(items, ListCycle):
		items.last = item
	return True


def too_long(item):
	# البند 105 مع R12: الحد 2500 حرفاً يُطبَّق قبل نداء تيليجرام في كل الأوضاع.
	parsed = parse_item(item)
	return parsed['type'] == 'text' and count_chars(parsed.get('content', '')) > MAX_ITEM_CHARS


def drop_unavailable(items, client=None):
	# البند 126: تخطّي العناصر غير المتاحة من مقدمة الطابور منطق واحد يشاركه الإرسال والتفاعل ورد الكتم.
	while items and not available(items[0], client):
		items.popleft()


def regroup(parts):
	# البند 168: النص يُرسل وحده، والألبوم يجمع الوسائط فقط في موضع أول وسيط.
	files = [part for part in parts if part.get('type') != 'text']
	if len(files) < 2:
		return parts
	album = {'type': 'album', 'parts': files}
	return [album if part is files[0] else part for part in parts if part is files[0] or part.get('type') == 'text']


def stored_items(content):
	# البند 168: القوائم المحفوظة قبل الإصلاح تُقرأ مفصولة دون تعديل القاعدة.
	result = []
	for item in json.loads(content):
		parts = album_parts(item) if isinstance(item, dict) and item.get('type') == 'album' else ()
		if any(part.get('type') == 'text' for part in parts):
			result.extend(regroup(parts))
		else:
			result.append(item)
	return result


def album_parts(item):
	# البند 89: الألبوم عنصر واحد يحمل أجزاءه بترتيبها، وكل جزء ملف مستقل.
	return [part for part in item.get('parts') or [] if isinstance(part, dict)]


def available(item, client=None) -> bool:
	if isinstance(item, dict) and item.get('type') == 'album':
		parts = album_parts(item)
		return bool(parts) and all(available(part, client) for part in parts)
	if not isinstance(item, dict) or item.get('type') not in ('voice', 'media', 'sticker'):
		return True
	try:
		path = media.resolve(item.get('file_path', ''))
		if client is not None and media_cache.lookup(client, path)[1]:
			return True
		return path.is_file() and path.stat().st_size > 0
	except (OSError, ValueError, TypeError):
		return False

class MentionUnavailable(Exception):
	pass


async def resolve_name(client, mention_id, entities=None):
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


async def send_item(client, chat_id, item, prefix="", suffix="", reply_to=None, mention_id=None, valid=None, entities=None):
	parsed = parse_item(item)
	mention_text = ""
	parse_mode = None
	if mention_id:
		name = await resolve_name(client, mention_id, entities)
		mention_text = name + ' '
		length = len(name.encode('utf-16-le')) // 2

		# Only the generated name is formatted. The user's text stays literal.
		def parse_mode(text):
			return text, [MessageEntityMentionName(0, length, mention_id)]

	if valid and not valid():
		return
	content = parsed.get("content", "")
	final_msg = f"{mention_text}{prefix}{content}{suffix}"

	if parsed['type'] == 'album':
		return await send_album(client, chat_id, parsed, mention_text, prefix, suffix, reply_to, parse_mode, valid)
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


async def send_album(client, chat_id, item, mention_text, prefix, suffix, reply_to, parse_mode, valid):
	parts = album_parts(item)
	if not parts:
		return
	if len(parts) == 1:
		return await send_item(client, chat_id, parts[0], prefix, suffix, reply_to=reply_to)
	if valid and not valid():
		return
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
	return await client.send_file(chat_id, files, caption=captions, reply_to=reply_to, parse_mode=parse_mode)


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
	if too_long(item):
		logging.warning('Item skipped: too long')
		return False
	try:
		await send_item(client, chat_id, item, *args, **kwargs)
	except (TimeoutError, errors.TimedOutError):
		# البند 174: قد تكون وصلت، فلا تُعاد الآن ويبقى العنصر لدورته التالية.
		logging.warning('Send outcome unknown after timeout')
		return UNKNOWN
	except errors.MessageTooLongError as exc:
		logging.warning('Item skipped: %s', type(exc).__name__)
		return False
	except REJECTED as exc:
		if parse_item(item)['type'] not in ('media', 'sticker', 'voice', 'album'):
			raise
		logging.warning('Media skipped: %s', type(exc).__name__)
		# R12: رفض وسيط لا يمسّ ذاكرة الأسماء؛ إبطال الكيان يخص خطأ الكيان وحده.
		return False
	except (OSError, ValueError):
		if available(item):
			raise
		return False
	return True


async def resolve_candidate(client, user_id, chat_id, candidate, fallback_mention_id):
	# R17: حلّ المرجع في دالة واحدة، وفشله يرجع إلى المنشن بلا كسر الحلقة.
	if candidate is None:
		return None, fallback_mention_id
	try:
		return await reply_target.resolve(client, user_id, chat_id, candidate, fallback_mention_id)
	except Exception:
		return None, fallback_mention_id


class ReplyContext:
	def __init__(self, reply, mention, fallback):
		self.origin = self.reply = reply
		self.explicit = self.mention = mention
		self.fallback = fallback
		self.validated = None
		self.entities = {}
		self.timeouts = 0

	async def resolve(self, client, uid, chat):
		if not self.fallback:
			return
		candidate = reply_target.candidate(uid, chat, self.fallback, self.reply, self.origin)
		if candidate != self.validated or candidate is None:
			self.validated = candidate
			self.reply, mention = await resolve_candidate(client, uid, chat, candidate, self.fallback)
			self.mention = self.explicit or mention


async def deliver_item(client, chat, uid, item, prefix, suffix, context):
	# البند 172: الانتظار المطلوب صامت ثم يُعاد العنصر نفسه. ما فوق الحد أو فقد الإذن يوقف بسبب.
	while True:
		await context.resolve(client, uid, chat)
		if context.fallback and asyncio.current_task().cancelling():
			return None
		try:
			return await try_item(client, chat, item, prefix, suffix, reply_to=context.reply,
				mention_id=context.mention, entities=context.entities)
		except limits.WAITS as exc:
			await limits.pause(exc)
		except limits.RIGHTS as exc:
			raise limits.Stopped('rights') from exc


def note_outcome(client, context, outcome):
	if outcome != UNKNOWN:
		context.timeouts = 0
		return
	if not limits.online(client):
		raise ConnectionError('Session disconnected')
	context.timeouts += 1
	if context.timeouts >= MAX_TIMEOUTS:
		raise limits.Stopped('timeout')


async def send_round(client, chat, uid, cycle, prefix, suffix, context, interval):
	accepted = []
	while cycle:
		item = cycle.popleft()
		if not available(item, client):
			continue
		outcome = await deliver_item(client, chat, uid, item, prefix, suffix, context)
		if outcome is None:
			return False
		note_outcome(client, context, outcome)
		if outcome:
			cycle.last = item
			accepted.append(item)
			await asyncio.sleep(interval)
	if len(accepted) != len(cycle.source):
		cycle.source = tuple(accepted)
	return bool(accepted)


async def task_loop(client, chat_id, user_id, items, prefix, suffix, loop_forever, reply_to, mention_id, fallback_mention_id, is_random, interval, list_id=None):
	context = ReplyContext(reply_to, mention_id, fallback_mention_id)
	try:
		cycle = ListCycle(items, list_id=list_id, shuffle=is_random)
		while await send_round(client, chat_id, user_id, cycle, prefix, suffix, context, interval):
			if list_id:
				if not await cycle.advance(user_id, client):
					break
			elif loop_forever:
				cycle.begin(is_random)
			else:
				break
	except limits.Stopped as exc:
		chat = await limits.chat_title(client, chat_id)
		await send_notification(user_id, i18n.text(user_id, 'tasks.send_stopped', chat=chat, reason=exc.text(user_id)), group='work')
	except MentionUnavailable:
		await send_notification(user_id, i18n.text(user_id, 'mention.private'), topic='mention.private', contact=True, group='work')
	except Exception as e:
		logging.error("Send failed: %s", type(e).__name__)


async def start_sending_task(event, reply_to, user_id, settings, items, prefix="", suffix="", loop_forever=False, mention_id=None, fallback_mention_id=None, use_list=True):
	if not items:
		return
	interval = min(MAX_INTERVAL, max(MIN_INTERVAL, settings['interval_ms'])) / 1000.0
	chat_id = event.chat_id
	work = task_loop(event.client, chat_id, user_id, items, prefix, suffix, loop_forever, reply_to, mention_id, fallback_mention_id, settings['random_send'], interval, settings['active_list_id'] if use_list else None)
	if await process_manager.start(user_id, chat_id, 'send', work):
		task = process_manager.process_for(user_id, chat_id)
		task.list_id = settings['active_list_id'] if use_list else None
