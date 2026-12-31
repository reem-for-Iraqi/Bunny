from utils.setup_env import numeric_id
from database import models
from managers import permissions
from handlers.user.sending_task import start_sending_task, stored_items

async def process_mention_command(event, db_user_id, clean_text, text, mention_kw, settings):
	if clean_text == mention_kw or clean_text.startswith(f"{mention_kw} "):
		try:
			await event.delete()
		except Exception: pass

		if not settings['active_list_id']: return True
			
		list_data = await models.get_list(settings['active_list_id'], db_user_id)
		if not await permissions.list_allowed(db_user_id, list_data):
			return True
			
		items = stored_items(list_data['content'])
		if not items: return True

		parts = text.lstrip()[len(mention_kw):].split()
		if not parts: return True
		try:
			target_mention_id = numeric_id(parts[0])
		except ValueError:
			return True

		reply_to = event.message.reply_to_msg_id
		await start_sending_task(event, reply_to, db_user_id, settings, items, mention_id=target_mention_id, fallback_mention_id=target_mention_id)
		return True
	return False
