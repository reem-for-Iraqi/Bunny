import json
import logging
from pathlib import Path

def resolve(value):
	path = Path(str(value).replace('\\', '/')).resolve()
	root = Path('data/media').resolve()
	if not path.is_relative_to(root):
		raise ValueError('Invalid media path')
	return path

def paths(content):
	# R11: مرور واحد على العناصر البسيطة وأجزاء الألبوم المتداخلة، مع رفض الأجزاء المشوّهة بأمان.
	for item in json.loads(content):
		yield from item_paths(item)


def item_paths(item):
	if not isinstance(item, dict):
		return
	if item.get('file_path'):
		yield resolve(item['file_path'])
	parts = item.get('parts')
	if isinstance(parts, (list, tuple)):
		for part in parts:
			yield from item_paths(part)

def drop_lists(conn, user_id, list_id=None):
	sql = "SELECT * FROM lists WHERE user_id = ?"
	rows = conn.execute(sql, (user_id,)).fetchall()
	files = set()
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
	if files:
		for content, in conn.execute("SELECT content FROM lists"):
			files.difference_update(paths(content))
	return files, notify

def cleanup(files, user_id):
	from managers import media_cache
	media_cache.discard_files(files)
	root = Path('data/media').resolve()
	for path in files:
		if path.is_relative_to(root / str(user_id)) and path.is_file():
			try:
				path.unlink()
			except OSError:
				logging.warning("Media cleanup failed for user %s", user_id)
