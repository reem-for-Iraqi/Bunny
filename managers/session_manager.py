from utils import localization as i18n
from managers.alerts import critical
import asyncio
import logging
import random
import sqlite3
from weakref import WeakValueDictionary
from telethon import TelegramClient, errors, functions
from telethon.sessions import StringSession
from database import models, db, vault
from managers import process_manager, keep_online, linking, ownership
from utils.ui import send_notification, set_state, last_messages
import config

clients = {}
workers = {}
# R14: إشارة تجهيز لكل عامل تُكملها التفعيل الناجح، فلا يُعدّ العامل المجدول اتصالاً جاهزاً.
ready = {}
READY_TIMEOUT = 8
offline = {}
stalled = set()
# البند 135: حالة العمال المتوقفين مع السبب، تقرأها الصحة.
stopped = {}

def tracked_users():
	return set(workers) | stalled | set(ownership.tasks)

network = None
locks = WeakValueDictionary()
bot_client = None
invalid = (errors.SessionRevokedError, errors.SessionExpiredError, errors.AuthKeyUnregisteredError)
# البند 188: سبب واضح لكل حالة لا تفيد معها إعادة المحاولة.
closed = dict.fromkeys(invalid, 'expired')
closed.update(((errors.AuthKeyDuplicatedError, 'duplicated'), (errors.UserDeactivatedBanError, 'banned'), (errors.UserDeactivatedError, 'deactivated')))
retiring = set()
temporary = (OSError, EOFError, errors.TimedOutError, errors.ServerError, errors.FloodWaitError, errors.FloodPremiumWaitError)

async def disconnect(client):
	if client:
		from managers import media_cache
		media_cache.discard_client(client)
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
			ready[user_id] = asyncio.Event()
			spawn_worker(user_id)
		await ownership.resume(user_id)
		return True


def mark_ready(user_id):
	event = ready.get(user_id)
	if event is not None:
		event.set()


async def wait_ready(user_id, timeout=None):
	"""R14: انتظار محدود لإشارة التجهيز الفعلية؛ انتهاء المدة لا يلغي بدء الجلسة."""
	event = ready.get(user_id)
	if event is None:
		event = ready[user_id] = asyncio.Event()
	if event.is_set():
		return True
	try:
		await asyncio.wait_for(event.wait(), READY_TIMEOUT if timeout is None else timeout)
	except (asyncio.TimeoutError, TimeoutError):
		return False
	return True

def spawn_worker(user_id):
	stalled.discard(user_id)
	task = asyncio.create_task(watch(user_id))
	workers[user_id] = task
	stopped.pop(user_id, None)
	task.add_done_callback(lambda done: cleanup(user_id, done))

def cleanup(user_id, task):
	current = workers.get(user_id) is task
	if current:
		workers.pop(user_id)
		offline.pop(user_id, None)
	# R14: تنظيف عامل قديم لا يتجاوز حالة بديله، فلا يُسجَّل سببه مكان العامل الحالي.
	if not current:
		return
	# البند 135: العامل الذي لا يُعاد تشغيله يبقى مسجّلاً بسببه وتراه الصحة، ولا يختفي بصمت.
	if not task.cancelled() and task.exception():
		reason = type(task.exception()).__name__
		stopped[user_id] = reason
		logging.error("Session stopped: %s", reason)

async def clear_tasks(user_id):
	from handlers.user.mute_incoming import clear_queues
	from handlers.user.delete.commands import range_starts, forget
	from managers.client_events import cancel_handlers, forget_account
	from handlers.user import list_editor, reply_target
	forget_account(user_id)
	list_editor.drop_account(user_id)
	# R16: حالة مرجع الرد تتبع الحساب، فتُفرغ معه.
	reply_target.drop_account(user_id)
	keep_online.stop_recheck(user_id)
	ready.pop(user_id, None)
	await asyncio.gather(cancel_handlers(user_id), keep_online.stop(user_id), clear_queues(user_id), process_manager.stop(user_id))
	for key in list(range_starts):
		if key[0] == user_id:
			forget(key)

async def read_settings(user_id):
	for delay in (0, 1, 2, 4):
		if delay:
			await asyncio.sleep(delay)
		try:
			if user_id in process_manager.blocked or not await models.allowed(user_id):
				return None
			return await models.get_settings(user_id)
		except (OSError, sqlite3.OperationalError) as exc:
			logging.warning('Session settings read failed: %s', type(exc).__name__)
	stalled.add(user_id)
	logging.error('Session settings unavailable, awaiting health check for %s', user_id)
	return None

async def retry_stalled():
	for uid in tuple(stalled):
		async with locks.setdefault(uid, asyncio.Lock()):
			if uid not in stalled or uid in workers:
				continue
			if uid in process_manager.blocked:
				stalled.discard(uid)
				continue
			try:
				settings = await models.get_settings(uid)
				if settings and settings['is_active'] and await models.allowed(uid):
					if not await db.fetchone('SELECT 1 FROM sessions WHERE user_id=? AND logout_pending=1', (uid,)):
						spawn_worker(uid)
				stalled.discard(uid)
			except (OSError, sqlite3.OperationalError) as exc:
				logging.warning('Session retry deferred: %s', type(exc).__name__)

