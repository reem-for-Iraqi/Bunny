import asyncio
import logging
import typing
from telethon import errors
from telethon.tl.functions.account import UpdateStatusRequest
import config

MARGIN = 4

_tasks: typing.Dict[int, asyncio.Task] = {}

async def _keep_online_loop(user_id: int):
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

def cancel_members():
	for uid in list(_tasks):
		if uid != config.OWNER_ID:
			_tasks.pop(uid).cancel()


async def resume_members():
	from database import db
	from managers import session_manager, process_manager
	rows = await db.fetchall('SELECT user_id FROM settings JOIN users USING(user_id) WHERE keep_online=1 AND is_active=1 AND is_approved=1 AND is_paused=0')
	for uid, in rows:
		if uid != config.OWNER_ID and uid in session_manager.clients and uid not in process_manager.blocked:
			start(uid)


def start(user_id: int):
	from managers import permissions
	if not permissions.allowed(user_id, 'online'):
		return
	if user_id in _tasks and not _tasks[user_id].done():
		return
	_tasks[user_id] = asyncio.create_task(_keep_online_loop(user_id))

async def stop(user_id: int):
	task = _tasks.pop(user_id, None)
	if task and not task.done():
		task.cancel()
		await asyncio.gather(task, return_exceptions=True)

def is_running(user_id: int) -> bool:
	return user_id in _tasks and not _tasks[user_id].done()
