import asyncio
from weakref import WeakValueDictionary
from contextlib import asynccontextmanager
from database import db

cache = {}
locks = WeakValueDictionary()

def lock(chat_id):
	return locks.get(chat_id) or locks.setdefault(chat_id, asyncio.Lock())

@asynccontextmanager
async def shared(chat_id):
	async with lock(chat_id):
		if chat_id not in cache:
			rows = await db.fetchall("SELECT message_id, group_id FROM excluded_messages WHERE chat_id = ?", (chat_id,))
			cache[chat_id] = [0, {r[0] for r in rows}, {r[1] for r in rows if r[1]}]
		entry = cache[chat_id]
		entry[0] += 1
	try:
		yield entry
	finally:
		entry[0] -= 1
		if not entry[0]:
			cache.pop(chat_id, None)

def change(conn, chat_id, ids, group_id):
	marks = ','.join('?' for _ in ids)
	where = f"chat_id = ? AND (message_id IN ({marks}) OR group_id = ?)"
	params = (chat_id, *ids, group_id)
	found = conn.execute(f"SELECT message_id, group_id FROM excluded_messages WHERE {where}", params).fetchall()
	if found:
		conn.execute(f"DELETE FROM excluded_messages WHERE {where}", params)
	else:
		conn.executemany("INSERT INTO excluded_messages (chat_id, message_id, group_id) VALUES (?, ?, ?)", [(chat_id, mid, group_id) for mid in ids])
	count = conn.execute("SELECT COUNT(DISTINCT COALESCE('g:' || group_id, 'm:' || message_id)) FROM excluded_messages WHERE chat_id = ?", (chat_id,)).fetchone()[0]
	return found, count

async def toggle(chat_id, ids, group_id):
	async with lock(chat_id):
		task = asyncio.create_task(commit(chat_id, ids, group_id))
		cancelled = False
		while not task.done():
			try:
				await asyncio.shield(task)
			except asyncio.CancelledError:
				cancelled = True
		result = task.result()
		if cancelled:
			raise asyncio.CancelledError
		return result

async def commit(chat_id, ids, group_id):
	found, count = await db.run(lambda conn: change(conn, chat_id, ids, group_id))
	if chat_id in cache:
		_, messages, groups = cache[chat_id]
		if found:
			messages.difference_update(r[0] for r in found)
			groups.difference_update(r[1] for r in found)
		else:
			messages.update(ids)
			if group_id:
				groups.add(group_id)
	return not found, count
