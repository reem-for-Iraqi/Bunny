import os
from base64 import urlsafe_b64encode, urlsafe_b64decode
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

prefix = "telyx:v1:"

def key_path():
	return Path(os.getenv("TELYX_KEY_FILE", "~/.telyx/session.key")).expanduser()

def create_key():
	path = key_path()
	path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
	with open(path, 'xb', opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
		file.write(AESGCM.generate_key(bit_length=256))

def cipher():
	key = key_path().read_bytes()
	if len(key) != 32:
		raise ValueError("Invalid Bunny key")
	return AESGCM(key)

def encrypt(user_id, value):
	if not value:
		return value
	nonce = os.urandom(12)
	data = cipher().encrypt(nonce, value.encode(), str(user_id).encode())
	return prefix + urlsafe_b64encode(nonce + data).decode()

def decrypt(user_id, value):
	if not value or not value.startswith(prefix):
		return value
	data = urlsafe_b64decode(value[len(prefix):])
	return cipher().decrypt(data[:12], data[12:], str(user_id).encode()).decode()
