import asyncio
import sqlite3
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import config
from database import snapshots
from database.migration import initialize

db_lock = asyncio.Lock()
pool = None
cache = OrderedDict()
archives = ThreadPoolExecutor(max_workers=1,thread_name_prefix="BunnyArchive")

def get_connection():
	conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
	conn.row_factory = sqlite3.Row
	conn.execute("PRAGMA foreign_keys = ON")
	return conn

def invalidate():
	cache.clear()

async def complete(func, *args):
	return await finish(asyncio.create_task(asyncio.to_thread(func, *args)))

async def archive_job(func, *args):
	return await finish(asyncio.get_running_loop().run_in_executor(archives,func,*args))

async def finish(task):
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

def connect():
	global pool
	conn = get_connection()
	try:
		if conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] != 'wal':
			raise RuntimeError('WAL unavailable')
		conn.execute("PRAGMA synchronous=FULL")
		pool = conn
	except BaseException:
		conn.close()
		raise

async def open_pool():
	async with db_lock:
		if pool is None:
			invalidate()
			await complete(connect)

async def close_pool():
	global pool
	async with db_lock:
		current, pool = pool, None
		invalidate()
		if current:
			await complete(current.close)

def _run(func, write, conn=None):
	if conn is None:
		with closing(get_connection()) as temp:
			return _run(func, write, temp)
	with conn:
		if write:
			conn.execute("BEGIN IMMEDIATE")
		return func(conn)

async def run(func, write=True):
	async with db_lock:
		if write:
			invalidate()
		try:
			return await complete(_run, func, write, pool)
		except sqlite3.ProgrammingError as exc:
			if pool and "closed database" in str(exc):
				invalidate()
				await complete(connect)
			raise
		finally:
			if write:
				invalidate()

async def execute(query, params=()):
	return await run(lambda conn: conn.execute(query, params).lastrowid)

async def fetchone(query, params=()):
	return await run(lambda conn: conn.execute(query, params).fetchone(), False)

async def cached(query, params=()):
	key = query, params
	if pool is None:
		return await fetchone(query, params)
	if key in cache:
		cache.move_to_end(key)
		return cache[key]
	async with db_lock:
		if key not in cache:
			def read(conn):
				return conn.execute(query,params).fetchone()
			try:
				row = await complete(_run,read,False,pool)
			except sqlite3.ProgrammingError as exc:
				if not pool or 'closed database' not in str(exc):
					raise
				invalidate()
				await complete(connect)
				row = await complete(_run,read,False,pool)
			if pool is None:
				return row
			cache[key] = row
			if len(cache) > 4096:
				cache.popitem(last=False)
		return cache[key]

async def fetchall(query, params=()):
	return await run(lambda conn: conn.execute(query, params).fetchall(), False)

async def init_db():
	await run(initialize)
	await complete(snapshots.prune)
