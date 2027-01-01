import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
import uuid
from collections.abc import Iterable
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any

import config
from database import archive, media, migration, snapshots

SAFE = re.compile(r"^media/[0-9]+/[A-Za-z0-9._-]+$")


def marker_path() -> Path:
	# R09: السجل الدائم لعملية الاستعادة، لا المرحلة وحدها.
	return Path(config.DB_PATH).resolve().parent / "restore.pending"


def legacy_path() -> Path:
	# R09: علامة النسخة القديمة تُقرأ بتحفّظ ولا تُمحى كدليل نجاح.
	return Path(config.DB_PATH).resolve().parent / "restore.intent"


def file_kinds(stage: Path, files: dict[str, Path]) -> list[dict[str, str]]:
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
	for entry in manifest:
		entry['sha256'] = archive.digest(stage / entry['name'])
	return manifest


def write_marker(phase: str, digest: str | None = None, mode: str | None = None, *, before: str | None = None, after: str | None = None, files: list[dict[str, str]] | None = None, missing: Iterable[str] = ()) -> None:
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
		# البند 206: النسخة الجزئية تسمي وسائطها الناقصة، فتُقبل هي وحدها عند المطابقة.
		payload["missing"] = sorted(missing)
	snapshots.atomic(path, json.dumps(payload).encode())


def identity(conn: sqlite3.Connection) -> str:
	# Stable across SQLite backup, page layout changes and WAL checkpoints.
	h = hashlib.sha256()
	for line in conn.iterdump():
		h.update(line.encode() + b'\0')
	return h.hexdigest()


def manifest_entry(entry: dict[str, str]) -> Path:
	name = entry['name']
	if not SAFE.fullmatch(name) or entry['kind'] not in ('new', 'placeholder', 'identical'):
		raise ValueError('Invalid restore entry')
	root = Path('data/media').resolve()
	target = root / name[6:]
	if target.resolve() != target or target.is_symlink() or not re.fullmatch('[a-f0-9]{64}', entry['sha256']):
		raise ValueError('Invalid restore path or digest')
	return target


def settle_files(entries: list[dict[str, str]], committed: bool) -> None:
	# Validate the entire manifest before mutating any file.
	actions = []
	for entry in entries:
		target = manifest_entry(entry)
		kind = entry['kind']
		present = target.exists()
		if committed or kind == 'identical':
			if not present or archive.digest(target) != entry['sha256']:
				raise ValueError('Missing or changed media')
			continue
		if kind == 'placeholder' and present and target.stat().st_size == 0:
			continue
		if present and archive.digest(target) != entry['sha256']:
			raise ValueError('Conflicting media')
		actions.append((target, kind))
	for target, kind in actions:
		target.unlink(missing_ok=True)
		if kind == 'placeholder':
			target.touch(exist_ok=False)


def reconcile() -> str:
	value = read_marker()
	if value is None:
		return 'none'
	try:
		result = reconcile_record(value)
		marker_path().unlink()
		return result
	except (OSError, TypeError, KeyError, ValueError, sqlite3.Error) as exc:
		logging.error('Restore blocked: %s', type(exc).__name__)
		return 'blocked'


def checked_entries(value: dict[str, Any]) -> list[dict[str, str]]:
	"""قائمة ملفات السجل بعد التحقق من اكتمال دليله."""
	if legacy_path().exists() or not isinstance(value, dict) or not value.get('id'):
		raise ValueError('Unverifiable journal')
	entries = value['files']
	if not isinstance(entries, list) or not value.get('digest') or not value.get('after'):
		raise ValueError('Missing evidence')
	if value.get('mode') not in ('merge', 'recovery') or value.get('phase') not in ('files', 'committed'):
		raise ValueError('Invalid restore phase')
	if len(entries) != len({entry['name'] for entry in entries}):
		raise ValueError('Duplicate restore entry')
	return entries


