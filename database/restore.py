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

def install_files(stage, files, rollback):
	for name, target in files.items():
		if target.exists() and archive.digest(target) != archive.digest(stage / name):
			raise ValueError('Media conflict')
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
			install_files(stage, files, rollback)
			try:
				snapshots.atomic(dest, data, exclusive=True)
			finally:
				if dest.exists():
					rollback.pop_all()
			return
		with closing(sqlite3.connect(dest)) as current:
			migration.check(current)
			snapshots.save(snapshots.folder(), snapshots.serialize(current), time.time_ns())
			preserve_access(source, current)
			files = archive.validate(source)
			install_files(stage, files, rollback)
			source.backup(current)
			rollback.pop_all()
		try:
			snapshots.prune()
		except Exception as exc:
			logging.warning('Restore committed, snapshot cleanup failed: %s', type(exc).__name__)
			return False
		return True
