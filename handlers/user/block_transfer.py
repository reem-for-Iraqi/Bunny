import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from typing import Any

from telethon import events, functions, utils

from database import db, models
from handlers.user import previous_owner
from handlers.user.transfer_checks import SERVICE, Foreign, classify, foreign_button, reading, warn
from handlers.user.transfer_delete import DELETED, REJECTED, discover, recent, rejected, resolve_transfer
from managers.alerts import critical
from utils import localization as i18n
from utils.kinds import Client, Event, Settings
from utils.ui import send_notification


def get_block_transfer_status(settings: Settings, user_id: int | None = None) -> str:
	return i18n.text(user_id, 'settings.enabled') if settings.get('block_transfer') else i18n.text(user_id, 'settings.disabled')

async def toggle_block_transfer(event: Event, client: Client) -> None:
	from handlers.user.settings import settings_dashboard
	user_id = event.sender_id
	settings = await models.get_settings(user_id)
	await models.update_settings(user_id, block_transfer=int(not settings['block_transfer']))
	await settings_dashboard(event, client)

def original(msg: Any) -> bool:
	return (getattr(msg, 'chat_id', None) == SERVICE and msg.sender_id == SERVICE
		and not msg.out and not msg.fwd_from)

RESERVED = 'reserved'
RUNNING = 'running'
DONE = 'done'

# R07: الحجز الحيّ يمنع محاولة ثانية، والحجز المهجور قبل الإرسال يُستعاد بعد مهلة.
RESERVATION_TTL = 300
# إشعارات تُعالج الآن في هذه العملية.
live: set[tuple[int, int]] = set()


def load_states(raw: Any) -> dict[str, dict[str, Any]]:
	try:
		value = json.loads(raw)
	except (TypeError, ValueError):
		return {}
	if isinstance(value, list):
		return {str(mid): dict(state=DONE, at=None) for mid in value}
	if not isinstance(value, dict):
		return {}
	states: dict[str, dict[str, Any]] = {}
	for mid, entry in value.items():
		if isinstance(entry, str) and entry in (RESERVED, RUNNING, DONE):
			states[str(mid)] = dict(state=entry, at=None)
		elif isinstance(entry, dict) and entry.get('state') in (RESERVED, RUNNING, DONE):
			at = entry.get('at')
			states[str(mid)] = dict(state=entry['state'], at=at if isinstance(at, (int, float)) else None)
	return states


def take_reservation(states: dict[str, dict[str, Any]], mid: int, now: float) -> bool:
	# R07: RESERVED حيّ لا يُحجز مرتين؛ والمهجور (RESERVED بلا إرسال) يُستعاد بعد المهلة وحدها.
	current = states.get(str(mid))
	if current:
		if current['state'] in (RUNNING, DONE):
			return False
		if current['at'] is not None and now - current['at'] < RESERVATION_TTL:
			return False
	states[str(mid)] = dict(state=RESERVED, at=now)
	return True

def save_states(conn: sqlite3.Connection, user_id: int, states: dict[str, dict[str, Any]]) -> None:
	keep = sorted(states.items(), key=lambda item: int(item[0]) if str(item[0]).isdigit() else 0)[-128:]
	conn.execute("UPDATE settings SET recent_transfers = ? WHERE user_id = ?", (json.dumps(dict(keep)), user_id))

def stored_states(conn: sqlite3.Connection, user_id: int) -> dict[str, dict[str, Any]]:
	row = conn.execute("SELECT recent_transfers FROM settings WHERE user_id = ?", (user_id,)).fetchone()
	return load_states(row[0]) if row else {}

def reservation(user_id: int, mid: int) -> Callable[..., Any]:
	def reserve(conn: sqlite3.Connection) -> bool:
		row = conn.execute("SELECT recent_transfers FROM settings JOIN users USING(user_id) WHERE user_id = ? AND block_transfer = 1 AND is_active = 1 AND is_approved = 1 AND is_paused = 0", (user_id,)).fetchone()
		if not row:
			return False
		states = load_states(row[0])
		if not take_reservation(states, mid, time.time()):
			return False
		save_states(conn, user_id, states)
		return True
	return reserve

def marking(user_id: int, mid: int, state: str) -> Callable[..., Any]:
	def update(conn: sqlite3.Connection) -> bool:
		states = stored_states(conn, user_id)
		states[str(mid)] = dict(state=state, at=time.time())
		save_states(conn, user_id, states)
		return True
	return update

async def check_block_transfer(event: Event, db_user_id: int) -> bool:
	msg = event.message
	if not original(msg):
		return False
	match = classify(msg)
	data = None if match else foreign_button(msg)
	if not data and (not match or not match[2]):
		return True
	try:
		ready = await prepare(event, msg, db_user_id, match, data)
	except asyncio.CancelledError:
		# البند 208: لم يُرسل شيء بعد، فيُحرَّر الحجز ليُعالج الإشعار كالمعتاد بعد رجوع الاتصال.
		await db.run(releasing(db_user_id, msg.id))
		raise
	return await settle(event.client, ready[0], msg, db_user_id, *ready[1:]) if ready else True

