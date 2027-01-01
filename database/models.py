import json
import sqlite3
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

import config
from database import db, exclusions, media, vault
from utils.kinds import Row


async def get_user(user_id: int) -> Row:
	return await db.cached("SELECT * FROM users WHERE user_id = ?", (user_id,))

async def add_user(user_id: int, username: str | None = None) -> None:
	def add(conn: sqlite3.Connection) -> None:
		conn.execute(
			"INSERT INTO users (user_id, username, is_approved) VALUES (?, ?, 1) ON CONFLICT(user_id) DO UPDATE SET username = excluded.username, is_approved = 1, is_paused = 0",
			(user_id, username)
		)
		conn.execute("INSERT OR IGNORE INTO settings (user_id) VALUES (?)", (user_id,))
	await db.run(add)

async def remove_user(user_id: int, *, require_signed_out: bool = False) -> None:
	def remove(conn: sqlite3.Connection) -> set[Path]:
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

async def get_all_users() -> list[sqlite3.Row]:
	return await db.fetchall("SELECT * FROM users WHERE user_id != ? AND is_approved = 1", (config.OWNER_ID,))

async def allowed(user_id: int) -> bool:
	user = await get_user(user_id)
	return bool(user and user['is_approved'] and not user['is_paused'])

async def save_session(user_id: int, session_string: str) -> None:
	value = vault.encrypt(user_id, session_string)
	await db.execute("INSERT OR REPLACE INTO sessions (user_id, session_string) VALUES (?, ?)", (user_id, value))

async def get_session(user_id: int) -> str | None:
	row = await db.fetchone("SELECT session_string FROM sessions WHERE user_id = ? AND logout_pending = 0", (user_id,))
	return vault.decrypt(user_id, row[0]) if row else None

async def get_settings(user_id: int | None) -> Row:
	row = await db.cached("SELECT * FROM settings WHERE user_id = ?", (user_id,))
	return {'repeat_list': 0, **dict(row)} if row else None


# Optional extensions, added on first use. The portable archive validator still accepts older databases.
OPTIONAL = {
	'repeat_list': ('settings', 'repeat_list BOOLEAN NOT NULL DEFAULT 0'),
	'delete_user_keyword': ('commands', 'delete_user_keyword TEXT'),
}


def write_optional(conn: sqlite3.Connection, name: str, sql: str, values: tuple[Any, ...]) -> None:
	from database.migration import columns
	table, definition = OPTIONAL[name]
	if name not in columns(conn, table):
		conn.execute(f'ALTER TABLE {table} ADD COLUMN {definition}')
	conn.execute(sql, values)


async def update_settings(user_id: int, **kwargs: Any) -> None:
	if not kwargs:
		return
	set_clause = ", ".join([f"{k} = ?" for k in kwargs.keys()])
	values = list(kwargs.values())
	values.append(user_id)
	sql = f"UPDATE settings SET {set_clause} WHERE user_id = ?"
	if 'repeat_list' in kwargs:
		await db.run(lambda conn: write_optional(conn, 'repeat_list', sql, tuple(values)))
	else:
		await db.execute(sql, tuple(values))

async def get_lists(user_id: int, include_ready: bool = False) -> list[sqlite3.Row]:
	if include_ready:
		return await db.fetchall("SELECT * FROM lists WHERE is_ready = 1")
	return await db.fetchall("SELECT * FROM lists WHERE user_id = ? AND is_ready = 0", (user_id,))

class ListVersion:
	# Active cycles hold a token, never a global copy of list content.
	pass


_versions: WeakValueDictionary[Any, Any] = WeakValueDictionary()


def list_version(list_id: int | None) -> ListVersion:
	return _versions.setdefault(list_id, ListVersion())


async def get_list(list_id: int | None, user_id: int | None) -> Row:
	return await db.fetchone("SELECT * FROM lists WHERE list_id = ? AND (user_id = ? OR is_ready = 1)", (list_id, user_id))

