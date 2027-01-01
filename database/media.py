import json
import logging
import sqlite3
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any


def resolve(value: str) -> Path:
	path = Path(str(value).replace('\\', '/')).resolve()
	root = Path('data/media').resolve()
	if not path.is_relative_to(root):
		raise ValueError('Invalid media path')
	return path

def paths(content: str) -> Iterator[Any]:
	# R11: مرور واحد على العناصر البسيطة وأجزاء الألبوم المتداخلة، مع رفض الأجزاء المشوّهة بأمان.
	for item in json.loads(content):
		yield from item_paths(item)


def item_paths(item: dict[str, Any] | str) -> Iterator[Any]:
	if not isinstance(item, dict):
		return
	if item.get('file_path'):
		yield resolve(item['file_path'])
	parts = item.get('parts')
	if isinstance(parts, (list, tuple)):
		for part in parts:
			yield from item_paths(part)

def unused(conn: sqlite3.Connection, files: set[Path]) -> set[Path]:
	"""الملفات التي لا تشير إليها أي قائمة باقية."""
	if files:
		for content, in conn.execute("SELECT content FROM lists"):
			files.difference_update(paths(content))
	return files


def replace_content(conn: sqlite3.Connection, list_id: int, user_id: int, before: str, after: str) -> set[Path] | None:
	changed = conn.execute('UPDATE lists SET content = ? WHERE list_id = ? AND user_id = ? AND content = ?', (after, list_id, user_id, before)).rowcount
	return unused(conn, set(paths(before))) if changed else None


def drop_lists(conn: sqlite3.Connection, user_id: int, list_id: int | None = None) -> tuple[set[Path], dict[str, tuple[Any, ...]]]:
	sql = "SELECT * FROM lists WHERE user_id = ?"
	rows = conn.execute(sql, (user_id,)).fetchall()
	files: set[Any] = set()
	notify = {}
	for row in rows:
		key = row['list_id']
		if list_id is not None and key != list_id:
			continue
		if row['is_ready']:
			notify[row['name']] = tuple(r[0] for r in conn.execute(
				"SELECT s.user_id FROM settings s JOIN users u ON s.user_id=u.user_id WHERE s.active_list_id=? AND u.is_approved=1", (key,)
			))
		files.update(paths(row['content']))
		conn.execute("UPDATE settings SET active_list_id = NULL WHERE active_list_id = ?", (key,))
		conn.execute("DELETE FROM lists WHERE list_id = ?", (key,))
	return unused(conn, files), notify

ORPHAN_AGE = 24 * 3600

def sweep(connect: Callable[..., Any], pending_restore: Callable[..., Any]) -> int:
	"""البند 178: حذف ملفات لا تشير إليها أي قائمة. أي قراءة غير مكتملة تمنع الحذف كله."""
	from contextlib import closing
	if pending_restore():
		return 0
	root = Path('data/media').resolve()
	if not root.is_dir():
		return 0
	with closing(connect()) as conn:
		used = {path for content, in conn.execute("SELECT content FROM lists") for path in paths(content)}
	limit = time.time() - ORPHAN_AGE
	removed = 0
	for folder in root.iterdir():
		if not folder.name.isdigit() or folder.is_symlink() or not folder.is_dir():
			continue
		for path in folder.iterdir():
			if path.is_symlink() or not path.is_file() or path in used or path.stat().st_mtime > limit:
				continue
			path.unlink()
			removed += 1
	return removed

def cleanup(files: Any, user_id: int) -> None:
	from managers import media_cache
	media_cache.discard_files(files)
	root = Path('data/media').resolve()
	for path in files:
		if path.is_relative_to(root / str(user_id)) and path.is_file():
			try:
				path.unlink()
			except OSError:
				logging.warning("Media cleanup failed for user %s", user_id)
