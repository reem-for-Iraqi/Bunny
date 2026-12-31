from database import models
from handlers.user.mute_incoming import ask_group, mark_muted, unmuted
from managers import client_events

async def process_mute_command(event, db_user_id, clean_text, mute_kw, unmute_kw):
	if event.message.reply_to_msg_id:
		if clean_text == mute_kw or clean_text == unmute_kw:
			try:
				await event.delete()
			except Exception: pass
			replied_msg = await event.get_reply_message()
			target_id = client_events.identity(replied_msg) if replied_msg else None
			if target_id:
				target_name = ""
				if replied_msg.sender:
					target_name = getattr(replied_msg.sender, 'first_name', '') or getattr(replied_msg.sender, 'title', str(target_id))
				chat_name = ""
				if event.chat:
					chat_name = getattr(event.chat, 'title', 'Private')
				
				if clean_text == mute_kw:
					if target_id == event.chat_id and getattr(event, 'is_group', False):
						return await ask_group(db_user_id, event, target_id, (chat_name, target_name))
					await models.add_muted_user(db_user_id, event.chat_id, chat_name, target_id, target_name)
					mark_muted(db_user_id, event.chat_id, target_id, getattr(getattr(event, 'message', None), 'date', None),
						getattr(getattr(event, 'message', None), 'id', None))
				else:
					await models.remove_muted_user_by_target(db_user_id, event.chat_id, target_id)
					await unmuted(db_user_id, event.chat_id, target_id)
			return True
	return False