async def add_list(user_id: int, name: str, content_list: list[Any], is_ready: int = False) -> None:
	content_str = json.dumps(content_list, ensure_ascii=False)
	ready_int = 1 if is_ready else 0
	await db.execute("INSERT INTO lists (user_id, name, content, is_ready) VALUES (?, ?, ?, ?)", (user_id, name, content_str, ready_int))

async def update_list(list_id: int, user_id: int, name: str, content_list: list[Any]) -> None:
	content_str = json.dumps(content_list, ensure_ascii=False)
	try:
		await db.execute("UPDATE lists SET name = ?, content = ? WHERE list_id = ? AND user_id = ?", (name, content_str, list_id, user_id))
	finally:
		_versions.pop(list_id, None)

async def replace_content(list_id: int, user_id: int, before: str, items: list[Any]) -> bool:
	"""البند 37: يحفظ العناصر إذا لم تتغير القائمة منذ عرضها، ويحذف الملفات التي لم تعد مستخدمة."""
	# دورة جارية تحمل نسختها من القائمة، فيبقى ملفها لها ويزيله تنظيف الإقلاع.
	busy = list_id in _versions
	files = await db.run(lambda conn: media.replace_content(conn, list_id, user_id, before, json.dumps(items, ensure_ascii=False)))
	if files is None:
		return False
	_versions.pop(list_id, None)
	if not busy:
		media.cleanup(files, user_id)
	return True

async def remove_list(list_id: int, user_id: int, with_name: bool = False) -> list[int] | tuple[str | None, tuple[int, ...]]:
	files, notify = await db.run(lambda conn: media.drop_lists(conn, user_id, list_id))
	_versions.pop(list_id, None)
	media.cleanup(files, user_id)
	name, recipients = next(iter(notify.items()), (None, ()))
	return (name, recipients) if with_name else list(recipients)

async def get_commands() -> Row:
	row = await db.cached("SELECT * FROM commands LIMIT 1")
	if not row:
		return None
	values = {k: row[k] for k in row.keys()}
	# البند 218: عمود اختياري. كلمته الافتراضية لا تأخذ كلمة خصصها المالك لأمر آخر.
	if 'delete_user_keyword' not in values and 'deluser' not in [str(word).strip().lower() for word in values.values()]:
		values['delete_user_keyword'] = 'deluser'
	return values

async def update_commands(**kwargs: Any) -> None:
	if not kwargs:
		return
	set_clause = ", ".join([f"{k} = ?" for k in kwargs.keys()])
	values = list(kwargs.values())
	sql = f"UPDATE commands SET {set_clause}"
	if 'delete_user_keyword' in kwargs:
		await db.run(lambda conn: write_optional(conn, 'delete_user_keyword', sql, tuple(values)))
	else:
		await db.execute(sql, tuple(values))

async def add_muted_user(db_user_id: int, chat_id: int, chat_name: str, target_user_id: int | None, target_user_name: str) -> None:
	await db.execute("""INSERT INTO muted_users (db_user_id, chat_id, chat_name, target_user_id, target_user_name)
		VALUES (?, ?, ?, ?, ?) ON CONFLICT(db_user_id, chat_id, target_user_id) DO NOTHING""",
		(db_user_id, chat_id, chat_name, target_user_id, target_user_name))

async def get_muted_users(db_user_id: int) -> list[sqlite3.Row]:
	return await db.fetchall("SELECT * FROM muted_users WHERE db_user_id = ?", (db_user_id,))


async def muted_chat_ids(db_user_id: int) -> list[int]:
	# البند 87: الفحص الدوري يمشي على المحادثات التي لها سجل كتم فقط.
	rows = await db.fetchall("SELECT DISTINCT chat_id FROM muted_users WHERE db_user_id = ?", (db_user_id,))
	return [row['chat_id'] for row in rows]


async def suspected_muted_chats(db_user_id: int) -> list[sqlite3.Row]:
	# R05: صفوف يُشتبه بإفسادها بالفحص القديم (معرّف موجب لمحادثة جماعية)، بلا محتوى حسّاس.
	return await db.fetchall("SELECT id, chat_id FROM muted_users WHERE db_user_id = ? AND chat_id > 0 "
		"AND COALESCE(chat_name, '') NOT IN ('', 'Private') ORDER BY id", (db_user_id,))


