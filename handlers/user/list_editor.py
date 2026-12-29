from pathlib import Path
from telethon import Button, types
from utils import localization as i18n
from utils.ui import send_or_edit, set_state, get_state, get_data, get_back_button
from database import db, models
import asyncio
import unicodedata
import config
import uuid
from functools import wraps

editing = set()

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

def lines(text):
	return [{"type": "text", "content": line.strip()} for line in text.splitlines() if line.strip()]

async def download(event, data):
	message = event.message
	ext = getattr(message.file, 'ext', '') or ''
	if message.document and (ext.lower() == '.txt' or getattr(message.file, 'mime_type', '') == 'text/plain'):
		content = await event.client.download_media(message, file=bytes)
		return lines(content.decode('utf-8', errors='ignore')) if content else []

	folder = Path('data', 'media', str(event.sender_id))
	folder.mkdir(parents=True, exist_ok=True)
	path = folder / (uuid.uuid4().hex + ext)
	try:
		saved = await event.client.download_media(message, file=str(path))
		if not saved or not path.is_file() or not path.stat().st_size:
			raise ValueError
		item = {"type": "media", "file_path": path.as_posix()}
		if message.sticker:
			item.update(type='sticker', alt=getattr(message.file, 'emoji', '') or '')
		else:
			item.update(type='voice' if message.voice else 'media', caption=message.message or '')
		data.setdefault('drafts', set()).add(str(path))
		return [item]
	except BaseException:
		path.unlink(missing_ok=True)
		raise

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
	await event.delete()
	
	data = get_data(user_id)
	back_action = list_back(data)
	if state == 'list_ask_name':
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
		
	elif state == 'list_ask_content':
		if event.message.media and not isinstance(event.message.media, types.MessageMediaWebPage):
			try:
				new_items = await download(event, data)
			except Exception:
				new_items = []
		else:
			new_items = lines(text)
		if new_items:
			data['items'].extend(new_items)
			set_state(user_id, 'list_ask_content', data)
			if new_items[0]['type'] != 'text':
				msg = i18n.text(user_id, 'lists.media_added')
			else:
				msg = i18n.text(user_id, 'lists.added_success')
			msg = msg.replace('{count}', str(len(data['items'])))
		else:
			msg = i18n.text(user_id, 'lists.failed')
		buttons = []
		if len(data['items']) > 0:
			data['save_button'] = b'list_save_' + uuid.uuid4().hex.encode()
			buttons.append([Button.inline(i18n.text(user_id, 'lists.save'), data['save_button'])])
		buttons.append(get_back_button(i18n.text(user_id, 'lists.cancel'), back_action))
		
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

