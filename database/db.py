import asyncio
import sqlite3
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

import config
from database import snapshots
from database.migration import initialize

db_lock = asyncio.Lock()
pool = None
cache: OrderedDict[Any, Any] = OrderedDict()
archives = ThreadPoolExecutor(max_workers=1,thread_name_prefix="BunnyArchive")

def get_connection() -> sqlite3.Connection:
	conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
	conn.row_factory = sqlite3.Row
	conn.execute("PRAGMA foreign_keys = ON")
	return conn

def invalidate() -> None:
	cache.clear()

async def complete(func: Any, *args: Any) -> Any:
	return await finish(asyncio.create_task(asyncio.to_thread(func, *args)))

async def archive_job(func: Any, *args: Any) -> Any:
	return await finish(asyncio.get_running_loop().run_in_executor(archives,func,*args))

async def finish(task: Any) -> Any:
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

def connect() -> None:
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

async def open_pool() -> None:
	async with db_lock:
		if pool is None:
			invalidate()
			await complete(connect)

async def close_pool() -> None:
	global pool
	async with db_lock:
		current, pool = pool, None
		invalidate()
		if current:
			await complete(current.close)

def _run(func: Callable[..., Any], write: bool, conn: sqlite3.Connection | None = None) -> int | list[sqlite3.Row] | set[Path] | sqlite3.Row | tuple[list[sqlite3.Row] | set[Path], dict[str, tuple[Any, ...]] | int] | None:
	if conn is None:
		with closing(get_connection()) as temp:
			return _run(func, write, temp)
	with conn:
		if write:
			conn.execute("BEGIN IMMEDIATE")
		return func(conn)

async def run(func: Callable[..., Any], write: bool = True) -> Any:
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

async def execute(query: str, params: tuple[Any, ...] = ()) -> Any:
	return await run(lambda conn: conn.execute(query, params).lastrowid)

async def fetchone(query: str, params: tuple[Any, ...] = ()) -> Any:
	return await run(lambda conn: conn.execute(query, params).fetchone(), False)

async def cached(query: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
	key = query, params
	if pool is None:
		return await fetchone(query, params)
	if key in cache:
		cache.move_to_end(key)
		return cache[key]
	async with db_lock:
		if key not in cache:
			def read(conn: sqlite3.Connection) -> sqlite3.Row | None:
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

async def fetchall(query: str, params: tuple[Any, ...] = ()) -> Any:
	return await run(lambda conn: conn.execute(query, params).fetchall(), False)

async def init_db() -> None:
	await run(initialize)
	await complete(snapshots.prune)
