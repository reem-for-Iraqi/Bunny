import hashlib
import io
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import IO, Any, cast
from zipfile import ZIP_DEFLATED, ZipFile

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

import config
from database import media, migration, snapshots, vault

magic = b'BunnyBackup1'
chunk = 1024 * 1024
step = chunk + 16
header = len(magic) + 16

def password() -> bytes:
	value = os.getenv('BACKUP_PASSWORD', '')
	if not value.strip():
		raise ValueError('Backup password missing')
	return value.encode()

def cipher(salt: bytes) -> Any:
	derived = Scrypt(salt=salt, length=32, n=2**16, r=8, p=1).derive(password())
	return AESGCM(HKDF(algorithm=hashes.SHA256(), length=32, salt=derived, info=magic).derive(vault.key_path().read_bytes()))

def context() -> bytes:
	return magic + str(config.OWNER_ID).encode()

class Writer:
	def __init__(self, file: Any) -> None:
		self.file = file
		self.index = 0
		self.buffer = bytearray()
		salt = os.urandom(16)
		self.aead = cipher(salt)
		file.write(magic + salt)

	def emit(self, block: bytes, last: bool) -> None:
		nonce = self.index.to_bytes(12)
		self.file.write(self.aead.encrypt(nonce, block, context() + bytes([last])))
		self.index += 1

	def write(self, value: bytes) -> int:
		self.buffer.extend(value)
		while len(self.buffer) >= chunk:
			self.emit(bytes(self.buffer[:chunk]), False)
			del self.buffer[:chunk]
		return len(value)

	def flush(self) -> None:
		self.file.flush()

	def finish(self) -> None:
		self.emit(bytes(self.buffer), True)
		self.flush()
		os.fsync(self.file.fileno())

class Reader(io.RawIOBase):
	def __init__(self, file: Any) -> None:
		self.file = file
		if file.read(len(magic)) != magic:
			raise ValueError('Invalid backup')
		self.aead = cipher(file.read(16))
		self.last, tail = divmod(file.seek(0, 2) - header, step)
		if tail < 16:
			raise ValueError('Incomplete backup')
		self.size = self.last * chunk + tail - 16
		self.pos = 0
		self.block: int | None = None
		self.load(self.last)

	def load(self, index: int) -> None:
		if self.block != index:
			self.file.seek(header + index * step)
			data = self.file.read(step)
			self.data = self.aead.decrypt(index.to_bytes(12), data, context() + bytes([index == self.last]))
			self.block = index

	def readable(self) -> bool:
		return True

	def seekable(self) -> bool:
		return True

	def tell(self) -> int:
		return self.pos

	def seek(self, offset: int, whence: int = 0) -> int:
		pos = (0, self.pos, self.size)[whence] + offset
		if pos < 0:
			raise OSError('Invalid offset')
		self.pos = pos
		return pos

	def readinto(self, buf: Any) -> int:
		if self.pos >= self.size:
			return 0
		index, offset = divmod(self.pos, chunk)
		self.load(index)
		value = self.data[offset:offset+len(buf)]
		buf[:len(value)] = value
		self.pos += len(value)
		return len(value)

def media_files(conn: sqlite3.Connection) -> dict[str, Path]:
	root = Path('data/media').resolve()
	files = {}
	for content, in conn.execute('SELECT content FROM lists'):
		for path in media.paths(content):
			relative = path.relative_to(root)
			if len(relative.parts) != 2 or not relative.parts[0].isdecimal():
				raise ValueError('Invalid media path')
			files['media/'+relative.as_posix()] = path
	return files

def validate(conn: sqlite3.Connection) -> dict[str, Path]:
	conn.execute('PRAGMA trusted_schema=OFF')
	if migration.needs_update(conn) or conn.execute('PRAGMA foreign_key_check').fetchone():
		raise ValueError('Incompatible data')
	migration.check(conn)
	if not conn.execute('SELECT 1 FROM users WHERE user_id=? AND is_approved=1 AND is_paused=0', (config.OWNER_ID,)).fetchone():
		raise ValueError('Owner mismatch')
	return media_files(conn)

def create(dest: Path) -> bool:
	with closing(sqlite3.connect(Path(config.DB_PATH).resolve().as_uri()+'?mode=ro', uri=True)) as source:
		data = snapshots.serialize(source)
	with closing(sqlite3.connect(':memory:')) as conn:
		conn.deserialize(data)
		files = validate(conn)
	with dest.open('xb') as stream:
		writer = Writer(stream)
		with ZipFile(cast(IO[bytes], writer), 'w', compression=ZIP_DEFLATED, compresslevel=1) as archive:
			archive.writestr('database.sqlite', data)
			for name, path in files.items():
				try:
					archive.write(path, name)
				except FileNotFoundError:
					archive.writestr(name, b'')
		writer.finish()
	_, present, _ = verify(dest)
	return len(present) != len(files)

def verify(path: Path, stage: Path | None = None) -> tuple[bytes, dict[str, Path], int]:
	with path.open('rb') as file, io.BufferedReader(Reader(file)) as stream, ZipFile(stream) as archive:
		data = archive.read('database.sqlite')
		with closing(sqlite3.connect(':memory:')) as conn:
			conn.deserialize(data)
			files = validate(conn)
			members = conn.execute('SELECT count(*) FROM users WHERE is_approved=1 AND is_paused=0 AND user_id<>?',(config.OWNER_ID,)).fetchone()[0]
		if sorted(archive.namelist()) != sorted(['database.sqlite', *files]):
			raise ValueError('Backup contents mismatch')
		for name in files:
			with archive.open(name) as src:
				if stage:
					import shutil
					target = stage / name
					target.parent.mkdir(parents=True, exist_ok=True)
					with target.open('xb') as out:
						shutil.copyfileobj(src, out, chunk)
				else:
					while src.read(chunk):
						pass
		return data, {n: p for n,p in files.items() if archive.getinfo(n).file_size}, members

def digest(path: Path) -> str:
	with path.open('rb') as file:
		return hashlib.file_digest(file, 'sha256').hexdigest()
