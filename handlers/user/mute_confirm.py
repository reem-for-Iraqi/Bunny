"""تأكيد كتم من يكتب باسم المجموعة."""
import asyncio
import logging
import secrets
import time
from datetime import UTC
from typing import Any

from database import models
from handlers.user import mute_order
from managers import permissions, process_manager
from utils.kinds import Event

confirm: dict[Any, Any] = {}
# R06: تأكيد المجهولة مؤقّت ومحدود، وكل تأكيد مربوط برمز فريد لحالته.
CONFIRM_TTL = 600


def take_confirm(token: str) -> dict[str, Any] | None:
	# R06: الاستهلاك ذرّي بالرمز نفسه؛ الرمز القديم أو المنتهي لا يُرجع شيئاً.
	record = confirm.pop(token, None)
	if not record or record['expires'] < time.monotonic():
		return None
	return record


def clear_confirms(user_id: int, chat_id: int | None = None, target_id: int | None = None) -> None:
	# R06: التنظيف يخص الحساب (أو حالته بعينها) ولا يمسّ تأكيدات غيره.
	for token in [key for key, record in confirm.items()
			if record['user_id'] == user_id and (chat_id is None or (record['chat_id'], record['target_id']) == (chat_id, target_id))]:
		confirm.pop(token, None)


def pending_question(uid: int, chat: Any, target: int | None, command: tuple[str, str] | None) -> bool:
	now = time.monotonic()
	for token, record in list(confirm.items()):
		if record['expires'] < now:
			confirm.pop(token, None)
		elif (record['user_id'], record['chat_id'], record['target_id']) == (uid, chat, target):
			if command:
				confirm.pop(token, None)
			else:
				return True
	return len(confirm) >= 512


async def ask_group(db_user_id: int, event: Event, target_id: int | None, command: tuple[str, str] | None = None) -> bool:
	# البند 86: هوية مجموعة قد تكون عدة مشرفين، فلا حذف قبل موافقة صريحة، وتنبيه واحد لكل حالة.
	# R06: تنبيه واحد لكل حالة، ولا يُعاد السؤال لكل رسالة بعد قبول الكتم.
	if pending_question(db_user_id, event.chat_id, target_id, command):
		return True
	from telethon import Button

	from managers import session_manager
	from utils import localization as i18n
	bot = session_manager.bot_client
	if not bot:
		return True
	token = secrets.token_hex(8)
	record = dict(user_id=db_user_id, client=event.client, chat_id=event.chat_id, target_id=target_id,
		message_id=getattr(getattr(event, 'message', None), 'id', None), command=command,
		settings=None if command else await models.get_settings(db_user_id),
		expires=time.monotonic() + CONFIRM_TTL)
	buttons = [[Button.inline(i18n.text(db_user_id, 'mute.confirm_yes'), f'mute_group_yes_{token}'.encode()),
		Button.inline(i18n.text(db_user_id, 'mute.confirm_no'), f'mute_group_no_{token}'.encode())]]
	confirm[token] = record
	asyncio.get_running_loop().call_later(CONFIRM_TTL, confirm.pop, token, None)
	try:
		await bot.send_message(db_user_id, i18n.text(db_user_id, 'mute.confirm_group'), buttons=buttons)
	except Exception as e:
		confirm.pop(token, None)
		logging.warning("Mute confirm failed: %s", type(e).__name__)
		return True
	return True


async def accept_mute(record: dict[str, Any]) -> None:
	from datetime import datetime

	from managers import access, session_manager
	uid, chat = record['user_id'], record['chat_id']
	user = await access.membership(uid)
	if not user or not user['is_approved'] or user['is_paused']:
		return
	if chat != record['target_id'] or session_manager.clients.get(uid) is not record['client']:
		return
	if uid in process_manager.blocked or not permissions.allowed(uid, 'mute') or time.monotonic() > record['expires']:
		return
	chat_name, target_name = record['command']
	await models.add_muted_user(uid, chat, chat_name, chat, target_name)
	mute_order.mark_muted(uid, chat, chat, datetime.now(UTC).replace(microsecond=0), record['message_id'])
