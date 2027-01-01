import asyncio
import os
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from statistics import median
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from database import db, exclusions, vault
from handlers.user.delete import tasks
import config

class History:
	def __init__(self, toggle):
		self.toggle = toggle
		self.sent = 0
		self.calls = 0
		self.change = None

	async def get_entity(self, chat):
		from telethon import types
		return types.User(id=chat)

	async def iter_messages(self, chat, **kwargs):
		for i in range(10000, 0, -1):
			yield SimpleNamespace(id=i, chat_id=chat)

	async def delete_messages(self, chat, ids):
		self.sent += len(ids)
		self.calls += 1
		if self.toggle and self.calls == 1:
			self.change = asyncio.create_task(exclusions.toggle(chat, [1], None))
		if self.toggle:
			assert 1 not in ids
		await asyncio.sleep(0)

async def sample(toggle):
	client = History(toggle)
	wait = 0
	queries = []
	open_db = db.get_connection
	lock = exclusions.lock

	def connect():
		conn = open_db()
		conn.set_trace_callback(lambda sql: queries.append(sql.split()[0]))
		return conn

	@asynccontextmanager
	async def timed(chat):
		nonlocal wait
		start = perf_counter()
		async with lock(chat):
			wait += perf_counter() - start
			yield

	if toggle:
		await db.execute('DELETE FROM excluded_messages')
	with patch.object(exclusions, 'lock', timed), patch.object(db, 'get_connection', connect), \
			patch.object(tasks, 'confirmed', AsyncMock(return_value=True)):
		start = perf_counter()
		await tasks.handle_delete_messages(SimpleNamespace(chat_id=10, client=client), 2)
		if client.change:
			await client.change
		elapsed = perf_counter()-start
	assert client.sent == 10000-int(toggle) and client.calls == 200
	return elapsed*1000, wait*1000, queries.count('SELECT'), queries.count('INSERT')

async def main():
	with tempfile.TemporaryDirectory() as folder:
		os.environ['BUNNY_KEY_FILE'] = str(Path(folder)/'key')
		config.DB_PATH = str(Path(folder)/'load.db')
		config.OWNER_ID = 0
		config.DELETE_BATCH_DELAY = 0
		vault.create_key()
		await db.init_db()
		await sample(False)
		for toggle in (False, True):
			rows = [await sample(toggle) for _ in range(15)]
			print('toggle', toggle, 'median ms, lock ms, SELECT, INSERT', [round(median(v), 3) for v in zip(*rows)])

if __name__ == '__main__':
	asyncio.run(main())
