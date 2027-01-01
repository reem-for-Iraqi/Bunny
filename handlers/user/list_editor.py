from pathlib import Path
from types import SimpleNamespace
from telethon import Button, types
from utils import localization as i18n
from utils.ui import send_or_edit, set_state, get_state, get_data, get_back_button
from database import db, models
import asyncio
import unicodedata
import config
from handlers.user.sending_task import MAX_ITEM_CHARS, ENTITY_TYPES, count_chars, regroup, utf16_len
import uuid
import re
from handlers.user import draft_downloads, upload_limits
from handlers.user.media_attributes import describe
from functools import wraps

editing = set()
TEXT_WAIT = 15

def protect(func):
	@wraps(func)
	async def run(event, client):
		editing.add(event.sender_id)
		try:
			return await func(event,client)
		finally:
			editing.discard(event.sender_id)
	return run

async def create_list_start(event, client):
	user_id = event.sender_id
	is_ready = event.data == b'lists_create_ready'
	if is_ready and user_id != config.OWNER_ID: return
	
	set_state(user_id, 'list_ask_name', {'is_ready': is_ready})
	
	back_action = b'lists_ready' if is_ready else b'lists_custom'
	await send_or_edit(
		event, client,
		i18n.text(user_id, 'lists.ask_name'),
		buttons=[get_back_button(i18n.text(user_id, 'lists.cancel'), back_action)]
	)

def list_name(text):
	name = text.strip()
	if 1 <= len(name) <= 50 and any(unicodedata.category(c)[0] in 'LNPS' for c in name):
		return name
	return None

def entity_dict(entity, offset, length):
	# البند 164: نحفظ نوع الكيان وإزاحته داخل نص العنصر بوحدات UTF-16، كما يفهمها تيليجرام.
	name = type(entity).__name__.removeprefix('MessageEntity').lower()
	if name not in ENTITY_TYPES or offset < 0 or length <= 0:
		return None
	entry = dict(type=name, offset=offset, length=length)
	if name == 'pre':
		entry['language'] = getattr(entity, 'language', '') or ''
	url = getattr(entity, 'url', None)
	if url:
		entry['url'] = url
	return entry


def lines_with_entities(message):
	text = getattr(message, 'message', None)
	if text is None:
		return None
	entities = list(getattr(message, 'entities', None) or [])
	result, offset = [], 0
	for raw_line in text.split(chr(10)):
		line = raw_line.rstrip(chr(13))
		width = utf16_len(line)
		content = line.strip()
		if content:
			lead = utf16_len(line[:len(line) - len(line.lstrip())])
			kept = []
			for entity in entities:
				if entity.offset < offset or entity.offset + entity.length > offset + width:
					continue
				entry = entity_dict(entity, entity.offset - offset - lead, entity.length)
				if entry:
					kept.append(entry)
			item = dict(type='text', content=content)
			if kept:
				item['entities'] = kept
			result.append(item)
		# البند 169: ما حُذف من نهاية السطر محسوب في مواضع تيليجرام.
		offset += utf16_len(raw_line) + 1
	return result


def lines(text):
	return [{"type": "text", "content": line.strip()} for line in text.splitlines() if line.strip()]

def expected_size(message):
	document = message.document
	if isinstance(document, types.Document):
		return document.size
	photo = getattr(message, 'photo', None)
	if isinstance(photo, types.Photo) and not photo.video_sizes:
		# Only use a trustworthy byte count for the actual Telegram rendition.
		sizes = [size.size for size in photo.sizes if isinstance(size, types.PhotoSize)]
		if sizes and all(isinstance(size, (types.PhotoSize, types.PhotoSizeEmpty)) for size in photo.sizes):
			return max(sizes)


def check_size(actual, message):
	expected = expected_size(message)
	if not actual or (expected and expected > 0 and expected != actual):
		raise ValueError('Incomplete media download')


async def download(event, data):
	message = event.message
	ext = getattr(message.file, 'ext', '') or ''
	if upload_limits.is_text(message):
		content = await event.client.download_media(message, file=bytes)
		check_size(len(content or b''), message)
		# البند 193: السطر الأطول من الحد لا يُحفظ، والشاشة تعرض العدد المحفوظ وحده.
		return [item for item in lines(content.decode('utf-8', errors='ignore')) if count_chars(item['content']) <= MAX_ITEM_CHARS]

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

async def download_album(event, data: dict) -> list:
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


