from utils import localization as i18n
from managers.alerts import critical
import time
from handlers.user import previous_owner
from handlers.user.transfer_delete import resolve_transfer, REJECTED, CONTAINED
import json
from telethon import events, functions
from database import models, db
from handlers.user.transfer_checks import classify, SERVICE
from utils.ui import send_notification

def get_block_transfer_status(settings, user_id=None):
	return i18n.text(user_id, 'settings.enabled') if settings.get('block_transfer') else i18n.text(user_id, 'settings.disabled')

async def toggle_block_transfer(event, client):
	from handlers.user.settings import settings_dashboard
	user_id = event.sender_id
	settings = await models.get_settings(user_id)
	await models.update_settings(user_id, block_transfer=int(not settings['block_transfer']))
	await settings_dashboard(event, client)

def original(msg):
	return (getattr(msg, 'chat_id', None) == SERVICE and msg.sender_id == SERVICE
		and not msg.out and not msg.fwd_from)

RESERVED = 'reserved'
RUNNING = 'running'
DONE = 'done'

# R07: الحجز الحيّ يمنع محاولة ثانية، والحجز المهجور قبل الإرسال يُستعاد بعد مهلة.
RESERVATION_TTL = 300


def load_states(raw):
	try:
		value = json.loads(raw)
	except (TypeError, ValueError):
		return {}
	if isinstance(value, list):
		return {str(mid): dict(state=DONE, at=None) for mid in value}
	if not isinstance(value, dict):
		return {}
	states = {}
	for mid, entry in value.items():
		if isinstance(entry, str) and entry in (RESERVED, RUNNING, DONE):
			states[str(mid)] = dict(state=entry, at=None)
		elif isinstance(entry, dict) and entry.get('state') in (RESERVED, RUNNING, DONE):
			at = entry.get('at')
			states[str(mid)] = dict(state=entry['state'], at=at if isinstance(at, (int, float)) else None)
	return states


def take_reservation(states, mid, now):
	# R07: RESERVED حيّ لا يُحجز مرتين؛ والمهجور (RESERVED بلا إرسال) يُستعاد بعد المهلة وحدها.
	current = states.get(str(mid))
	if current:
		if current['state'] in (RUNNING, DONE):
			return False
		if current['at'] is not None and now - current['at'] < RESERVATION_TTL:
			return False
	states[str(mid)] = dict(state=RESERVED, at=now)
	return True

def save_states(conn, user_id, states):
	keep = sorted(states.items(), key=lambda item: int(item[0]) if str(item[0]).isdigit() else 0)[-128:]
	conn.execute("UPDATE settings SET recent_transfers = ? WHERE user_id = ?", (json.dumps(dict(keep)), user_id))

async def check_block_transfer(event, db_user_id):
	msg = event.message
	if not original(msg):
		return False
	match = classify(msg)
	if not match or not match[2]:
		return True
	client = event.client
	def reserve(conn):
		row = conn.execute("SELECT recent_transfers FROM settings JOIN users USING(user_id) WHERE user_id = ? AND block_transfer = 1 AND is_active = 1 AND is_approved = 1 AND is_paused = 0", (db_user_id,)).fetchone()
		if not row:
			return False
		states = load_states(row[0])
		if not take_reservation(states, msg.id, time.time()):
			return False
		save_states(conn, db_user_id, states)
		return True

	def mark(state):
		def update(conn):
			row = conn.execute("SELECT recent_transfers FROM settings WHERE user_id = ?", (db_user_id,)).fetchone()
			states = load_states(row[0]) if row else {}
			states[str(msg.id)] = dict(state=state, at=time.time())
			save_states(conn, db_user_id, states)
			return True
		return update

	if not await db.run(reserve):
		return True
	from managers import session_manager
	bot = session_manager.bot_client
	try:
		peer = await event.get_input_chat()
	except Exception:
		return await unreachable(db_user_id, msg)
	found = await previous_owner.lookup(client, msg, db_user_id, match)
	await db.run(mark(RUNNING))
	settled = await reject(client, peer, msg, db_user_id, match, found)
	await db.run(mark(DONE if settled else RUNNING))
	# الاحتواء له تنبيهه المستقل، ولا يُعرض كنجاح للرفض.
	if settled not in (None, CONTAINED) and bot and found:
		await previous_owner.notify(bot, client, db_user_id, match[1], found[1])
	return True

async def unreachable(db_user_id, msg):
	# R07: فشل محلي قبل أي إرسال يُحرّر الحجز، فيُعاد فوراً بلا انتظار مهلة.
	# R17: الدالة تجمع التحرير والتنبيه في مكان واحد.
	def release(conn):
		row = conn.execute("SELECT recent_transfers FROM settings WHERE user_id = ?", (db_user_id,)).fetchone()
		states = load_states(row[0]) if row else {}
		if states.get(str(msg.id), {}).get('state') == RESERVED:
			states.pop(str(msg.id), None)
			save_states(conn, db_user_id, states)
		return True
	await db.run(release)
	await send_notification(db_user_id, i18n.text(db_user_id, 'block_transfer.inspect'), urgent=True)
	await critical('owner.transfer_fault', db_user_id)
	return True


async def reject(client, peer, msg, db_user_id, match, found=None):
	kind, name, data = match
	try:
		await client(functions.messages.GetBotCallbackAnswerRequest(peer, msg.id, data=data))
	except Exception:
		pass
	settled = await verify(client, peer, msg, db_user_id, match, found)
	if not settled:
		await send_notification(db_user_id, i18n.text(db_user_id, 'block_transfer.unknown'), urgent=True)
		await critical('owner.transfer_fault', db_user_id)
	return settled

async def verify(client, peer, msg, db_user_id, match, found=None):
	"""نتيجة المسار، أو None عند تعذّر التأكيد."""
	kind, name, data = match
	try:
		updated = await client.get_messages(peer, ids=msg.id)
	except Exception:
		return None
	if not original(updated) or updated.id != msg.id or updated.date != msg.date:
		return None
	state = classify(updated)
	if state == (kind, name, None):
		return REJECTED
	if state == match:
		try:
			return await resolve_transfer(client, peer, msg, db_user_id, match, found)
		except Exception:
			return None
	return None

def register_block_transfer_handlers(bot):
	bot.add_event_handler(lambda e: toggle_block_transfer(e, bot), events.CallbackQuery(data=b'settings_block_transfer'))
