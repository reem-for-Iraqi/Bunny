import argparse
import asyncio
import os
from pathlib import Path
import config
from database import db, vault

async def prepare(create):
	os.umask(0o077)
	if create:
		if Path(config.DB_PATH).exists():
			table = await db.fetchone("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'")
			if table and await db.fetchone("SELECT 1 FROM sessions WHERE session_string LIKE ?", (vault.prefix + '%',)):
				raise RuntimeError("Restore the existing session key")
		vault.create_key()
		print("Key created", vault.key_path())
	await db.init_db()
	print("Database verified", Path(config.DB_PATH).resolve())

if __name__ == '__main__':
	parser = argparse.ArgumentParser()
	parser.add_argument('--init-key', action='store_true')
	asyncio.run(prepare(parser.parse_args().init_key))
