import asyncio
import sqlite3
import config
from database.migration import initialize

db_lock = asyncio.Lock()

def get_connection():
	conn = sqlite3.connect(config.DB_PATH)
	conn.row_factory = sqlite3.Row
	conn.execute("PRAGMA foreign_keys = ON")
	return conn

def _run(func, write):
	conn = get_connection()
	try:
		with conn:
			if write:
				conn.execute("BEGIN IMMEDIATE")
			return func(conn)
	finally:
		conn.close()

async def run(func, write=True):
	async with db_lock:
		task = asyncio.create_task(asyncio.to_thread(_run, func, write))
		try:
			return await asyncio.shield(task)
		except asyncio.CancelledError:
			await task
			raise

async def execute(query, params=()):
	return await run(lambda conn: conn.execute(query, params).lastrowid)

async def fetchone(query, params=()):
	return await run(lambda conn: conn.execute(query, params).fetchone(), False)

async def fetchall(query, params=()):
	return await run(lambda conn: conn.execute(query, params).fetchall(), False)

async def init_db():
	await run(initialize)