async def prepare(event: Event, msg: Any, db_user_id: int, match: Any, data: bytes | None) -> tuple[Any, Any, Any] | None:
	"""الحجز وكل ما يسبق الضغط. None إذا انتهت المعالجة هنا."""
	if not await db.run(reservation(db_user_id, msg.id)):
		return None
	try:
		peer = await event.get_input_chat()
	except Exception:
		await unreachable(db_user_id, msg)
		return None
	if match:
		return peer, match, await previous_owner.lookup(event.client, msg, db_user_id, match)
	match, found = await translate(event.client, msg, db_user_id, data)
	if not match:
		await db.run(marking(db_user_id, msg.id, DONE))
		warn(msg)
		return None
	return peer, match, found

async def translate(client: Client, msg: Any, user_id: int, data: bytes | None) -> tuple[Any, tuple[Any, tuple[Any, ...]] | None]:
	"""البند 186: لا ضغط على زر بلغة غير محفوظة إلا بعد إثبات نقل محادثة واحدة بعينها."""
	try:
		found = await discover(client, msg, user_id) if recent(msg) else None
	except Exception as exc:
		logging.warning('Transfer language check failed: %s', type(exc).__name__)
		found = None
	if not found:
		return None, None
	chat = found[0]
	return Foreign(('channel' if chat.broadcast else 'group', chat.title, data)), found

async def settle(client: Client, peer: Any, msg: Any, db_user_id: int, match: Any, found: tuple[Any, str | tuple[int, Any]] | None) -> bool:
	from managers import session_manager
	bot = session_manager.bot_client
	live.add((db_user_id, msg.id))
	try:
		await db.run(marking(db_user_id, msg.id, RUNNING))
		settled = await reject(client, peer, msg, db_user_id, match, found)
		# نتيجة مجهولة نُبّه عنها صاحبها منتهية أيضًا، فلا تبقى RUNNING إلا لمعالجة انقطعت.
		await db.run(marking(db_user_id, msg.id, DONE))
	finally:
		live.discard((db_user_id, msg.id))
	# الاحتواء له تنبيهه المستقل، ولا يُعرض كنجاح للرفض.
	if settled in (REJECTED, DELETED) and bot:
		await previous_owner.notify(bot, client, db_user_id, match, found, settled == DELETED)
	return True

def releasing(user_id: int, mid: int) -> Callable[..., Any]:
	# R07: يُحرَّر ما لم يُرسل له شيء وحده، فيُعاد فورًا بلا انتظار مهلة.
	def release(conn: sqlite3.Connection) -> None:
		states = stored_states(conn, user_id)
		if states.get(str(mid), {}).get('state') == RESERVED:
			states.pop(str(mid), None)
			save_states(conn, user_id, states)
	return release

async def interrupted(user_id: int, mid: int) -> bool:
	"""البند 208: ضغطة أُرسلت وانقطع ما بعدها، فلم تصل نتيجتها ولا تنبيهها."""
	if (user_id, mid) in live:
		return False
	states = await db.run(lambda conn: stored_states(conn, user_id), False)
	return states.get(str(mid), {}).get('state') == RUNNING

async def unreachable(db_user_id: int, msg: Any) -> bool:
	await db.run(releasing(db_user_id, msg.id))
	await send_notification(db_user_id, i18n.text(db_user_id, 'block_transfer.inspect'), urgent=True)
	await critical('owner.transfer_fault', db_user_id)
	return True


async def reject(client: Client, peer: Any, msg: Any, db_user_id: int, match: Any, found: tuple[Any, ...] | None = None) -> str | None:
	_kind, _name, data = match
	try:
		await client(functions.messages.GetBotCallbackAnswerRequest(peer, msg.id, data=data))
	except Exception:
		pass
	settled = await verify(client, peer, msg, db_user_id, match, found)
	if not settled:
		await send_notification(db_user_id, i18n.text(db_user_id, 'block_transfer.unknown'), urgent=True)
		await critical('owner.transfer_fault', db_user_id)
	return settled

async def verify(client: Client, peer: Any, msg: Any, db_user_id: int, match: Any, found: tuple[Any, tuple[int, Any]] | None = None) -> str | None:
	"""نتيجة المسار، أو None عند تعذّر التأكيد."""
	kind, name, _data = match
	try:
		updated = await client.get_messages(peer, ids=msg.id)
	except Exception:
		return None
	if not original(updated) or updated.id != msg.id or updated.date != msg.date:
		return None
	state = reading(updated, match)
	try:
		if state == (kind, name, None):
			return await rejected(client, utils.get_input_channel(found[0]) if found else None, db_user_id, match)
		if state == match:
			return await resolve_transfer(client, peer, msg, db_user_id, match, found)
	except Exception as exc:
		logging.warning('Transfer verification failed: %s', type(exc).__name__)
	return None

def register_block_transfer_handlers(bot: Client) -> None:
	bot.add_event_handler(lambda e: toggle_block_transfer(e, bot), events.CallbackQuery(data=b'settings_block_transfer'))
