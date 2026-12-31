import json
from weakref import WeakValueDictionary
from database import db, vault, media, exclusions
import config

async def get_user(user_id):
	return await db.cached("SELECT * FROM users WHERE user_id = ?", (user_id,))

async def add_user(user_id, username=None):
	def add(conn):
		conn.execute(
			"INSERT INTO users (user_id, username, is_approved) VALUES (?, ?, 1) ON CONFLICT(user_id) DO UPDATE SET username = excluded.username, is_approved = 1, is_paused = 0",
			(user_id, username)
		)
		conn.execute("INSERT OR IGNORE INTO settings (user_id) VALUES (?)", (user_id,))
	await db.run(add)

async def remove_user(user_id, *, require_signed_out=False):
	def remove(conn):
		if require_signed_out and conn.execute("SELECT 1 FROM sessions WHERE user_id=?", (user_id,)).fetchone():
			raise RuntimeError('Session still present')
		files, _ = media.drop_lists(conn, user_id)
		for table in ('muted_users', 'monitored_users'):
			conn.execute(f"DELETE FROM {table} WHERE db_user_id = ?", (user_id,))
		for table in ('sessions', 'settings', 'users'):
			conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
		return files
	from utils import localization
	files = await db.run(remove)
	localization.remember(user_id, "ar")
	media.cleanup(files, user_id)

async def get_all_users():
	return await db.fetchall("SELECT * FROM users WHERE user_id != ? AND is_approved = 1", (config.OWNER_ID,))

async def allowed(user_id):
	user = await get_user(user_id)
	return bool(user and user['is_approved'] and not user['is_paused'])

async def save_session(user_id, session_string):
	value = vault.encrypt(user_id, session_string)
	await db.execute("INSERT OR REPLACE INTO sessions (user_id, session_string) VALUES (?, ?)", (user_id, value))

async def get_session(user_id):
	row = await db.fetchone("SELECT session_string FROM sessions WHERE user_id = ? AND logout_pending = 0", (user_id,))
	return vault.decrypt(user_id, row[0]) if row else None

async def get_settings(user_id):
	row = await db.cached("SELECT * FROM settings WHERE user_id = ?", (user_id,))
	return {'repeat_list': 0, **dict(row)} if row else None


def write_repeat_settings(conn, sql, values):
	# Optional extension. The portable archive validator still accepts pre-toggle settings.
	from database.migration import columns
	if 'repeat_list' not in columns(conn, 'settings'):
		conn.execute('ALTER TABLE settings ADD COLUMN repeat_list BOOLEAN NOT NULL DEFAULT 0')
	conn.execute(sql, values)


async def update_settings(user_id, **kwargs):
	if not kwargs:
		return
	set_clause = ", ".join([f"{k} = ?" for k in kwargs.keys()])
	values = list(kwargs.values())
	values.append(user_id)
	sql = f"UPDATE settings SET {set_clause} WHERE user_id = ?"
	if 'repeat_list' in kwargs:
		await db.run(lambda conn: write_repeat_settings(conn, sql, tuple(values)))
	else:
		await db.execute(sql, tuple(values))

async def get_lists(user_id, include_ready=False):
	if include_ready:
		return await db.fetchall("SELECT * FROM lists WHERE is_ready = 1")
	return await db.fetchall("SELECT * FROM lists WHERE user_id = ? AND is_ready = 0", (user_id,))

class ListVersion:
	# Active cycles hold a token, never a global copy of list content.
	pass


_versions = WeakValueDictionary()


def list_version(list_id):
	return _versions.setdefault(list_id, ListVersion())


async def get_list(list_id, user_id):
	return await db.fetchone("SELECT * FROM lists WHERE list_id = ? AND (user_id = ? OR is_ready = 1)", (list_id, user_id))

async def add_list(user_id, name, content_list, is_ready=False):
	content_str = json.dumps(content_list, ensure_ascii=False)
	ready_int = 1 if is_ready else 0
	await db.execute("INSERT INTO lists (user_id, name, content, is_ready) VALUES (?, ?, ?, ?)", (user_id, name, content_str, ready_int))

async def update_list(list_id, user_id, name, content_list):
	content_str = json.dumps(content_list, ensure_ascii=False)
	try:
		await db.execute("UPDATE lists SET name = ?, content = ? WHERE list_id = ? AND user_id = ?", (name, content_str, list_id, user_id))
	finally:
		_versions.pop(list_id, None)

async def remove_list(list_id, user_id, with_name=False):
	files, notify = await db.run(lambda conn: media.drop_lists(conn, user_id, list_id))
	_versions.pop(list_id, None)
	media.cleanup(files, user_id)
	name, recipients = next(iter(notify.items()), (None, ()))
	return (name, recipients) if with_name else list(recipients)

async def get_commands():
	row = await db.cached("SELECT * FROM commands LIMIT 1")
	if not row: return None
	return {k: row[k] for k in row.keys()}

