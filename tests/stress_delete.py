import asyncio
import gc
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace as Record
import psutil
from telethon import events, types
import config
from database import vault, db, exclusions
from unittest.mock import AsyncMock, patch
from handlers.user.delete import tasks as deletion
from handlers.user.delete.tasks import handle_delete_messages
from managers import process_manager as pm

class History:
	def __init__(self, n, confirm=True):
		self.n = n
		self.count = 0
		self.calls = 0
		self.confirm = confirm
		self.listener = None

	def add_event_handler(self, callback, event):
		assert isinstance(event, events.MessageDeleted)
		assert self.listener is None
		self.listener = callback

	def remove_event_handler(self, callback, event):
		assert event is events.MessageDeleted and self.listener == callback
		self.listener = None

	async def get_entity(self, chat):
		return types.Channel(chat, 'lab', types.ChatPhotoEmpty(), None, creator=True, megagroup=True)

	async def get_permissions(self, *args):
		return Record(is_creator=True)

	async def iter_messages(self, chat, **kwargs):
		for i in range(self.n, 0, -1):
			yield Record(id=i, chat_id=chat, grouped_id=None)

	async def delete_messages(self, chat, ids):
		assert ids[0] == self.n - self.count
		await asyncio.sleep(0)
		if self.confirm:
			await self.listener(Record(chat_id=chat, deleted_ids=list(ids)))
		self.count += len(ids)
		self.calls += 1

async def wave(users, size, cancel=False, *, confirm=True):
	# The question before deletion is a human step. This measures the work after it.
	with patch.object(deletion, 'confirmed', AsyncMock(return_value=True)):
		return await run_wave(users, size, cancel, confirm=confirm)

async def run_wave(users, size, cancel, *, confirm):
	clients = []
	tasks = []
	for user in range(1, users+1):
		for chat in range(user*10, user*10+5):
			client = History(size, confirm)
			event = Record(client=client, chat_id=chat)
			started = await pm.start(user, chat, 'delete', handle_delete_messages(event, user))
			assert started
			clients.append(client)
			tasks.append(pm.active_processes[user][chat])
	if cancel:
		while not all(c.calls for c in clients):
			assert not any(t.done() for t in tasks), 'Deletion ended before the cancellation checkpoint'
			await asyncio.sleep(.001)
		for user in range(1, users+1):
			await pm.stop(user)
		assert all(t.cancelled() for t in tasks)
	else:
		await asyncio.gather(*tasks)
		assert all(c.count == size for c in clients)
	for client, task in zip(clients, tasks, strict=True):
		progress = task.delete_progress
		assert client.listener is None
		assert progress.deleted == (client.count if confirm else 0)
		assert progress.unknown == (0 if confirm else client.count)
	await asyncio.sleep(0)
	assert not pm.active_processes and not pm.kinds and not exclusions.cache
	return sum(c.count for c in clients), sum(c.calls for c in clients)

async def bench(users, size, loops, delay, cancel=False):
	config.DELETE_BATCH_DELAY = delay
	process = psutil.Process()
	def memory():
		return process.memory_info().rss / 1048576
	gc.collect()
	before = memory()
	samples = [before]
	async def monitor():
		while True:
			samples.append(memory())
			await asyncio.sleep(.01)
	task = asyncio.create_task(monitor())
	start = time.perf_counter()
	cpu = time.process_time()
	total = calls = 0
	for _ in range(loops):
		n, batches = await wave(users, size, cancel)
		total += n
		calls += batches
	elapsed = time.perf_counter() - start
	used = time.process_time() - cpu
	task.cancel()
	await asyncio.gather(task, return_exceptions=True)
	gc.collect()
	after = memory()
	await asyncio.sleep(0)
	assert len(asyncio.all_tasks()) == 1
	return (f'{users*5} عمليات × {loops} جولات · {total} رسالة · {calls} دفعة\n'
		f'{elapsed:.3f}s · CPU {used:.3f}s · RSS MiB {before:.2f} / {max(*samples,after):.2f} / {after:.2f} · FD {process.num_fds() if hasattr(process,"num_fds") else "-"}')

async def check_missing_confirmations():
	# Exercise the real timeout once, separately from the throughput measurements.
	started = time.monotonic()
	await wave(1, 50, confirm=False)
	assert time.monotonic() - started >= config.DELETE_CONFIRM_WAIT

async def main():
	with tempfile.TemporaryDirectory() as folder:
		config.DB_PATH = str(Path(folder) / 'lab.db')
		config.OWNER_ID = 0
		os.environ['BUNNY_KEY_FILE'] = str(Path(folder) / 'key')
		vault.create_key()
		await db.init_db()
		await wave(1, 50)
		await check_missing_confirmations()
		for case in [(1, 300, 1, 2), (1, 100000, 1, 0), (10, 20000, 1, 0)] + [(10, 500, 100, 0)] * 5 + [(1, 10000, 50, 2, True)]:
			print(await bench(*case), flush=True)

if __name__ == '__main__':
	asyncio.run(main())
