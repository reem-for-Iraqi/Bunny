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
		recent = json.loads(row[0])
		if msg.id in recent or (len(recent) >= 128 and msg.id < min(recent)):
			return False
		recent = sorted([*recent, msg.id])[-128:]
		conn.execute("UPDATE settings SET recent_transfers = ? WHERE user_id = ?", (json.dumps(recent), db_user_id))
		return True

	if not await db.run(reserve):
		return True
	from managers import session_manager
	bot = session_manager.bot_client
	try:
		peer = await event.get_input_chat()
	except Exception:
		await send_notification(db_user_id, i18n.text(db_user_id, 'block_transfer.inspect', mid=msg.id), urgent=True)
		await critical('owner.transfer_fault', db_user_id)
		return True
	async with asyncio.TaskGroup() as tasks:
		if bot:
			info = tasks.create_task(previous_owner.lookup(client, msg, db_user_id, match))
		await reject(client, peer, msg, db_user_id, match)
	if bot:
		await previous_owner.notify(bot, client, db_user_id, msg.id, info.result())
	return True

async def reject(client, peer, msg, db_user_id, match):
	kind, name, data = match
	try:
		await client(functions.messages.GetBotCallbackAnswerRequest(peer, msg.id, data=data))
		updated = await client.get_messages(peer, ids=msg.id)
		if original(updated) and updated.id == msg.id and updated.date == msg.date:
			state = classify(updated)
			if state == (kind, name, None):
				return True
			if state == match:
				if await resolve_transfer(client, peer, msg, db_user_id, match):
					return True
	except Exception:
		pass
	await send_notification(db_user_id, i18n.text(db_user_id, 'block_transfer.unknown', mid=msg.id), urgent=True)
	await critical('owner.transfer_fault', db_user_id)
	return True

def register_block_transfer_handlers(bot):
	bot.add_event_handler(lambda e: toggle_block_transfer(e, bot), events.CallbackQuery(data=b'settings_block_transfer'))
