import logging
from telethon import errors
from database import models
from handlers.user.delete.commands import reply_target
from handlers.user.mute_incoming import ask_group, mark_muted, unmuted
from managers import client_events
from utils import localization as i18n
from utils.ui import send_notification


async def discard_command(event):
	try:
		await event.delete()
	except Exception as exc:
		logging.warning('Mute command cleanup failed: %s', type(exc).__name__)


async def missing_right(event):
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


def display(entity, default):
	return getattr(entity, 'first_name', '') or getattr(entity, 'title', default)


async def find_target(event, muting):
	"""يعيد رسالة الهدف ومعرّفه، أو مفتاح سبب الفشل."""
	if not reply_target(event):
		return None, None, 'no_reply'
	try:
		message = await event.get_reply_message()
	except Exception as exc:
		logging.warning('Mute target lookup failed: %s', type(exc).__name__)
		message = None
	target = client_events.identity(message) if message else None
	if not target:
		return None, None, 'unknown'
	if muting and await missing_right(event):
		return None, None, 'no_rights'
	return message, target, None


async def process_mute_command(event, db_user_id, clean_text, mute_kw, unmute_kw):
	if clean_text not in (mute_kw, unmute_kw):
		return False
	muting = clean_text == mute_kw
	await discard_command(event)
	message, target, problem = await find_target(event, muting)
	chat_name = getattr(event.chat, 'title', 'Private') if event.chat else ''
	if problem:
		# البند 185: النجاح صامت، والفشل إشعار واحد بسببه.
		shown = chat_name if chat_name not in ('Private', '') else i18n.text(db_user_id, 'mute.private')
		key = 'mute.failed' if muting else 'mute.unmute_failed'
		await send_notification(db_user_id, i18n.text(db_user_id, key, chat=shown, reason=i18n.text(db_user_id, 'mute.' + problem)), group='mute')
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
