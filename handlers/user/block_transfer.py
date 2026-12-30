from utils import localization as i18n
from managers.alerts import critical
import asyncio
from handlers.user import previous_owner
from handlers.user.transfer_delete import resolve_transfer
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

def load_states(raw):
	try:
		value = json.loads(raw)
	except (TypeError, ValueError):
		return {}
	if isinstance(value, list):
		return {str(mid): DONE for mid in value}
	if not isinstance(value, dict):
		return {}
	return {str(mid): state for mid, state in value.items() if state in (RESERVED, RUNNING, DONE)}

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
		if states.get(str(msg.id)) in (RUNNING, DONE):
			return False
		states[str(msg.id)] = RESERVED
		save_states(conn, db_user_id, states)
		return True

	def mark(state):
		def update(conn):
			row = conn.execute("SELECT recent_transfers FROM settings WHERE user_id = ?", (db_user_id,)).fetchone()
			states = load_states(row[0]) if row else {}
			states[str(msg.id)] = state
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
		await send_notification(db_user_id, i18n.text(db_user_id, 'block_transfer.inspect'), urgent=True)
		await critical('owner.transfer_fault', db_user_id)
		return True
	await db.run(mark(RUNNING))
	async with asyncio.TaskGroup() as tasks:
		if bot:
			info = tasks.create_task(previous_owner.lookup(client, msg, db_user_id, match))
		rejected = tasks.create_task(reject(client, peer, msg, db_user_id, match))
	settled = rejected.result()
	await db.run(mark(DONE if settled else RUNNING))
	if settled and bot:
		await previous_owner.notify(bot, client, db_user_id, match[1], info.result())
	return True

async def reject(client, peer, msg, db_user_id, match):
	kind, name, data = match
	try:
		await client(functions.messages.GetBotCallbackAnswerRequest(peer, msg.id, data=data))
	except Exception:
		pass
	settled = await verify(client, peer, msg, db_user_id, match)
	if not settled:
		await send_notification(db_user_id, i18n.text(db_user_id, 'block_transfer.unknown'), urgent=True)
		await critical('owner.transfer_fault', db_user_id)
	return settled

async def verify(client, peer, msg, db_user_id, match):
	kind, name, data = match
	try:
		updated = await client.get_messages(peer, ids=msg.id)
	except Exception:
		return False
	if not original(updated) or updated.id != msg.id or updated.date != msg.date:
		return False
	state = classify(updated)
	if state == (kind, name, None):
		return True
	if state == match:
		try:
			return bool(await resolve_transfer(client, peer, msg, db_user_id, match))
		except Exception:
			return False
	return False

def register_block_transfer_handlers(bot):
	bot.add_event_handler(lambda e: toggle_block_transfer(e, bot), events.CallbackQuery(data=b'settings_block_transfer'))
