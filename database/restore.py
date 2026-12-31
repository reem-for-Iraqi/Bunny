import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
import uuid
from contextlib import closing, ExitStack
from pathlib import Path
from database import archive, media, migration, snapshots
import config

SAFE = re.compile(r"^media/[0-9]+/[A-Za-z0-9._-]+$")


def marker_path():
	# R09: السجل الدائم لعملية الاستعادة، لا المرحلة وحدها.
	return Path(config.DB_PATH).resolve().parent / "restore.pending"


def legacy_path():
	# R09: علامة النسخة القديمة تُقرأ بتحفّظ ولا تُمحى كدليل نجاح.
	return Path(config.DB_PATH).resolve().parent / "restore.intent"


def file_kinds(stage, files):
	# R09: تمييز الملف القائم المطابق والبديل الفارغ والملف الجديد قبل أي تغيير.
	manifest = []
	for name, target in files.items():
		if not target.exists():
			manifest.append({"name": name, "kind": "new"})
		elif target.is_file() and target.stat().st_size == 0:
			manifest.append({"name": name, "kind": "placeholder"})
		elif archive.digest(target) == archive.digest(stage / name):
			manifest.append({"name": name, "kind": "identical"})
		else:
			raise ValueError("Media conflict")
	return manifest


def write_marker(phase, digest=None, mode=None, *, before=None, after=None, files=None):
	# R09: هوية العملية وبصمة الأرشيف والوضع والهوية قبل/بعد وبيان محدود للملفات المتأثرة، بلا أسرار ولا محتوى قاعدة.
	path = marker_path()
	path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
	payload = {"id": uuid.uuid4().hex, "phase": phase, "stamp": time.time()}
	if digest is not None:
		payload["digest"] = digest
	if mode is not None:
		payload["mode"] = mode
	if before is not None:
		payload["before"] = before
	if after is not None:
		payload["after"] = after
	if files is not None:
		payload["files"] = list(files)
	snapshots.atomic(path, json.dumps(payload).encode())


def clear_marker():
	for path in (marker_path(), legacy_path()):
		try:
			path.unlink(missing_ok=True)
		except OSError:
			pass


def rollback_files(manifest):
	# R09: تُزال الملفات التي ثبت أن العملية أنشأتها وحدها، وبأسماء مُتحقَّقة من السجل.
	root = Path("data/media").resolve()
	for entry in manifest or ():
		name = entry.get("name") if isinstance(entry, dict) else None
		if entry.get("kind") != "new" or not isinstance(name, str) or not SAFE.match(name):
			continue
		target = root / name.split("media/", 1)[1]
		try:
			target.unlink(missing_ok=True)
		except OSError as exc:
			logging.warning("Rollback cleanup failed: %s", type(exc).__name__)


def reconcile():
	"""R09: تُسوّى الحالة الفعلية بالهوية المسجّلة لا بالمرحلة؛ وإن غابت الهوية تُحفظ الأدلة وتُمنع الإقلاعة."""
	value = read_marker()
	if value is None:
		return "none"
	if not isinstance(value, dict) or not value.get("id"):
		# R09: سجل تالف أو علامة قديمة بلا هوية لا تُحكم بالمرحلة، وتبقى دليلاً.
		return "blocked"
	dest = Path(config.DB_PATH).resolve()
	current = archive.digest(dest) if dest.is_file() else None
	if value.get("after") and current == value["after"]:
		clear_marker()
		return "finished"
	if value.get("before") and current == value["before"]:
		rollback_files(value.get("files"))
		clear_marker()
		return "rolled_back"
	if current is None:
		return "blocked"
	try:
		with closing(sqlite3.connect(dest)) as conn:
			migration.check(conn)
	except Exception as exc:
		logging.error("Restore reconciliation blocked: %s", type(exc).__name__)
		return "blocked"
	if value.get("before") or value.get("after"):
		# هوية مسجّلة ولا تطابق الحالة: لا يُحكم بالمرحلة، ويبقى الدليل.
		return "blocked"
	clear_marker()
	return "finished"


def read_marker():
	for path in (marker_path(), legacy_path()):
		try:
			return json.loads(path.read_text())
		except FileNotFoundError:
			continue
		except (OSError, ValueError):
			return {}
	return None


def prepare_target(target, staged, rollback):
	if not target.exists():
		return
	if target.is_file() and target.stat().st_size == 0:
		# Only an empty placeholder can be replaced. Restore it on rollback.
		target.unlink()
		rollback.callback(target.touch, exist_ok=True)
	elif archive.digest(target) != archive.digest(staged):
		raise ValueError('Media conflict')

