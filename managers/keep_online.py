import asyncio
import logging
import typing
from telethon.tl.functions.account import UpdateStatusRequest
import config

_tasks: typing.Dict[int, asyncio.Task] = {}

async def _keep_online_loop(user_id: int):
	from managers import session_manager
	interval = config.KEEP_ONLINE_INTERVAL_MINUTES * 60
	try:
		while True:
			client = session_manager.clients.get(user_id)
			if client and client.is_connected():
				try:
					await client(UpdateStatusRequest(offline=False))
				except Exception as e:
					logging.warning('Keep-online ping failed: %s', type(e).__name__)
			await asyncio.sleep(interval)
	except asyncio.CancelledError:
		pass

def start(user_id: int):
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
