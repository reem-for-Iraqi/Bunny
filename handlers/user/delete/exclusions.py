from typing import Any

from database import models
from utils import links
from utils import localization as i18n
from utils.kinds import Event
from utils.ui import send_notification

from .checks import resolve_message_group


async def handle_toggle_exclude(event: Event, db_user_id: int, reply_id: int | None) -> Any:
	try:
		msg_ids, group_id = await resolve_message_group(event.client, event.chat_id, reply_id)
	except Exception:
		return await send_notification(db_user_id, i18n.text(db_user_id, 'delete.album'), group='exclude')
	try:
		is_excluded, count = await models.toggle_excluded_messages(event.chat_id, msg_ids, group_id)
	except Exception:
		return await send_notification(db_user_id, i18n.text(db_user_id, 'delete.save'), group='exclude')
	chat = getattr(event, 'chat', None)
	name = links.named(chat, getattr(chat, 'title', None) or getattr(chat, 'first_name', None) or str(event.chat_id))
	key = 'delete.exclude_added' if is_excluded else 'delete.exclude_removed'
	await send_notification(db_user_id, i18n.text(db_user_id, key, chat=name, count=count), group='exclude')
	return None
