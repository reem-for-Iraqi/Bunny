"""Bounded, process-local LRU. Never retain clients, messages or file contents."""
from collections import OrderedDict
from pathlib import Path
from time import monotonic
from typing import Any
from weakref import ref

from telethon import types, utils

from utils.kinds import Client

MAX_ENTRIES = 1024
MAX_BYTES = 2 * 1024 * 1024
IDLE = 3600
_entries: OrderedDict[Any, Any] = OrderedDict()
_size = 0


def forget(key: tuple[Any, ...] | None) -> None:
	global _size
	entry = _entries.pop(key, None)
	if entry:
		_size -= entry[2]


def discard_files(paths: set[Path]) -> None:
	if paths:
		for key in list(_entries):
			if key[1] in paths:
				forget(key)


def discard_client(client: Client) -> None:
	for key in list(_entries):
		if key[0]() is client:
			forget(key)


def lookup(client: Client, path: Path | str) -> tuple[tuple[Any, Path | str] | None, Any]:
	now = monotonic()
	while _entries:
		oldest = next(iter(_entries))
		if _entries[oldest][0] > now:
			break
		forget(oldest)
	try:
		key = (ref(client, discard_client_ref), path)
		entry = _entries.get(key)
	except TypeError:
		return None, None
	if not entry:
		return key, None
	_entries.move_to_end(key)
	_entries[key] = (now + IDLE, entry[1], entry[2])
	return key, entry[1]


def discard_client_ref(dead: Any) -> None:
	for key in list(_entries):
		if key[0] is dead:
			forget(key)


def remember(key: tuple[Any, ...] | None, message: Any) -> None:
	global _size
	media = getattr(message, 'media', None)
	if not key or not isinstance(media, (types.MessageMediaPhoto, types.MessageMediaDocument)):
		return
	try:
		handle = utils.get_input_media(media).id
		size = len(bytes(handle)) + len(bytes(key[1]))
	except (TypeError, ValueError, AttributeError):
		return
	if size > MAX_BYTES or not getattr(handle, 'file_reference', None):
		return
	forget(key)
	while len(_entries) >= MAX_ENTRIES or _size + size > MAX_BYTES:
		forget(next(iter(_entries)))
	_entries[key] = (monotonic() + IDLE, handle, size)
	_size += size
