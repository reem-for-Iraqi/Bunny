from database import models
from handlers.user.mute_incoming import unmuted

async def process_mute_command(event, db_user_id, clean_text, mute_kw, unmute_kw):
	if event.message.reply_to_msg_id:
		if clean_text == mute_kw or clean_text == unmute_kw:
			try:
				await event.delete()
			except Exception: pass
			replied_msg = await event.get_reply_message()
			if replied_msg and replied_msg.sender_id:
				target_id = replied_msg.sender_id
				target_name = ""
				if replied_msg.sender:
					target_name = getattr(replied_msg.sender, 'first_name', '') or getattr(replied_msg.sender, 'title', str(target_id))
				chat_name = ""
				if event.chat:
					chat_name = getattr(event.chat, 'title', 'Private')
				
				if clean_text == mute_kw:
					await models.add_muted_user(db_user_id, event.chat_id, chat_name, target_id, target_name)
				else:
					await models.remove_muted_user_by_target(db_user_id, event.chat_id, target_id)
					await unmuted(db_user_id, event.chat_id, target_id)
			return True
	return False
