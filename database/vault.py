import os
from base64 import urlsafe_b64decode, urlsafe_b64encode
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

prefix = "bunny:v1:"

def key_path() -> Path:
	return Path(os.getenv("BUNNY_KEY_FILE", "~/.bunny/session.key")).expanduser()

def create_key() -> None:
	path = key_path()
	path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
	with open(path, 'xb', opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
		file.write(AESGCM.generate_key(bit_length=256))

def cipher() -> Any:
	key = key_path().read_bytes()
	if len(key) != 32:
		raise ValueError("Invalid Bunny key")
	return AESGCM(key)

def encrypt(user_id: int, value: str) -> str:
	if not value:
		return value
	nonce = os.urandom(12)
	data = cipher().encrypt(nonce, value.encode(), str(user_id).encode())
	return prefix + urlsafe_b64encode(nonce + data).decode()

def decrypt(user_id: int, value: str) -> str:
	if not value or ":v1:" not in value:
		return value
	# Previous releases used a different application label on the same v1 envelope.
	label, _, payload = value.partition(":v1:")
	if not label.isascii() or not label.isalpha():
		raise ValueError("Invalid session envelope")
	data = urlsafe_b64decode(payload)
	return cipher().decrypt(data[:12], data[12:], str(user_id).encode()).decode()