async def update_commands(**kwargs):
	if not kwargs:
		return
	set_clause = ", ".join([f"{k} = ?" for k in kwargs.keys()])
	values = list(kwargs.values())
	await db.execute(f"UPDATE commands SET {set_clause}", tuple(values))

async def add_muted_user(db_user_id, chat_id, chat_name, target_user_id, target_user_name):
	await db.execute("""INSERT INTO muted_users (db_user_id, chat_id, chat_name, target_user_id, target_user_name)
		VALUES (?, ?, ?, ?, ?) ON CONFLICT(db_user_id, chat_id, target_user_id) DO NOTHING""",
		(db_user_id, chat_id, chat_name, target_user_id, target_user_name))

async def get_muted_users(db_user_id):
	return await db.fetchall("SELECT * FROM muted_users WHERE db_user_id = ?", (db_user_id,))


async def muted_chat_ids(db_user_id):
	# البند 87: الفحص الدوري يمشي على المحادثات التي لها سجل كتم فقط.
	rows = await db.fetchall("SELECT DISTINCT chat_id FROM muted_users WHERE db_user_id = ?", (db_user_id,))
	return [row['chat_id'] for row in rows]


async def suspected_muted_chats(db_user_id):
	# R05: صفوف يُشتبه بإفسادها بالفحص القديم (معرّف موجب لمحادثة جماعية)، بلا محتوى حسّاس.
	return await db.fetchall("SELECT id, chat_id FROM muted_users WHERE db_user_id = ? AND chat_id > 0 "
		"AND COALESCE(chat_name, '') NOT IN ('', 'Private') ORDER BY id", (db_user_id,))


async def move_muted_chat(db_user_id, old_chat_id, new_chat_id):
	# البند 87: نقل سجلات الكتم عند ترقية المجموعة، مع منع التكرار عند إعادة وصول الحدث.
	def move(conn):
		conn.execute("UPDATE OR IGNORE muted_users SET chat_id = ? WHERE db_user_id = ? AND chat_id = ?",
			(new_chat_id, db_user_id, old_chat_id))
		conn.execute("DELETE FROM muted_users WHERE db_user_id = ? AND chat_id = ?", (db_user_id, old_chat_id))
	return await db.run(move)

async def remove_muted_user_by_id(db_user_id, mute_id):
	def remove(conn):
		args = mute_id, db_user_id
		row = conn.execute("SELECT chat_id, target_user_id FROM muted_users WHERE id = ? AND db_user_id = ?", args).fetchone()
		conn.execute("DELETE FROM muted_users WHERE id = ? AND db_user_id = ?", args)
		return row
	return await db.run(remove)

async def remove_muted_user_by_target(db_user_id, chat_id, target_user_id):
	await db.execute("DELETE FROM muted_users WHERE db_user_id = ? AND chat_id = ? AND target_user_id = ?", (db_user_id, chat_id, target_user_id))

async def clear_muted_users(db_user_id):
	await db.execute("DELETE FROM muted_users WHERE db_user_id = ?", (db_user_id,))

async def is_user_muted(db_user_id, chat_id, target_user_id):
	row = await db.cached("SELECT id FROM muted_users WHERE db_user_id = ? AND chat_id = ? AND target_user_id = ?", (db_user_id, chat_id, target_user_id))
	return bool(row)

async def add_monitored_user(db_user_id, target_id, target_name):
	row = await db.fetchone("SELECT id FROM monitored_users WHERE db_user_id = ? AND target_id = ?", (db_user_id, target_id))
	if not row:
		await db.execute("INSERT INTO monitored_users (db_user_id, target_id, target_name) VALUES (?, ?, ?)", (db_user_id, target_id, target_name))

async def get_monitored_users(db_user_id):
	return await db.fetchall("SELECT * FROM monitored_users WHERE db_user_id = ?", (db_user_id,))

async def get_monitored_user(db_user_id, target_id):
	return await db.cached("SELECT * FROM monitored_users WHERE db_user_id = ? AND target_id = ?", (db_user_id, target_id))

async def update_monitor_name(db_user_id, target_id, target_name):
	# البند 58: تحديث الاسم المحفوظ بعد الفحص الدوري الصامت.
	await db.execute("UPDATE monitored_users SET target_name = ? WHERE db_user_id = ? AND target_id = ?", (target_name, db_user_id, target_id))


async def all_monitored_users():
	return await db.fetchall("SELECT db_user_id, target_id, target_name FROM monitored_users")


async def update_monitor_status(db_user_id, target_id, is_paused):
	await db.execute("UPDATE monitored_users SET is_paused = ? WHERE db_user_id = ? AND target_id = ?", (1 if is_paused else 0, db_user_id, target_id))

async def remove_monitored_user(db_user_id, target_id):
	await db.execute("DELETE FROM monitored_users WHERE db_user_id = ? AND target_id = ?", (db_user_id, target_id))

async def toggle_excluded_messages(chat_id, message_ids, group_id=None):
	return await exclusions.toggle(chat_id, list(dict.fromkeys(message_ids)), group_id)

