import asyncio
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from telethon import errors, functions, types, utils

import config
from database import archive, db, snapshots
from managers.alerts import critical
from utils.kinds import Client, Event
from utils.setup_env import numeric_id

lock = asyncio.Lock()
period = 21600

def directory() -> Path:
	return Path(config.DB_PATH).resolve().parent / 'recovery'

def state() -> dict[str, Any]:
	try:
		return json.loads((directory() / 'channel.json').read_text())
	except FileNotFoundError:
		return {}

def store(data: dict[str, Any]) -> None:
	snapshots.atomic(directory() / 'channel.json', json.dumps(data).encode())

async def checked(bot: Client, peer: Any) -> Any:
	channel = await bot.get_entity(peer)
	if not isinstance(channel, types.Channel) or not channel.broadcast or channel.username or channel.left:
		raise ValueError('Private channel required')
	if any(name.active for name in channel.usernames or ()) or channel.access_hash is None:
		raise ValueError('Private channel required')
	for uid, owner in ((config.OWNER_ID, True), ('me', False)):
		item = (await bot(functions.channels.GetParticipantRequest(channel, uid))).participant
		if owner:
			if not isinstance(item, types.ChannelParticipantCreator) or item.user_id != uid:
				raise ValueError('Channel owner mismatch')
		else:
			rights = getattr(item, 'admin_rights', None)
			if not rights or not rights.post_messages or not rights.delete_messages:
				raise ValueError('Insufficient rights')
	return channel

async def bind(bot: Client, event: Event) -> None:
	if lock.locked():
		raise RuntimeError('Busy')
	async with lock:
		peer = getattr(event.message.fwd_from, 'from_id', None)
		if not isinstance(peer, types.PeerChannel):
			value = event.raw_text.strip()
			match = re.fullmatch(r'(?:https?://)?t\.me/c/(\d+)/\d+', value)
			if match:
				peer = types.PeerChannel(numeric_id(match[1]))
			elif re.fullmatch(r'-100\d+', value):
				peer = numeric_id(value, signed=True)
			else:
				raise ValueError('Expected a channel post or ID')
		channel = await checked(bot, peer)
		data = state()
		if data.get('channel') == channel.id:
			data['access'] = channel.access_hash
			data['title'] = channel.title
			store(data)
		else:
			store(dict(channel=channel.id, title=channel.title, access=channel.access_hash, entries=[], next=time.time()+period))

async def target(bot: Client, data: dict[str, Any]) -> Any:
	peer = types.InputPeerChannel(data['channel'], data['access'])
	return await checked(bot, peer)

TRANSIENT = (OSError, EOFError, errors.TimedOutError, errors.ServerError)

class InvalidBackup(ValueError):
	"""The remote document is missing, replaced, or has the wrong digest."""

async def get_file(bot: Client, chat: Any, record: dict[str, Any], path: Path) -> None:
	message = await bot.get_messages(chat, ids=record['id'])
	if not message or not message.document or message.document.id != record['doc'] or message.chat_id != utils.get_peer_id(chat):
		raise InvalidBackup('Missing backup')
	if not await bot.download_media(message, file=str(path)):
		raise OSError('Missing download')
	if await db.archive_job(archive.digest, path) != record['digest']:
		raise InvalidBackup('Download mismatch')

async def rotate(bot: Client, chat: Any, data: dict[str, Any]) -> None:
	while len(data['entries']) > 4:
		entries = data['entries']
		keep_first = not entries[0].get('partial') and all(e.get('partial') for e in entries[1:])
		item = entries[1] if keep_first else entries[0]
		msg = await bot.get_messages(chat, ids=item['id'])
		if msg:
			if not msg.document or msg.document.id != item['doc'] or msg.chat_id != utils.get_peer_id(chat):
				raise ValueError('Wrong document')
			await bot.delete_messages(chat, [item['id']])
			if await bot.get_messages(chat, ids=item['id']):
				raise RuntimeError('Retention unconfirmed')
		entries.remove(item)
		store(data)

async def verify_upload(bot: Client, channel: Any, data: dict[str, Any], folder: Path) -> bool:
	item = data['pending']
	for attempt in range(3):
		try:
			await get_file(bot, channel, item, folder / f'verify-{attempt}')
			break
		except InvalidBackup:
			logging.warning('Pending backup rejected, keeping previous verified entries')
			data.pop('pending')
			store(data)
			return False
		except TRANSIENT:
			if attempt == 2:
				raise
			await asyncio.sleep(attempt + 1)
	data['entries'].append(data.pop('pending'))
	if data['next'] <= time.time():
		data['next'] = item['stamp'] + period
	store(data)
	return True

async def upload(bot: Client, channel: Any, data: dict[str, Any], folder: Path, verifying: Callable[..., Any] | None = None) -> None:
	path = folder / f'Bunny-{time.time_ns()}.bunny'
	stamp = int(time.time())
	partial = await db.archive_job(archive.create, path)
	digest = await db.archive_job(archive.digest, path)
	message = await bot.send_file(channel, str(path), force_document=True, silent=True)
	data['pending'] = dict(id=message.id, doc=message.document.id, digest=digest, stamp=stamp, partial=partial)
	store(data)
	if verifying:
		await verifying()
	if not await verify_upload(bot, channel, data, folder):
		raise InvalidBackup('New backup failed verification')

async def notify_partial(data: dict[str, Any]) -> None:
	partial = data['entries'][-1].get('partial', False)
	if partial and not data.get('warned'):
		await critical('owner.partial_backup', None)
	if partial != data.get('warned', False):
		data['warned'] = partial
		store(data)

class RetentionFailed(RuntimeError):
	"""The new backup is verified but older posts still need cleanup."""
	def __init__(self, partial: bool) -> None:
		super().__init__('Backup retention failed')
		self.partial = partial


async def save(bot: Client, scheduled: bool = False, *, verifying: Callable[..., Any] | None = None) -> bool:
	if getattr(bot, 'closing', False) is True:
		raise RuntimeError('Closing')
	if lock.locked():
		raise RuntimeError('Busy')
	async with lock:
		data = state()
		channel = await target(bot, data)
		with tempfile.TemporaryDirectory(prefix='bunny-save-', dir=directory()) as temp:
			folder = Path(temp)
			item: Any = data.get('pending')
			try:
				verified = item and await verify_upload(bot, channel, data, folder)
			except TRANSIENT:
				if scheduled and item['stamp'] + period > time.time():
					raise
				# A single unreachable document must not hold up future snapshots.
				# Keep the pending reference until a new upload actually succeeds.
				verified = False
			if not verified or not scheduled or item['stamp'] + period <= time.time():
				await upload(bot, channel, data, folder, verifying)
			await notify_partial(data)
			partial = bool(data['entries'][-1].get('partial'))
			try:
				await rotate(bot, channel, data)
			except Exception as exc:
				raise RetentionFailed(partial) from exc
			return partial

async def scheduler(bot: Client) -> None:
	failures = 0
	while True:
		await asyncio.sleep(30)
		try:
			data = state()
			if not data or lock.locked() or not os.getenv('BACKUP_PASSWORD'):
				continue
			if data.get('pending') or data['next'] <= time.time():
				await save(bot, True)
			elif len(data['entries']) > 4:
				async with lock:
					data = state()
					await rotate(bot, await target(bot, data), data)
			failures = 0
		except Exception as exc:
			logging.warning('Scheduled backup: %s', type(exc).__name__)
			failures += 1
			if failures >= 2:
				await critical('owner.backup_fault', None)
			await asyncio.sleep(300)