async def activate(client, user_id):
	from managers.client_events import register_user_client_handlers
	await client.connect()
	await client(functions.updates.GetStateRequest())
	if not await models.allowed(user_id) or user_id in process_manager.blocked:
		return
	settings = await read_settings(user_id)
	if not settings or not settings["is_active"]:
		return
	register_user_client_handlers(client, user_id)
	clients[user_id] = client
	mark_ready(user_id)
	keep_online.start_recheck(user_id)
	if settings['keep_online']:
		keep_online.start(user_id)
	from handlers.user import transfer_catchup
	transfer_catchup.start(client, user_id)
	return True

async def backoff(user_id, count, wait):
	offline.setdefault(user_id, asyncio.get_running_loop().time())
	delay = (0, 1, 2, 5, 10, 15, 30)[min(count, 6)]
	if len(offline) > 1:
		delay += random.uniform(0, 0.5)
	if wait or not delay or not network:
		await asyncio.sleep(max(wait, delay))
	else:
		try:
			await asyncio.wait_for(network.wait(), delay)
		except TimeoutError:
			pass

def temporary_storage_error(exc):
	code = getattr(exc, 'sqlite_errorcode', None)
	if code is None:
		return isinstance(exc, OSError) or any(word in str(exc).lower() for word in ('locked', 'busy', 'temporary', 'i/o'))
	return code & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN)

async def read_session(user_id):
	failures = 0
	delays = (1, 2, 5, 10, 30)
	while user_id not in process_manager.blocked:
		try:
			if failures:
				settings = await models.get_settings(user_id)
				if not settings or not settings['is_active'] or not await models.allowed(user_id):
					return None
			return await models.get_session(user_id)
		except (OSError, sqlite3.OperationalError) as exc:
			if not temporary_storage_error(exc):
				raise
			if not failures:
				logging.warning('Session storage temporarily unavailable: %s', type(exc).__name__)
			await asyncio.sleep(delays[min(failures, len(delays)-1)])
			failures += 1

async def conclude(user_id, key):
	"""إشعار واحد بالسبب. الجلسة الملغاة وحدها تُحذف، وغيرها يبقى متوقفًا حتى يشغّله صاحبه."""
	stopped[user_id] = key
	if key in ('expired', 'duplicated'):
		await db.execute("DELETE FROM sessions WHERE user_id = ? AND logout_pending = 0", (user_id,))
	else:
		await models.update_settings(user_id, is_active=0)
	await send_notification(user_id, i18n.text(user_id, 'start.' + key), urgent=True, group='account')
	if key != 'expired':
		await critical('owner.session_fault', user_id)


def retire(user_id, exc):
	# الخطأ ظهر داخل معالج حدث، والإيقاف يلغي المعالجات، فيكمل في مهمة مستقلة.
	task = asyncio.create_task(finish_worker(user_id, closed[type(exc)]))
	retiring.add(task)
	task.add_done_callback(retiring.discard)
	return task


async def finish_worker(user_id, key):
	worker = workers.get(user_id)
	if not worker:
		return
	worker.cancel()
	await asyncio.gather(worker, return_exceptions=True)
	if worker.cancelled():
		await conclude(user_id, key)


async def watch(user_id):
	count = 0
	while True:
		settings = await read_settings(user_id)
		if not settings or not settings['is_active']:
			return
		client = None
		wait = 0
		try:
			value = await read_session(user_id)
			if not value:
				return
			client = make_client(value)
			if not await activate(client, user_id):
				return
			disconnected = client.disconnected
			done, _ = await asyncio.wait([disconnected], timeout=30)
			if not done:
				count = 0
				offline.pop(user_id, None)
			await asyncio.shield(disconnected)
		except tuple(closed) as exc:
			# البند 135: انتهاء التفويض لا إعادة تشغيل له، ويبقى العامل ظاهراً كمتوقف بسبب.
			logging.warning('Session closed: %s', type(exc).__name__)
			return await conclude(user_id, closed[type(exc)])
		except temporary as e:
			logging.warning('Reconnect: %s', type(e).__name__)
			# البنود 125 و146: يُسجَّل الانقطاع للحالة، والانتظار يحترم المدة المطلوبة.
			from managers import health
			health.note_disconnect(user_id, type(e).__name__)
			wait = getattr(e, 'seconds', 0)
		except Exception as e:
			# البند 135: الخطأ المجهول لا إعادة تشغيل عمياء، ويبقى مسجّلاً بسببه.
			stopped[user_id] = type(e).__name__
			logging.warning("Connection paused: %s", type(e).__name__)
			await send_notification(user_id, i18n.text(user_id, 'start.connection'), urgent=True, group='account')
			await critical('owner.session_fault', user_id)
			return
		finally:
			clients.pop(user_id, None)
			try:
				if user_id not in process_manager.blocked:
					await clear_tasks(user_id)
			finally:
				await disconnect(client)
		await backoff(user_id, count, wait)
		count += 1

async def stop_session(user_id):
	async with locks.setdefault(user_id, asyncio.Lock()):
		await shutdown(user_id)

async def shutdown(user_id):
	stalled.discard(user_id)
	process_manager.blocked.add(user_id)
	offline.pop(user_id, None)
	task = workers.pop(user_id, None)
	if task and not task.done():
		task.cancel()
	await linking.cancel(user_id)
	await clear_tasks(user_id)
	await ownership.suspend(user_id)
	if task:
		await asyncio.gather(task, return_exceptions=True)
	await disconnect(clients.pop(user_id, None))
	set_state(user_id, None)
	last_messages.pop(user_id, None)


async def logout_client(user_id):
	async with locks.setdefault(user_id, asyncio.Lock()):
		await shutdown(user_id)
		await ownership.forget(user_id)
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
