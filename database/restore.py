import json
import logging
import os
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing, ExitStack
from pathlib import Path
from database import archive, media, migration, snapshots
import config

def marker_path():
	# البند 141: علامة نية قبل تثبيت الملفات، تُفحص عند الإقلاع.
	return Path(config.DB_PATH).resolve().parent / 'restore.intent'


def write_marker(phase, digest=None, mode=None):
	# R09: العلامة تحمل هوية العملية (بصمة الأرشيف والوضع) لا المرحلة وحدها.
	path = marker_path()
	path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
	payload = {'phase': phase, 'stamp': time.time()}
	if digest is not None:
		payload['digest'] = digest
	if mode is not None:
		payload['mode'] = mode
	snapshots.atomic(path, json.dumps(payload).encode())


def clear_marker():
	try:
		marker_path().unlink(missing_ok=True)
	except OSError:
		pass


def reconcile():
	"""R09: تُسوّى العلامة بالحالة الفعلية لا بالمرحلة: تكتمل إذا كانت القاعدة سليمة، وإلا تُحفظ وتُمنع الإقلاعة."""
	value = read_marker()
	if value is None:
		return 'none'
	dest = Path(config.DB_PATH).resolve()
	if not dest.is_file():
		return 'blocked'
	try:
		with closing(sqlite3.connect(dest)) as conn:
			migration.check(conn)
	except Exception as exc:
		logging.error('Restore reconciliation blocked: %s', type(exc).__name__)
		return 'blocked'
	clear_marker()
	return 'finished'


def read_marker():
	try:
		return json.loads(marker_path().read_text())
	except FileNotFoundError:
		return None
	except (OSError, ValueError):
		return {}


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
			write_marker('files', digest, 'recovery')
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
			write_marker('files', digest, 'merge')
			try:
				install_files(stage, files, rollback)
				source.backup(current)
				rollback.pop_all()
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