def expected_names(value: dict[str, Any], entries: list[dict[str, str]]) -> set[str]:
	restored, missing = {entry['name'] for entry in entries}, value.get('missing', [])
	if not isinstance(missing, list) or restored & set(missing):
		raise ValueError('Invalid missing media')
	return restored | set(missing)


def database_state() -> tuple[str | None, set[str] | None]:
	dest = Path(config.DB_PATH).resolve()
	if not dest.is_file():
		return None, None
	with closing(sqlite3.connect(dest)) as conn:
		migration.check(conn)
		return identity(conn), set(archive.media_files(conn))


def reconcile_record(value: dict[str, Any]) -> str:
	entries = checked_entries(value)
	current, names = database_state()
	before, phase = value.get('before'), value['phase']
	if current == value['after'] and (current != before or phase == 'committed'):
		if names != expected_names(value, entries):
			raise ValueError('Media inventory mismatch')
		settle_files(entries, True)
		return 'finished'
	if current != before or phase != 'files':
		raise ValueError('Unverified database')
	if current is None and value['mode'] != 'recovery':
		raise ValueError('Missing database')
	settle_files(entries, False)
	return 'rolled_back'


def read_marker() -> dict[str, Any] | None:
	for path in (marker_path(), legacy_path()):
		try:
			value = json.loads(path.read_text())
			return value if isinstance(value, dict) else {}
		except FileNotFoundError:
			continue
		except (OSError, ValueError):
			return {}
	return None


def prepare_target(target: Path, staged: Path, rollback: Any) -> None:
	if not target.exists():
		return
	if target.is_file() and target.stat().st_size == 0:
		# Only an empty placeholder can be replaced. Restore it on rollback.
		target.unlink()
		rollback.callback(target.touch, exist_ok=True)
	elif archive.digest(target) != archive.digest(staged):
		raise ValueError('Media conflict')

def install_files(stage: Path, files: dict[str, Path], rollback: Any) -> None:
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

def preserve_access(source: sqlite3.Connection, current: sqlite3.Connection) -> None:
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
	# استثناء أُضيف بعد النسخة لا يضيع، فلا تُحذف رسالة محمية.
	source.executemany('INSERT OR IGNORE INTO excluded_messages(chat_id,message_id,group_id) VALUES(?,?,?)',
		current.execute('SELECT chat_id,message_id,group_id FROM excluded_messages').fetchall())
	source.commit()

def committed() -> None:
	value: Any = read_marker()
	value['phase'] = 'committed'
	snapshots.atomic(marker_path(), json.dumps(value).encode())
	if reconcile() != 'finished':
		raise ValueError('Restore requires reconciliation')


def apply(path: Path, digest: str, recovery: bool = False) -> bool | None:
	if read_marker() is not None and reconcile() == 'blocked':
		raise ValueError('Pending restore')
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
			write_marker('files', digest, 'recovery', after=identity(source), files=file_kinds(stage, files), missing=archive.media_files(source).keys() - files)
			install_files(stage, files, rollback)
			try:
				snapshots.atomic(dest, data, exclusive=True)
			finally:
				if dest.exists():
					rollback.pop_all()
			committed()
			return None
		with closing(sqlite3.connect(dest)) as current:
			migration.check(current)
			snapshots.save(snapshots.folder(), snapshots.serialize(current), time.time_ns())
			preserve_access(source, current)
			migration.ensure_mutes(source)
			source.commit()
			current_files = archive.validate(source)
			files = {n:p for n,p in files.items() if n in current_files}
			before = identity(current)
			manifest = file_kinds(stage, files)
			write_marker('files', digest, 'merge', before=before, after=identity(source), files=manifest, missing=current_files.keys() - files)
			install_files(stage, files, rollback)
			source.backup(current)
			rollback.pop_all()
			committed()
		try:
			snapshots.prune()
		except Exception as exc:
			logging.warning('Restore committed, snapshot cleanup failed: %s', type(exc).__name__)
			return False
		return True
