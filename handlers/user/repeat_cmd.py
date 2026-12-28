from handlers.user import reply_target
from handlers.user.sending_task import start_sending_task

async def process_repeat_command(event, db_user_id, clean_text, text, repeat_kw, settings):
	if clean_text == repeat_kw or clean_text.startswith(f"{repeat_kw} "):
		reply_to = event.message.reply_to_msg_id
		target_user_id = await reply_target.sender(event) if reply_to else None
		if reply_to and not target_user_id:
			return True
		try:
			await event.delete()
		except Exception: pass

		msg_to_repeat = text.lstrip()[len(repeat_kw):]
		if msg_to_repeat.startswith(' '):
			msg_to_repeat = msg_to_repeat[1:]
		if not msg_to_repeat.strip(): return True
		
		await start_sending_task(event, reply_to, db_user_id, settings, [msg_to_repeat], loop_forever=True, fallback_mention_id=target_user_id, use_list=False)
		return True
	return False
