import hashlib
import sqlite3
from contextlib import closing
import config
from database import vault, snapshots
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
			conn.execute("UPDATE sessions SET session_string = ? WHERE user_id = ?", (vault.encrypt(uid, vault.decrypt(uid, value)), uid))
	check(conn)
	if before != fingerprint(conn, original):
		raise ValueError("Migration changed existing records")

def backup(conn):
	with closing(sqlite3.connect(':memory:')) as trial:
		trial.deserialize(snapshots.before_upgrade())
		original = {name: columns(conn, name) for name in tables}
		if fingerprint(conn, original) != fingerprint(trial, original):
			raise ValueError("Backup verification failed")
		with trial:
			trial.execute("BEGIN")
			upgrade(trial)
			ensure_mutes(trial)

def ensure_permissions(conn):
	# Optional table so backups created before permissions remain readable.
	conn.execute('CREATE TABLE IF NOT EXISTS restricted_features (feature TEXT PRIMARY KEY NOT NULL)')

def ensure_mutes(conn):
	conn.execute('''DELETE FROM muted_users WHERE id NOT IN
		(SELECT MIN(id) FROM muted_users GROUP BY db_user_id, chat_id, target_user_id)''')
	conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS unique_mute ON muted_users(db_user_id,chat_id,target_user_id)')

def migrate_tables(conn):
	update = needs_update(conn)
	existing = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone()
	indexed = conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='unique_mute'").fetchone()
	if existing and (update or not indexed):
		backup(conn)
	if update:
		upgrade(conn)
	else:
		check(conn)
	if update or not indexed:
		ensure_mutes(conn)

def initialize(conn):
	vault.cipher()
	if columns(conn,'sessions'):
		check(conn)
	snapshots.protect_old()
	migrate_tables(conn)
	ensure_permissions(conn)
	conn.execute("""CREATE TABLE IF NOT EXISTS guide_overrides (
		language TEXT NOT NULL, page TEXT NOT NULL, body TEXT NOT NULL,
		PRIMARY KEY(language, page))""")
	if not conn.execute("SELECT 1 FROM commands").fetchone():
		conn.execute("INSERT INTO commands DEFAULT VALUES")
	if config.OWNER_ID:
		conn.execute("INSERT OR IGNORE INTO users (user_id, username, is_approved) VALUES (?, 'owner', 1)", (config.OWNER_ID,))
		conn.execute("INSERT OR IGNORE INTO settings (user_id) VALUES (?)", (config.OWNER_ID,))