def list_back(data):
	if data.get('is_append'):
		return f"list_manage_{data['list_id']}".encode()
	return b'lists_ready' if data.get('is_ready') else b'lists_custom'

@protect
async def create_list_process(event, client):
	user_id = event.sender_id
	state = get_state(user_id)
	
	if not state or not state.startswith('list_ask_'):
		return
		
	text = event.message.text or getattr(event.message, "message", "") or ""
	data = get_data(user_id)
	back_action = list_back(data)
	if state == 'list_ask_name':
		await event.delete()
		name = list_name(text)
		if not name:
			buttons = [get_back_button(i18n.text(user_id, 'lists.cancel'), back_action)]
			return await send_or_edit(event, client, i18n.text(user_id, 'lists.invalid_name'), buttons)
		data['name'] = name
		data['items'] = []
		set_state(user_id, 'list_ask_content', data)
		buttons = [
			get_back_button(i18n.text(user_id, 'lists.cancel'), back_action)
		]
		await send_or_edit(event, client, i18n.text(user_id, 'lists.ask_content'), buttons)
		
	else:
		await add_content(event, client, data, text)


# R11: مدخل البوت يستقبل NewMessage لا AlbumEvent، فتُجمَّع أجزاء الألبوم هنا بمعرّف المجموعة.
BOT_ALBUM_DELAY = 0.4
MAX_ALBUM_PARTS = 10
bot_albums = {}


def album_key(event, grouped):
	return event.sender_id, getattr(event, 'chat_id', None), grouped


async def buffer_album_part(event, client, data, grouped):
	key = album_key(event, grouped)
	entry = bot_albums.get(key)
	if entry and entry['data'] is not data:
		drop_album(key)
		entry = None
	first = entry is None
	if first:
		set_state(event.sender_id, 'list_ask_content', data)
		task = draft_downloads.enqueue(event, data, download_album, lambda: flush_album(key))
		if not task:
			return await show_count(event, client, data, 'failed', draft_downloads.count(data, 0))
		entry = dict(parts=[], ids=set(), data=data, client=client, task=task)
		bot_albums[key] = entry
		task.add_done_callback(lambda done: release_album(key, done))
	mid = getattr(event.message, 'id', None)
	if mid in entry['ids'] or len(entry['parts']) >= MAX_ALBUM_PARTS:
		return
	upload_limits.reserve(event.sender_id, event.message, entry['task'])
	if mid is not None:
		entry['ids'].add(mid)
	entry['parts'].append(event)
	await event.delete()
	if first and get_data(event.sender_id) is data:
		await show_count(event, client, data, 'media_added', draft_downloads.count(data, 1))


def release_album(key, task):
	if bot_albums.get(key, {}).get('task') is task:
		bot_albums.pop(key, None)


def drop_album(key):
	entry = bot_albums.pop(key, None)
	if entry and entry.get('task') and not entry['task'].done():
		entry['task'].cancel()
	return entry


async def flush_album(key):
	await asyncio.sleep(BOT_ALBUM_DELAY)
	entry = bot_albums.pop(key, None)
	if not entry:
		return
	parts = sorted(entry['parts'], key=lambda part: getattr(part.message, 'id', 0) or 0)
	group = SimpleNamespace(client=entry['client'], sender_id=parts[0].sender_id,
		chat_id=getattr(parts[0], 'chat_id', None), parts=parts, message=parts[0].message)
	return group


def drop_account(user_id):
	# R11: لا يبقى جزء مجمّع ولا مهمة تفريغ بعد خروج الحساب أو إزالته.
	for key in [key for key in bot_albums if key[0] == user_id]:
		drop_album(key)


async def flush_pending(user_id):
	# R11: لا يُحفظ شيء قبل تفريغ المجموعات المعلّقة، فلا يضيع جزء وصل قبل الحفظ بلحظة.
	tasks = [entry['task'] for key, entry in list(bot_albums.items())
		if key[0] == user_id and entry.get('task') is not None]
	for task in tasks:
		if not task.done():
			await asyncio.gather(task, return_exceptions=True)


async def refused(event, client, data, grouped):
	# البند 176: الرفض يظهر في شاشة الإضافة نفسها، ويبقى ظاهرًا لبقية أجزاء الألبوم نفسه.
	if data.get('refused_group') != grouped or grouped is None:
		data.pop('refusal', None)
	reason = await upload_limits.refusal(event.sender_id, event.message)
	if not reason:
		return False
	data.update(refusal=reason, refused_group=grouped)
	await event.delete()
	if get_data(event.sender_id) is data:
		await show_count(event, client, data, 'kept', draft_downloads.count(data, 0))
	return True