def install_files(stage, files, rollback):
	for name, target in files.items():
		prepare_target(target, stage / name, rollback)
	for name, target in files.items():
		if target.exists():
			continue
		target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
		with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
			temp = Path(out.name)
			try:
				with (stage / name).open('rb') as src:
					shutil.copyfileobj(src, out)
				out.flush()
				os.fsync(out.fileno())
				os.link(temp, target)
				rollback.callback(target.unlink,missing_ok=True)
			finally:
				out.close()
				temp.unlink(missing_ok=True)

def preserve_access(source, current):
	source.row_factory = sqlite3.Row
	migration.ensure_permissions(source)
	source.execute('DELETE FROM restricted_features')
	source.executemany('INSERT INTO restricted_features VALUES (?)',
		current.execute('SELECT feature FROM restricted_features'))
	source.execute('DELETE FROM sessions')
	for uid, in source.execute('SELECT user_id FROM users').fetchall():
		row = current.execute('SELECT is_approved,is_paused FROM users WHERE user_id=?',(uid,)).fetchone()
		if not row:
			media.drop_lists(source,uid)
			for table in ('muted_users','monitored_users'):
				source.execute(f'DELETE FROM {table} WHERE db_user_id=?',(uid,))
			for table in ('settings','users'):
				source.execute(f'DELETE FROM {table} WHERE user_id=?',(uid,))
			continue
		source.execute('UPDATE users SET is_approved=?,is_paused=? WHERE user_id=?',(*row,uid))
		if current.execute('SELECT 1 FROM settings WHERE user_id=? AND is_active=0',(uid,)).fetchone():
			source.execute('UPDATE settings SET is_active=0 WHERE user_id=?',(uid,))
	for uid, name, approved, paused in current.execute('SELECT user_id,username,is_approved,is_paused FROM users'):
		if not source.execute('SELECT 1 FROM users WHERE user_id=?',(uid,)).fetchone():
			source.execute('INSERT INTO users(user_id,username,is_approved,is_paused) VALUES(?,?,?,?)',(uid,name,approved,paused))
			source.execute('INSERT INTO settings(user_id,is_active) VALUES(?,0)',(uid,))
	source.executemany('INSERT INTO sessions(user_id,session_string,logout_pending) VALUES(?,?,?)',
		current.execute('SELECT user_id,session_string,logout_pending FROM sessions'))
	source.commit()

def apply(path, digest, recovery=False):
	if archive.digest(path) != digest:
		raise ValueError('Backup changed')
	dest = Path(config.DB_PATH).resolve()
	with tempfile.TemporaryDirectory(dir=dest.parent) as folder, closing(sqlite3.connect(':memory:')) as source, ExitStack() as rollback:
		stage = Path(folder)
		data, files, _ = archive.verify(path, stage)
		source.deserialize(data)
		if recovery:
			if any(os.path.lexists(str(dest)+suffix) for suffix in ('','-wal','-shm','-journal')):
				raise ValueError('Recovery needs a clean destination')
			# R09: هوية بعد موثّقة قبل التغيير، وبلا هوية قبل لأن الوجهة نظيفة.
			import hashlib
			write_marker('files', digest, 'recovery', after=hashlib.sha256(data).hexdigest(), files=file_kinds(stage, files))
			try:
				install_files(stage, files, rollback)
				try:
					snapshots.atomic(dest, data, exclusive=True)
				finally:
					if dest.exists():
						rollback.pop_all()
			except BaseException:
				# R09: لا يُمحى الدليل عند الفشل؛ تُترك العلامة حتى تُسوّى الحالة عند الإقلاع.
				raise
			clear_marker()
			return
		with closing(sqlite3.connect(dest)) as current:
			migration.check(current)
			snapshots.save(snapshots.folder(), snapshots.serialize(current), time.time_ns())
			preserve_access(source, current)
			migration.ensure_mutes(source)
			source.commit()
			current_files = archive.validate(source)
			files = {n:p for n,p in files.items() if n in current_files}
			before = archive.digest(dest)
			manifest = file_kinds(stage, files)
			write_marker('files', digest, 'merge', before=before, files=manifest)
			try:
				install_files(stage, files, rollback)
				source.backup(current)
				rollback.pop_all()
				# R09: تُسجَّل هوية ما بعد الدمج قبل محو السجل، فتُطابق عند الإقلاع التالي.
				write_marker('committed', digest, 'merge', before=before, after=archive.digest(dest), files=manifest)
			except BaseException:
				# R09: التراجع يجري عند الخروج؛ العلامة تبقى دليلاً حتى التحقق من الحالة.
				raise
			clear_marker()
		try:
			snapshots.prune()
		except Exception as exc:
			logging.warning('Restore committed, snapshot cleanup failed: %s', type(exc).__name__)
			return False
		return True
