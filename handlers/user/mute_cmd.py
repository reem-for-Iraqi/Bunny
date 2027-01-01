import logging
from typing import Any

from telethon import errors

from database import models
from handlers.user.delete.replies import reply_target
from handlers.user.mute_confirm import ask_group
from handlers.user.mute_incoming import unmuted
from handlers.user.mute_order import mark_muted
from managers import event_info
from utils import links
from utils import localization as i18n
from utils.kinds import Event
from utils.ui import discard, send_notification


async def missing_right(event: Event) -> bool:
	"""صحيح فقط عند ثبوت غياب صلاحية الحذف. تعذّر القراءة لا يُعرض كغياب صلاحية."""
	if getattr(event, 'is_private', False) is True:
		return False
	try:
		rights = await event.client.get_permissions(event.chat_id, 'me')
		return not (rights.is_creator or rights.delete_messages)
	except (errors.ChatAdminRequiredError, errors.UserNotParticipantError):
		return True
	except Exception as exc:
		logging.warning('Mute permission unknown: %s', type(exc).__name__)
		return False


def display(entity: Any, default: str) -> str:
	return getattr(entity, 'first_name', '') or getattr(entity, 'title', default)


async def find_target(event: Event, muting: bool) -> tuple[Any, int | None, str | None]:
	"""يعيد رسالة الهدف ومعرّفه، أو مفتاح سبب الفشل."""
	if not reply_target(event):
		return None, None, 'no_reply'
	try:
		message = await event.get_reply_message()
	except Exception as exc:
		logging.warning('Mute target lookup failed: %s', type(exc).__name__)
		message = None
	target = event_info.identity(message) if message else None
	if not target:
		return None, None, 'unknown'
	if muting and await missing_right(event):
		return message, None, 'no_rights'
	return message, target, None


async def report_failure(event: Event, uid: int, chat_name: str, message: Any, key: str, problem: str) -> None:
	shown = chat_name if chat_name not in ('Private', '') else i18n.text(uid, 'mute.private')
	values = dict(chat=links.named(event.chat, shown), reason=i18n.text(uid, 'mute.' + problem))
	sender = getattr(message, 'sender', None)
	who = display(sender, '') if sender else ''
	if who:
		key, values['person'] = 'mute.failed_person', links.named(sender, who)
	await send_notification(uid, i18n.text(uid, key, **values), group='mute')


async def process_mute_command(event: Event, db_user_id: int, clean_text: str, mute_kw: str, unmute_kw: str) -> bool:
	if clean_text not in (mute_kw, unmute_kw):
		return False
	muting = clean_text == mute_kw
	await discard(event, 'Mute command')
	message, target, problem = await find_target(event, muting)
	chat_name = getattr(event.chat, 'title', 'Private') if event.chat else ''
	if problem:
		# البند 185: النجاح صامت، والفشل إشعار واحد بسببه.
		await report_failure(event, db_user_id, chat_name, message, 'mute.failed' if muting else 'mute.unmute_failed', problem)
		return True
	if not muting:
		await models.remove_muted_user_by_target(db_user_id, event.chat_id, target)
		await unmuted(db_user_id, event.chat_id, target)
		return True
	name = display(message.sender, str(target)) if message.sender else ''
	if target == event.chat_id and getattr(event, 'is_group', False):
		return await ask_group(db_user_id, event, target, (chat_name, name))
	await models.add_muted_user(db_user_id, event.chat_id, chat_name, target, name)
	mark_muted(db_user_id, event.chat_id, target, getattr(getattr(event, 'message', None), 'date', None),
		getattr(getattr(event, 'message', None), 'id', None))
	return True