async def settled_empty(task, data, text):
	"""صحيح إذا انتهى التنزيل دون إضافة شيء."""
	await asyncio.sleep(0)
	if text:
		# البند 193: الملف النصي صغير، فيُنتظر ليظهر العدد المحفوظ فعلًا.
		await asyncio.wait({task}, timeout=TEXT_WAIT)
		if task.done():
			data['correction'] = data.get('adjustment', 0)
	return task.done() and not task.cancelled() and not task.result()


async def add_media(event, client, data, album):
	task = draft_downloads.enqueue(event, data, download_album if album else download)
	if task is None:
		await show_count(event, client, data, 'failed', draft_downloads.count(data, 0))
		return None
	if not album:
		upload_limits.reserve(event.sender_id, event.message, task)
	return task


async def add_content(event, client, data, text):
	uid = event.sender_id
	media = event.message.media
	grouped = getattr(event.message, 'grouped_id', None)
	album = bool(getattr(event, 'parts', None))
	attached = bool(media) and not isinstance(media, types.MessageMediaWebPage)
	if attached and not album and await refused(event, client, data, grouped):
		return
	if grouped is not None and not album:
		return await buffer_album_part(event, client, data, grouped)
	if album or attached:
		task = await add_media(event, client, data, album)
		if task is None:
			return
		added, key = 1, 'media_added'
	else:
		task = None
		candidates = lines_with_entities(event.message)
		if candidates is None:
			candidates = lines(text)
		# البند 105: لا يُقبل عنصر أطول من 2500 حرف عند الإنشاء، ويُخبر المالك بالعدد المتجاهَل.
		items = [item for item in candidates if count_chars(item['content']) <= MAX_ITEM_CHARS]
		dropped = len(candidates) - len(items)
		data['items'].extend(items)
		added, key = len(items), 'added_success' if items else 'failed'
		if dropped and items:
			key = 'too_long'
	set_state(uid, 'list_ask_content', data)
	await event.delete()
	# Yield to ready downloads without waiting on network I/O.
	if task and await settled_empty(task, data, not album and upload_limits.is_text(event.message)):
		key = 'failed'
	if get_data(uid) is data:
		await show_count(event, client, data, key, draft_downloads.count(data, added))


async def show_count(event, client, data, key, count):
	uid = event.sender_id
	msg = i18n.text(uid, 'lists.' + key).replace('{count}', str(count))
	if data.get('refusal'):
		msg = i18n.text(uid, 'lists.' + data['refusal']) + '\n' + msg
	buttons = []
	if count > 0:
		data['save_button'] = b'list_save_' + uuid.uuid4().hex.encode()
		buttons.append([Button.inline(i18n.text(uid, 'lists.save'), data['save_button'])])
	else:
		data.pop('save_button', None)
	buttons.append(get_back_button(i18n.text(uid, 'lists.cancel'), list_back(data)))
	await send_or_edit(event, client, msg, buttons)


async def commit_list(write, data):
	await write
	data.pop('drafts', None)

@protect
async def save_list(event, client):
	user_id = event.sender_id
	data = get_data(user_id)
	
	from handlers.user.lists import view_ready_lists, view_custom_lists
	if get_state(user_id) != 'list_ask_content' or event.data != data.get('save_button'):
		await event.answer(i18n.text(user_id, 'lists.expired'))
		return
	if data.get('is_ready') and user_id != config.OWNER_ID: return
	await flush_pending(user_id)
	await draft_downloads.finish(data)
	if get_data(user_id) is not data:
		return
	if data.pop('failed', False):
		return await show_count(event, client, data, 'incomplete', len(data['items']))
	is_ready = False
	if data and 'name' in data and data['items']:
		is_ready = data.get('is_ready', False)
		
		if data.get('is_append') and 'list_id' in data:
			from handlers.user.lists import can_edit
			if not can_edit(await models.get_list(data['list_id'], user_id), user_id): return
			write = models.update_list(data['list_id'], user_id, data['name'], data['items'])
		else:
			write = models.add_list(user_id, data['name'], data['items'], is_ready=is_ready)
		
		await db.finish(asyncio.create_task(commit_list(write, data)))
	set_state(user_id, None)
	
	if is_ready:
		await view_ready_lists(event, client)
	else:
		await view_custom_lists(event, client)

