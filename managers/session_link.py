"""اتصال الجلسة وجاهزيتها وقراءتها من التخزين."""
import asyncio
import logging
import random
import sqlite3
from typing import Any

from telethon import TelegramClient, errors, functions
from telethon.sessions import StringSession

import config
from database import models
from managers import process_manager
from utils.kinds import Client

# R14: إشارة تجهيز لكل عامل تُكملها التفعيل الناجح، فلا يُعدّ العامل المجدول اتصالاً جاهزاً.
ready: dict[Any, Any] = {}
READY_TIMEOUT = 8
offline: dict[Any, Any] = {}
network: asyncio.Event | None = None
invalid = (errors.SessionRevokedError, errors.SessionExpiredError, errors.AuthKeyUnregisteredError)
# البند 188: سبب واضح لكل حالة لا تفيد معها إعادة المحاولة.
closed = dict.fromkeys(invalid, 'expired')
closed.update(((errors.AuthKeyDuplicatedError, 'duplicated'), (errors.UserDeactivatedBanError, 'banned'), (errors.UserDeactivatedError, 'deactivated')))
temporary = (OSError, EOFError, errors.TimedOutError, errors.ServerError, errors.FloodWaitError, errors.FloodPremiumWaitError)


async def disconnect(client: Client) -> None:
	if client:
		from managers import media_cache
		media_cache.discard_client(client)
		try:
			await client.disconnect()
		except Exception as e:
			logging.warning("Disconnect failed: %s", type(e).__name__)


def make_client(value: str) -> Any:
	return TelegramClient(StringSession(value), config.API_ID, config.API_HASH, auto_reconnect=False, connection_retries=0, request_retries=0, raise_last_call_error=True, flood_sleep_threshold=0)


def mark_ready(user_id: int) -> None:
	event = ready.get(user_id)
	if event is not None:
		event.set()


async def wait_ready(user_id: int, timeout: float | None = None) -> bool:
	"""R14: انتظار محدود لإشارة التجهيز الفعلية؛ انتهاء المدة لا يلغي بدء الجلسة."""
	event = ready.get(user_id)
	if event is None:
		event = ready[user_id] = asyncio.Event()
	if event.is_set():
		return True
	try:
		await asyncio.wait_for(event.wait(), READY_TIMEOUT if timeout is None else timeout)
	except TimeoutError:
		return False
	return True


async def backoff(user_id: int, count: int, wait: int) -> None:
	offline.setdefault(user_id, asyncio.get_running_loop().time())
	delay: float = (0, 1, 2, 5, 10, 15, 30)[min(count, 6)]
	if len(offline) > 1:
		delay += random.uniform(0, 0.5)
	if wait or not delay or not network:
		await asyncio.sleep(max(wait, delay))
	else:
		try:
			await asyncio.wait_for(network.wait(), delay)
		except TimeoutError:
			pass


def temporary_storage_error(exc: BaseException) -> bool:
	code = getattr(exc, 'sqlite_errorcode', None)
	if code is None:
		return isinstance(exc, OSError) or any(word in str(exc).lower() for word in ('locked', 'busy', 'temporary', 'i/o'))
	return code & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN)


async def read_session(user_id: int) -> str | None:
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
	return None


async def sign_out(user_id: int, value: str) -> bool:
	"""تسجيل الخروج ثم التحقق باتصال ثانٍ. يعيد True إذا أكد تيليجرام أن الجلسة انتهت."""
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
		return True
	except Exception as e:
		logging.warning("Logout unconfirmed: %s", type(e).__name__)
	finally:
		await disconnect(probe)
	return False
