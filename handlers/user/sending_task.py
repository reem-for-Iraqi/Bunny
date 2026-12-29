import asyncio
from database import media
import random
import logging
from telethon.tl.types import DocumentAttributeSticker, InputStickerSetEmpty, MessageEntityMentionName
from managers import process_manager
from handlers.user import reply_target

def parse_item(item):
	if isinstance(item, dict):
		return item
	return {"type": "text", "content": str(item)}

def available(item):
	if not isinstance(item, dict) or item.get('type') not in ('voice', 'media', 'sticker'):
		return True
	try:
		path = media.resolve(item.get('file_path', ''))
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

	if parsed["type"] == "voice":
		caption_text = parsed.get("caption", "")
		final_caption = f"{mention_text}{prefix}{caption_text}{suffix}".strip()
		await client.send_file(
			chat_id,
			str(media.resolve(parsed["file_path"])),
			reply_to=reply_to,
			voice_note=True,
			parse_mode=parse_mode,
			caption=final_caption if final_caption else None
		)
	elif parsed["type"] == "sticker":
		alt = parsed.get("alt", "")
		await client.send_file(
			chat_id,
			str(media.resolve(parsed["file_path"])),
			reply_to=reply_to,
			attributes=[DocumentAttributeSticker(alt=alt, stickerset=InputStickerSetEmpty())]
		)
	elif parsed["type"] == "media":
		caption_text = parsed.get("caption", "")
		final_caption = f"{mention_text}{prefix}{caption_text}{suffix}".strip()
		await client.send_file(
			chat_id,
			str(media.resolve(parsed["file_path"])),
			reply_to=reply_to,
			parse_mode=parse_mode,
			caption=final_caption if final_caption else None
		)
	else:
		await client.send_message(chat_id, final_msg, reply_to=reply_to, parse_mode=parse_mode)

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
				
			while True:
				sent = False
				for item in send_list:
					if not available(item):
						continue
					if reply_to and fallback_mention_id:
						reply_to, mention_id = await reply_target.resolve(client, chat_id, reply_to, fallback_mention_id)
						if asyncio.current_task().cancelling():
							return
					try:
						await send_item(client, chat_id, item, prefix, suffix, reply_to=reply_to, mention_id=mention_id)
					except (OSError, ValueError):
						if not available(item):
							continue
						raise
					sent = True
					
					await asyncio.sleep(interval)
				if not sent or not loop_forever:
					break
			
		except Exception as e:
			logging.error("Send failed: %s", type(e).__name__)

	if await process_manager.start(user_id, chat_id, 'send', task_loop()):
		task = process_manager.active_processes[user_id][chat_id]
		task.list_id = settings['active_list_id'] if use_list else None
