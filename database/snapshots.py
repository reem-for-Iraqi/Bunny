import os
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

import config
from database import vault

label = b'Bunny-local-v1'

def key() -> Any:
	kdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=label)
	return AESGCM(kdf.derive(vault.key_path().read_bytes()))

def read(path: Path) -> bytes:
	data = path.read_bytes()
	return key().decrypt(data[:12], data[12:], label)

def atomic(path: Path, value: bytes, exclusive: bool = False) -> None:
	path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
	fd, name = tempfile.mkstemp(dir=path.parent)
	try:
		with os.fdopen(fd, 'wb') as file:
			file.write(value)
			file.flush()
			os.fsync(file.fileno())
		if exclusive:
			os.link(name, path)
		else:
			os.replace(name, path)
		if os.name == 'nt':
			# Windows cannot open a directory with os.open for fsync.
			return
		dir_fd = os.open(path.parent, os.O_RDONLY)
		try:
			os.fsync(dir_fd)
		finally:
			os.close(dir_fd)
	finally:
		Path(name).unlink(missing_ok=True)

def serialize(source: Any) -> bytes:
	with closing(sqlite3.connect(':memory:')) as trial:
		source.backup(trial, pages=256)
		trial.execute('PRAGMA temp_store=MEMORY')
		trial.execute('PRAGMA journal_mode=MEMORY')
		trial.execute('VACUUM')
		if trial.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
			raise ValueError('Invalid snapshot')
		return trial.serialize()

def save(folder: Path, data: bytes, stamp: int | str) -> Path:
	dest = folder / f'before-{stamp}.sealed'
	nonce = os.urandom(12)
	atomic(dest, nonce + key().encrypt(nonce, data, label))
	if read(dest) != data:
		raise ValueError('Snapshot verification failed')
	return dest

def folder() -> Path:
	return Path(config.DB_PATH).resolve().parent / 'backups'

def protect_old() -> None:
	for old in folder().glob('before-*.sqlite'):
		if old.is_symlink() or not old.is_file():
			continue
		with closing(sqlite3.connect(old.resolve().as_uri()+'?mode=ro', uri=True)) as source:
			if source.execute('PRAGMA table_info(sessions)').fetchone():
				for uid, value in source.execute('SELECT user_id,session_string FROM sessions'):
					vault.decrypt(uid, value)
			data = serialize(source)
		save(folder(), data, str(old.stat().st_mtime_ns)+'-'+old.stem)
		old.unlink()

def before_upgrade() -> bytes:
	with closing(sqlite3.connect(config.DB_PATH)) as source:
		data = serialize(source)
	path = save(folder(), data, time.time_ns())
	return read(path)

def prune() -> None:
	files = sorted(folder().glob('before-*.sealed'), reverse=True)
	if len(files) > 3:
		for path in files[:3]:
			read(path)
		for path in files[3:]:
			path.unlink()
