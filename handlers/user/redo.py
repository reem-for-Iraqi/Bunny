"""البندان 181 و182: زر «إعادة العملية» تحت إشعار التوقف. يعمل مرة واحدة ولصاحبه."""
import secrets
import time
from typing import Any

from telethon import Button, events

from managers import limits, notices, process_manager
from utils import localization as i18n
from utils.kinds import Client, Event
from utils.ui import discard

LIMIT = 512
records: dict[Any, Any] = {}


def buttons(uid: int, chat_id: int, run: Any, seconds: int = 0) -> list[list[Any]]:
	token = secrets.token_hex(12)
	records[token] = dict(uid=uid, chat_id=chat_id, run=run, ready=time.monotonic() + seconds)
	if len(records) > LIMIT:
		records.pop(next(iter(records)))
	return [[Button.inline(i18n.text(uid, 'tasks.redo'), f'redo_{token}'.encode())]]


async def blocker(uid: int, record: dict[str, Any]) -> tuple[str | None, str | None]:
	"""سبب عدم البدء الآن، والزر يبقى صالحًا بعده."""
	from managers import session_manager
	left = record['ready'] - time.monotonic()
	if left > 0:
		return None, i18n.text(uid, 'tasks.redo_wait', time=limits.duration(uid, left))
	client = await session_manager.get_client(uid)
	if not client:
		return None, i18n.text(uid, 'tasks.redo_offline')
	busy = process_manager.unavailable(uid, record['chat_id'])
	return client, i18n.text(uid, busy) if busy else None


async def press(event: Event) -> Any:
	uid = event.sender_id
	token = event.data.decode().split('_')[1]
	record = records.get(token)
	if not record or record['uid'] != uid:
		return await event.answer(i18n.text(uid, 'confirm.expired'), alert=True)
	client, problem = await blocker(uid, record)
	if problem:
		return await event.answer(problem, alert=True)
	# ضغطات الحساب الواحد متتابعة، فالحذف هنا يضمن تشغيلًا واحدًا.
	records.pop(token, None)
	await event.answer()
	notices.forget(uid, getattr(event, 'message_id', None))
	await discard(event, 'Redo notice')
	await record['run'](client)
	return None


def register(bot: Client) -> None:
	bot.add_event_handler(press, events.CallbackQuery(pattern=br'^redo_[0-9a-f]{24}$'))
