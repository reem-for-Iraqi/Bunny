import hashlib
import json
import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import config
from database import legacy, snapshots, vault
from database.schema import definitions, tables


def columns(conn: sqlite3.Connection, table: str) -> list[str]:
	return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]

def needs_update(conn: sqlite3.Connection) -> bool:
	for name, body in tables.items():
		current = columns(conn, name)
		if any(key not in current for key, _ in definitions(body)):
			return True
	return any(value and not value.startswith(vault.prefix) for value, in conn.execute("SELECT session_string FROM sessions"))

def check(conn: sqlite3.Connection) -> None:
	if conn.execute("PRAGMA integrity_check").fetchone()[0] != 'ok':
		raise ValueError("SQLite integrity check failed")
	for uid, value in conn.execute("SELECT user_id, session_string FROM sessions"):
		vault.decrypt(uid, value)

def fingerprint(conn: sqlite3.Connection, original: dict[str, list[str]]) -> bytes:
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

def upgrade(conn: sqlite3.Connection) -> None:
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

def backup(conn: sqlite3.Connection) -> None:
	with closing(sqlite3.connect(':memory:')) as trial:
		trial.deserialize(snapshots.before_upgrade())
		original = {name: columns(conn, name) for name in tables}
		if fingerprint(conn, original) != fingerprint(trial, original):
			raise ValueError("Backup verification failed")
		with trial:
			trial.execute("BEGIN")
			old = marked_text(trial)
			upgrade(trial)
			ensure_mutes(trial)
			if old:
				legacy.convert_lists(trial)

def ensure_permissions(conn: sqlite3.Connection) -> None:
	# Optional table so backups created before permissions remain readable.
	conn.execute('CREATE TABLE IF NOT EXISTS restricted_features (feature TEXT PRIMARY KEY NOT NULL)')

def ensure_mutes(conn: sqlite3.Connection) -> None:
	# البند 7: صفوف الكتم والمراقبة التي لا يقابل db_user_id فيها صفاً في users تُستبعد من القاعدة الجديدة فقط،
	# بعد أن يتحقق backup() من نسخة الرجوع. لا تُمس القاعدة الأصلية ولا يُنشأ ملف عزل.
	conn.execute('DELETE FROM muted_users WHERE db_user_id NOT IN (SELECT user_id FROM users)')
	conn.execute('DELETE FROM monitored_users WHERE db_user_id NOT IN (SELECT user_id FROM users)')
	conn.execute('''DELETE FROM muted_users WHERE id NOT IN
		(SELECT MIN(id) FROM muted_users GROUP BY db_user_id, chat_id, target_user_id)''')
	conn.execute('''DELETE FROM monitored_users WHERE id NOT IN
		(SELECT MIN(id) FROM monitored_users GROUP BY db_user_id, target_id)''')
	ensure_indexes(conn)


def ensure_indexes(conn: sqlite3.Connection) -> None:
	conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS unique_mute ON muted_users(db_user_id,chat_id,target_user_id)')
	conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS unique_monitor ON monitored_users(db_user_id,target_id)')
	# البند 138: فهرس القوائم الخاصة منفصل عن فهرس المراقبة، وأُضيف بعد قياس خطة الاستعلام.
	conn.execute('CREATE INDEX IF NOT EXISTS lists_owner ON lists(user_id,is_ready)')

def counts(conn: sqlite3.Connection) -> dict[str, Any]:
	# البند 11: أعداد للمقارنة المحلية فقط، بلا أسرار.
	def total(table: str) -> int | None:
		try:
			return conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
		except sqlite3.Error:
			return None
	items: Any = 0
	missing = 0
	from database.media import paths
	try:
		for (content,) in conn.execute('SELECT content FROM lists'):
			try:
				items += len(json.loads(content or '[]'))
				missing += sum(not path.is_file() or not path.stat().st_size for path in paths(content))
			except (TypeError, ValueError, OSError):
				missing += 1
	except sqlite3.Error:
		items = None
	media: int | None = 0
	folder = Path(config.DB_PATH).resolve().parent.parent / 'data' / 'media'
	if folder.is_dir():
		media = sum(1 for path in folder.rglob('*') if path.is_file())
	else:
		media = None
	decrypted: Any = 0
	failed: Any = 0
	try:
		for uid, value in conn.execute('SELECT user_id, session_string FROM sessions'):
			try:
				vault.decrypt(uid, value)
				decrypted += 1
			except Exception:
				failed += 1
	except sqlite3.Error:
		decrypted = failed = None
	return {'sessions': total('sessions'), 'lists': total('lists'), 'items': items,
		'media': media, 'missing': missing, 'decrypted': decrypted, 'failed': failed}

def report(before: dict[str, Any] | None, after: dict[str, Any]) -> None:
	path = Path(config.DB_PATH).resolve().parent / '.upgrade-report.json'
	value = {'before': before, 'after': after}
	try:
		path.write_text(json.dumps(value), encoding='utf-8')
	except OSError:
		logging.error('تعذّر حفظ تقرير الترقية')

def clear_active_lists(conn: sqlite3.Connection) -> None:
	# البند 9: إفراغ حقل القائمة النشطة وحده عند ثبوت غياب القائمة، وتسجيل العدد محلياً.
	cleared = conn.execute('''UPDATE settings SET active_list_id = NULL
		WHERE active_list_id IS NOT NULL AND active_list_id NOT IN (SELECT list_id FROM lists)''').rowcount
	if cleared:
		logging.info('Active list references cleared: %s', cleared)

def marked_text(conn: sqlite3.Connection) -> bool:
	"""قاعدة الكود القديم وحدها بلا عمود اللغة، ونصوص قوائمها تحمل علامات التنسيق."""
	return bool(columns(conn, 'lists')) and 'language' not in columns(conn, 'settings')

def migrate_tables(conn: sqlite3.Connection) -> None:
	update = needs_update(conn)
	old = marked_text(conn)
	existing = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone()
	# R10: كل فهرس مطلوب يُفحص وحده، فوجود الفهرين الفريدين لا يعني وجود lists_owner.
	present = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
	unique = {'unique_mute', 'unique_monitor'} <= present
	missing = [name for name in ('unique_mute', 'unique_monitor', 'lists_owner') if name not in present]
	indexed = not missing
	if existing and (update or not indexed):
		backup(conn)
	if update:
		before = counts(conn) if existing else None
		upgrade(conn)
		if existing:
			report(before, counts(conn))
	else:
		check(conn)
	if update or not unique:
		ensure_mutes(conn)
		clear_active_lists(conn)
		if old:
			legacy.convert_lists(conn)
	elif missing:
		# R10: ترقية فهرس فقط لا تُعيد التنظيف المدمّر.
		ensure_indexes(conn)

def initialize(conn: sqlite3.Connection) -> None:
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
