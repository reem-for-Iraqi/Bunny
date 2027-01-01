from handlers.user import reply_target
from handlers.user.sending_task import start_sending_task
from utils.ui import discard

async def process_repeat_command(event, db_user_id, clean_text, text, repeat_kw, settings):
	if clean_text == repeat_kw or clean_text.startswith(f"{repeat_kw} "):
		reply_to, target_user_id, known = await reply_target.command_target(event)
		if not known:
			return True
		await discard(event, 'Repeat command')

		msg_to_repeat = text.lstrip()[len(repeat_kw):]
		if msg_to_repeat.startswith(' '):
			msg_to_repeat = msg_to_repeat[1:]
		if not msg_to_repeat.strip():
			return True
		
		await start_sending_task(event, reply_to, db_user_id, settings, [msg_to_repeat], loop_forever=True, fallback_mention_id=target_user_id, use_list=False)
		return True
	return False
