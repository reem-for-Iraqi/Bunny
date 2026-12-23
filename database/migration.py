import hashlib
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
import config
from database import vault
from database.schema import tables

def columns(conn, table):
	return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]

def definitions(body):
	for line in body.strip().splitlines():
		line = line.strip().rstrip(',')
		if not line.startswith(('FOREIGN KEY', 'PRIMARY KEY')):
			yield line.split()[0], line

def needs_update(conn):
	for name, body in tables.items():
		current = columns(conn, name)
		if any(key not in current for key, _ in definitions(body)):
			return True
	return any(value and not value.startswith(vault.prefix) for value, in conn.execute("SELECT session_string FROM sessions"))

def check(conn):
	if conn.execute("PRAGMA integrity_check").fetchone()[0] != 'ok':
		raise ValueError("SQLite integrity check failed")
	for uid, value in conn.execute("SELECT user_id, session_string FROM sessions"):
		vault.decrypt(uid, value)

def fingerprint(conn, original):
	result = hashlib.sha256()
	for name, fields in original.items():
		if not fields:
			continue
		select = ', '.join('"' + key.replace('"', '""') + '"' for key in fields)
		for row in conn.execute(f"SELECT {select} FROM {name} ORDER BY rowid"):
			values = list(row)
			if name == 'sessions' and 'session_string' in fields:
				i = fields.index('session_string')
				values[i] = vault.decrypt(values[fields.index('user_id')], values[i])
			result.update(repr((name, values)).encode())
	return result.digest()

def upgrade(conn):
	original = {name: columns(conn, name) for name in tables}
	before = fingerprint(conn, original)
	for name, body in tables.items():
		if not original[name]:
			conn.execute(f"CREATE TABLE {name} ({body})")
			continue
		for key, line in definitions(body):
			if key not in original[name]:
				conn.execute(f"ALTER TABLE {name} ADD COLUMN {line}")
	for uid, value in conn.execute("SELECT user_id, session_string FROM sessions"):
		if value and not value.startswith(vault.prefix):
			conn.execute("UPDATE sessions SET session_string = ? WHERE user_id = ?", (vault.encrypt(uid, value), uid))
	check(conn)
	if before != fingerprint(conn, original):
		raise ValueError("Migration changed existing records")

def backup(conn):
	folder = Path(config.DB_PATH).resolve().parent / 'backups'
	folder.mkdir(mode=0o700, exist_ok=True)
	fd, name = tempfile.mkstemp(prefix='before-', suffix='.sqlite', dir=folder)
	os.close(fd)
	with closing(sqlite3.connect(name)) as saved, closing(sqlite3.connect('')) as trial:
		with closing(sqlite3.connect(config.DB_PATH)) as source:
			source.backup(saved)
		saved.backup(trial)
		original = {name: columns(conn, name) for name in tables}
		if fingerprint(conn, original) != fingerprint(trial, original):
			raise ValueError("Backup verification failed")
		with trial:
			trial.execute("BEGIN")
			upgrade(trial)

def initialize(conn):
	vault.cipher()
	if needs_update(conn):
		if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
			backup(conn)
		upgrade(conn)
	else:
		check(conn)
	if not conn.execute("SELECT 1 FROM commands").fetchone():
		conn.execute("INSERT INTO commands DEFAULT VALUES")
	if config.OWNER_ID:
		conn.execute("INSERT OR IGNORE INTO users (user_id, username, is_approved) VALUES (?, 'owner', 1)", (config.OWNER_ID,))
		conn.execute("INSERT OR IGNORE INTO settings (user_id) VALUES (?)", (config.OWNER_ID,))
