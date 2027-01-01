from managers import process_manager
from utils import localization as i18n
from utils.kinds import Event
from utils.ui import discard, send_notification


async def process_stop_command(event: Event, db_user_id: int, clean_text: str, stop_kw: str, kind: str | None = None) -> bool:
	if clean_text != stop_kw:
		return False
	count = await process_manager.stop(db_user_id, event.chat_id, kind)
	if count:
		await discard(event, 'Stop command')
	else:
		await send_notification(db_user_id, i18n.text(db_user_id, 'tasks.none'), topic='tasks.none', group='work')
	return True
