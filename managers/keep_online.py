import asyncio
import logging

from telethon import errors
from telethon.tl.functions.account import UpdateStatusRequest

import config
from utils.kinds import Client

MARGIN = 4
# البند 87: الفحص الدوري لسجلات الكتم مرة كل 24 ساعة.
MUTE_RECHECK_SECONDS = 24 * 60 * 60

_tasks: dict[int, asyncio.Task] = {}
_recheck_tasks: dict[int, asyncio.Task] = {}
_last_recheck: dict[int, float] = {}

async def maybe_recheck_mutes(user_id: int, client: Client, now: float | None = None) -> int:
	# البند 87: فحص يومي لمحادثات الكتم وحدها، لا يمس بقية المحادثات.
	import time
	now = time.monotonic() if now is None else now
	last = _last_recheck.get(user_id)
	if last is not None and now - last < MUTE_RECHECK_SECONDS:
		return 0
	_last_recheck[user_id] = now
	from handlers.user.mute import recheck_muted_chats
	return await recheck_muted_chats(user_id, client)


async def _keep_online_loop(user_id: int) -> None:
	from managers import session_manager
	interval = config.KEEP_ONLINE_INTERVAL_MINUTES * 60
	try:
		while True:
			client = session_manager.clients.get(user_id)
			wait = interval
			if client and client.is_connected():
				try:
					await client(UpdateStatusRequest(offline=False))
				except errors.FloodWaitError as e:
					# البند 146: نحترم المدة المطلوبة من الخطأ مع هامش، والانتظار قابل للإلغاء.
					wait = max(interval, int(getattr(e, 'seconds', 0) or 0) + MARGIN)
					logging.warning('Keep-online wait: %s seconds', wait)
				except Exception as e:
					logging.warning('Keep-online ping failed: %s', type(e).__name__)
			await asyncio.sleep(wait)
	except asyncio.CancelledError:
		pass

def start_recheck(user_id: int) -> None:
	# R05: فحص سجلات الكتم مستقل عن تفضيل keep_online، وبمخطّط واحد لكل حساب.
	task = _recheck_tasks.get(user_id)
	if task is not None and not task.done():
		return
	_recheck_tasks[user_id] = asyncio.create_task(_recheck_loop(user_id))


async def _recheck_loop(user_id: int) -> None:
	from managers import session_manager
	try:
		while True:
			client = session_manager.clients.get(user_id)
			if client is None:
				return
			try:
				await maybe_recheck_mutes(user_id, client)
			except Exception as e:
				logging.warning('Mute recheck failed: %s', type(e).__name__)
			await asyncio.sleep(MUTE_RECHECK_SECONDS)
	except asyncio.CancelledError:
		pass


def stop_recheck(user_id: int) -> None:
	task = _recheck_tasks.pop(user_id, None)
	if task and not task.done():
		task.cancel()


def cancel_members() -> None:
	for uid in list(_tasks):
		if uid != config.OWNER_ID:
			_tasks.pop(uid).cancel()


async def resume_members() -> None:
	from database import db
	rows = await db.fetchall('SELECT user_id FROM settings JOIN users USING(user_id) WHERE keep_online=1 AND is_active=1 AND is_approved=1 AND is_paused=0')
	for uid, in rows:
		await resume_member(uid)


async def resume_member(uid: int) -> None:
	# R04: رفع المنع الفردي يعيد التشغيل لعضو واحد، وبشروط الأهلية نفسها.
	from database import db
	from managers import permissions, process_manager, session_manager
	if uid == config.OWNER_ID or uid not in session_manager.clients or uid in process_manager.blocked:
		return
	row = await db.fetchone('SELECT 1 FROM settings JOIN users USING(user_id) WHERE user_id=? AND keep_online=1 AND is_active=1 AND is_approved=1 AND is_paused=0', (uid,))
	if row and permissions.allowed(uid, 'online'):
		start(uid)


def start(user_id: int) -> None:
	from managers import permissions
	if not permissions.allowed(user_id, 'online'):
		return
	if user_id in _tasks and not _tasks[user_id].done():
		return
	_tasks[user_id] = asyncio.create_task(_keep_online_loop(user_id))

async def stop(user_id: int) -> None:
	task = _tasks.pop(user_id, None)
	if task and not task.done():
		task.cancel()
		await asyncio.gather(task, return_exceptions=True)

def is_running(user_id: int) -> bool:
	return user_id in _tasks and not _tasks[user_id].done()