async def move_muted_chat(db_user_id: int, old_chat_id: int, new_chat_id: int) -> None:
	# البند 87: نقل سجلات الكتم عند ترقية المجموعة، مع منع التكرار عند إعادة وصول الحدث.
	def move(conn: sqlite3.Connection) -> None:
		conn.execute("UPDATE OR IGNORE muted_users SET chat_id = ? WHERE db_user_id = ? AND chat_id = ?",
			(new_chat_id, db_user_id, old_chat_id))
		conn.execute("DELETE FROM muted_users WHERE db_user_id = ? AND chat_id = ?", (db_user_id, old_chat_id))
	return await db.run(move)

async def remove_muted_user_by_id(db_user_id: int, mute_id: int) -> Any:
	def remove(conn: sqlite3.Connection) -> sqlite3.Row | None:
		args = mute_id, db_user_id
		row = conn.execute("SELECT chat_id, target_user_id FROM muted_users WHERE id = ? AND db_user_id = ?", args).fetchone()
		conn.execute("DELETE FROM muted_users WHERE id = ? AND db_user_id = ?", args)
		return row
	return await db.run(remove)

async def remove_muted_user_by_target(db_user_id: int, chat_id: int, target_user_id: int | None) -> None:
	await db.execute("DELETE FROM muted_users WHERE db_user_id = ? AND chat_id = ? AND target_user_id = ?", (db_user_id, chat_id, target_user_id))

async def clear_muted_users(db_user_id: int) -> None:
	await db.execute("DELETE FROM muted_users WHERE db_user_id = ?", (db_user_id,))

async def is_user_muted(db_user_id: int, chat_id: int, target_user_id: int) -> bool:
	row = await db.cached("SELECT id FROM muted_users WHERE db_user_id = ? AND chat_id = ? AND target_user_id = ?", (db_user_id, chat_id, target_user_id))
	return bool(row)

async def add_monitored_user(db_user_id: int, target_id: int, target_name: str) -> None:
	row = await db.fetchone("SELECT id FROM monitored_users WHERE db_user_id = ? AND target_id = ?", (db_user_id, target_id))
	if not row:
		await db.execute("INSERT INTO monitored_users (db_user_id, target_id, target_name) VALUES (?, ?, ?)", (db_user_id, target_id, target_name))

async def get_monitored_users(db_user_id: int) -> list[sqlite3.Row]:
	return await db.fetchall("SELECT * FROM monitored_users WHERE db_user_id = ?", (db_user_id,))

async def get_monitored_user(db_user_id: int, target_id: int) -> sqlite3.Row | None:
	return await db.cached("SELECT * FROM monitored_users WHERE db_user_id = ? AND target_id = ?", (db_user_id, target_id))

async def update_monitor_name(db_user_id: int, target_id: int, target_name: str) -> None:
	# البند 58: تحديث الاسم المحفوظ بعد الفحص الدوري الصامت.
	await db.execute("UPDATE monitored_users SET target_name = ? WHERE db_user_id = ? AND target_id = ?", (target_name, db_user_id, target_id))


async def all_monitored_users() -> list[sqlite3.Row]:
	return await db.fetchall("SELECT db_user_id, target_id, target_name FROM monitored_users")


async def update_monitor_status(db_user_id: int, target_id: int, is_paused: bool) -> None:
	await db.execute("UPDATE monitored_users SET is_paused = ? WHERE db_user_id = ? AND target_id = ?", (1 if is_paused else 0, db_user_id, target_id))

async def remove_monitored_user(db_user_id: int, target_id: int) -> None:
	await db.execute("DELETE FROM monitored_users WHERE db_user_id = ? AND target_id = ?", (db_user_id, target_id))

async def toggle_excluded_messages(chat_id: int, message_ids: list[int], group_id: int | None = None) -> tuple[bool, int]:
	return await exclusions.toggle(chat_id, list(dict.fromkeys(message_ids)), group_id)

