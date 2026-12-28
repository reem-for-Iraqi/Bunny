import json
from database import models
from managers import permissions
from managers import process_manager
from handlers.user.sending_task import start_sending_task

async def process_start_command(event, db_user_id, clean_text, text, start_kw, prefix_sym, suffix_sym, settings):
	if clean_text == start_kw or clean_text.startswith(f"{start_kw}{prefix_sym}") or clean_text.startswith(f"{start_kw}{suffix_sym}"):
		reply_to = event.message.reply_to_msg_id
		target_user_id = None
		if reply_to:
			try:
				replied_msg = await event.get_reply_message()
				if replied_msg:
					target_user_id = replied_msg.sender_id
			except Exception:
				pass
				
		try:
			await event.delete()
		except Exception: pass

		if not settings['active_list_id']: return True
			
		list_data = await models.get_list(settings['active_list_id'], db_user_id)
		if not await permissions.list_allowed(db_user_id, list_data):
			return True
			
		items = json.loads(list_data['content'])
		if not items: return True

		idx = text.lower().find(start_kw)
		remainder = text[idx + len(start_kw):] if idx != -1 else ""
		prefix = ""
		suffix = ""
		
		if prefix_sym and remainder.startswith(prefix_sym):
			slash_idx = remainder.find(suffix_sym)
			if slash_idx != -1:
				prefix = remainder[len(prefix_sym):slash_idx]
				suffix = remainder[slash_idx+len(suffix_sym):]
			else:
				prefix = remainder[len(prefix_sym):]
		elif suffix_sym and remainder.startswith(suffix_sym):
			suffix = remainder[len(suffix_sym):]
			
		if prefix.startswith(' '):
			prefix = prefix[1:] + ' '
			
		if suffix.endswith(' '):
			suffix = ' ' + suffix[:-1]
			
		reply_status = settings['reply_status']
		if reply_status == 'continuous':
			await start_sending_task(event, reply_to, db_user_id, settings, items, prefix, suffix, loop_forever=True, fallback_mention_id=target_user_id)
		else:
			from handlers.user.interaction_reply import InteractionState
			if settings['random_send']:
				import random
				random.shuffle(items)
			state = InteractionState(items, prefix, suffix, target_user_id, settings['active_list_id'])
			await process_manager.start(db_user_id, event.chat_id, 'interaction', state)
		return True
	return False
