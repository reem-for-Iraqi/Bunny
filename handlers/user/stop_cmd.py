from utils import localization as i18n
from managers import process_manager
from utils.ui import send_notification

async def process_stop_command(event, db_user_id, clean_text, stop_kw, kind=None):
	if clean_text != stop_kw:
		return False
	count = await process_manager.stop(db_user_id, event.chat_id, kind)
	if count:
		try:
			await event.delete()
		except Exception:
			pass
	else:
		await send_notification(db_user_id, i18n.text(db_user_id, 'tasks.none'), topic='tasks.none', group='work')
	return True
