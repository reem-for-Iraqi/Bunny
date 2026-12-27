from utils import localization as i18n
from managers.alerts import critical
import asyncio
import logging
import random
from weakref import WeakValueDictionary
from telethon import TelegramClient, errors, functions
from telethon.sessions import StringSession
from database import models, db, vault
from managers import process_manager, keep_online, linking
from utils.ui import send_notification, set_state, last_messages
import config

clients = {}
workers = {}
offline = {}
network = None
locks = WeakValueDictionary()
bot_client = None
invalid = (errors.SessionRevokedError, errors.SessionExpiredError, errors.AuthKeyUnregisteredError)
temporary = (OSError, EOFError, errors.TimedOutError, errors.ServerError, errors.FloodWaitError, errors.FloodPremiumWaitError)

async def disconnect(client):
	if client:
		try:
			await client.disconnect()
		except Exception as e:
			logging.warning("Disconnect failed: %s", type(e).__name__)

def make_client(value):
	return TelegramClient(StringSession(value), config.API_ID, config.API_HASH, auto_reconnect=False, connection_retries=0, request_retries=0, raise_last_call_error=True, flood_sleep_threshold=0)

async def get_client(user_id):
	client = clients.get(user_id)
	if client and client.is_connected() and await models.allowed(user_id) and user_id not in process_manager.blocked:
		return client
	return None

async def start_session(user_id):
	async with locks.setdefault(user_id, asyncio.Lock()):
		if not await models.allowed(user_id) or await db.fetchone("SELECT 1 FROM sessions WHERE user_id = ? AND logout_pending = 1", (user_id,)):
			return False
		if user_id not in workers or workers[user_id].done():
			process_manager.blocked.discard(user_id)
			task = asyncio.create_task(watch(user_id))
			workers[user_id] = task
			task.add_done_callback(lambda done: cleanup(user_id, done))
		return True

def cleanup(user_id, task):
	if workers.get(user_id) is task:
		workers.pop(user_id)
		offline.pop(user_id, None)
	if not task.cancelled() and task.exception():
		logging.error("Session stopped: %s", type(task.exception()).__name__)

async def clear_tasks(user_id):
	from handlers.user.mute_incoming import clear_queues
	from handlers.user.delete.commands import range_starts, forget
	from managers.client_events import cancel_handlers
	await asyncio.gather(cancel_handlers(user_id), keep_online.stop(user_id), clear_queues(user_id), process_manager.stop(user_id))
	for key in list(range_starts):
		if key[0] == user_id:
			forget(key)

async def watch(user_id):
	from managers.client_events import register_user_client_handlers
	count = 0
	while await models.allowed(user_id):
		settings = await models.get_settings(user_id)
		if not settings or not settings['is_active']:
			return
		client = None
		wait = 0
		try:
			value = await models.get_session(user_id)
			if not value:
				return
			client = make_client(value)
			await client.connect()
			await client(functions.updates.GetStateRequest())
			if not await models.allowed(user_id) or user_id in process_manager.blocked:
				return
			register_user_client_handlers(client, user_id)
			clients[user_id] = client
			settings = await models.get_settings(user_id)
			if settings['keep_online']:
				keep_online.start(user_id)
			disconnected = client.disconnected
			done, _ = await asyncio.wait([disconnected], timeout=30)
			if not done:
				count = 0
				offline.pop(user_id, None)
			await asyncio.shield(disconnected)
		except invalid:
			await db.execute("DELETE FROM sessions WHERE user_id = ? AND logout_pending = 0", (user_id,))
			await send_notification(user_id, i18n.text(user_id, 'start.expired'), urgent=True)
			return
		except temporary as e:
			logging.warning('Reconnect: %s', type(e).__name__)
			wait = getattr(e, 'seconds', 0)
		except Exception as e:
			logging.warning("Connection paused: %s", type(e).__name__)
			await send_notification(user_id, i18n.text(user_id, 'start.connection'), urgent=True)
			await critical('owner.session_fault', user_id)
			return
		finally:
			clients.pop(user_id, None)
			try:
				if user_id not in process_manager.blocked:
					await clear_tasks(user_id)
			finally:
				await disconnect(client)
		offline.setdefault(user_id, asyncio.get_running_loop().time())
		delay = (0, 1, 2, 5, 10, 15, 30)[min(count, 6)]
		count += 1
		if len(offline) > 1:
			delay += random.uniform(0, 0.5)
		if wait or not delay or not network:
			await asyncio.sleep(max(wait, delay))
		else:
			try:
				await asyncio.wait_for(network.wait(), delay)
			except TimeoutError:
				pass

async def stop_session(user_id):
	async with locks.setdefault(user_id, asyncio.Lock()):
		await shutdown(user_id)

async def shutdown(user_id):
	process_manager.blocked.add(user_id)
	offline.pop(user_id, None)
	task = workers.pop(user_id, None)
	if task and not task.done():
		task.cancel()
	await linking.cancel(user_id)
	await clear_tasks(user_id)
	if task:
		await asyncio.gather(task, return_exceptions=True)
	await disconnect(clients.pop(user_id, None))
	set_state(user_id, None)
	last_messages.pop(user_id, None)


async def logout_client(user_id):
	async with locks.setdefault(user_id, asyncio.Lock()):
		await shutdown(user_id)
		await db.execute("UPDATE sessions SET logout_pending = 1 WHERE user_id = ?", (user_id,))
		row = await db.fetchone("SELECT session_string FROM sessions WHERE user_id = ?", (user_id,))
		if not row:
			return False
		value = vault.decrypt(user_id, row[0])
		client = make_client(value)
		try:
			await client.connect()
			await client(functions.auth.LogOutRequest())
		except Exception:
			logging.warning("Logout needs verification for %s", user_id)
		finally:
			await disconnect(client)
		probe = make_client(value)
		try:
			await probe.connect()
			await probe(functions.updates.GetStateRequest())
		except invalid:
			return await db.run(lambda conn: conn.execute(
				"DELETE FROM sessions WHERE user_id = ? AND session_string = ? AND logout_pending = 1", (user_id, row[0])
			).rowcount == 1)
		except Exception as e:
			logging.warning("Logout unconfirmed: %s", type(e).__name__)
		finally:
			await disconnect(probe)
		return False
