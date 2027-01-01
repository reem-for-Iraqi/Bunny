from handlers.user import active_list
from handlers.user.sending_task import start_sending_task
from utils.kinds import Event, Settings
from utils.setup_env import numeric_id
from utils.ui import discard


async def process_mention_command(event: Event, db_user_id: int, clean_text: str, text: str, mention_kw: str, settings: Settings) -> bool:
	if clean_text == mention_kw or clean_text.startswith(f"{mention_kw} "):
		await discard(event, 'Mention command')
		active = await active_list.sendable(db_user_id, settings)
		if not active:
			return True
		_, items = active

		parts = text.lstrip()[len(mention_kw):].split()
		if not parts:
			return True
		try:
			target_mention_id = numeric_id(parts[0])
		except ValueError:
			return True

		reply_to = event.message.reply_to_msg_id
		await start_sending_task(event, reply_to, db_user_id, settings, items, mention_id=target_mention_id, fallback_mention_id=target_mention_id)
		return True
	return False
