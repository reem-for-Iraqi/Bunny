import asyncio
import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from telethon import functions, types, utils
from database import archive, db, snapshots
from managers.alerts import critical
import config

lock = asyncio.Lock()
period = 21600

def directory():
	return Path(config.DB_PATH).resolve().parent / 'recovery'

def state():
	try:
		return json.loads((directory() / 'channel.json').read_text())
	except FileNotFoundError:
		return {}

def store(data):
	snapshots.atomic(directory() / 'channel.json', json.dumps(data).encode())

async def checked(bot, peer):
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

async def bind(bot, event):
	if lock.locked():
		raise RuntimeError('Busy')
	async with lock:
		peer = getattr(event.message.fwd_from, 'from_id', None)
		if not isinstance(peer, types.PeerChannel):
			value = event.raw_text.strip()
			match = re.fullmatch(r'(?:https?://)?t\.me/c/(\d+)/\d+', value)
			if match:
				peer = types.PeerChannel(int(match[1]))
			elif re.fullmatch(r'-100\d+', value):
				peer = int(value)
			else:
				raise ValueError('Expected a channel post or ID')
		channel = await checked(bot, peer)
		data = state()
		if data.get('channel') == channel.id:
			data['access'] = channel.access_hash
			store(data)
		else:
			store(dict(channel=channel.id, access=channel.access_hash, entries=[], next=time.time()+period))

async def target(bot, data):
	peer = types.InputPeerChannel(data['channel'], data['access'])
	return await checked(bot, peer)

async def get_file(bot, chat, record, path):
	message = await bot.get_messages(chat, ids=record['id'])
	if not message or not message.document or message.document.id != record['doc'] or message.chat_id != utils.get_peer_id(chat):
		raise ValueError('Missing backup')
	if not await bot.download_media(message, file=str(path)):
		raise ValueError('Missing download')
	if await db.archive_job(archive.digest, path) != record['digest']:
		raise ValueError('Download mismatch')

async def rotate(bot, chat, data):
	while len(data['entries']) > 4:
		item = data['entries'][0]
		msg = await bot.get_messages(chat, ids=item['id'])
		if msg:
			if not msg.document or msg.document.id != item['doc'] or msg.chat_id != utils.get_peer_id(chat):
				raise ValueError('Wrong document')
			await bot.delete_messages(chat, [item['id']])
			if await bot.get_messages(chat, ids=item['id']):
				raise RuntimeError('Retention unconfirmed')
		data['entries'].pop(0)
		store(data)

async def save(bot, scheduled=False):
	if lock.locked():
		raise RuntimeError('Busy')
	async with lock:
		data = state()
		channel = await target(bot, data)
		with tempfile.TemporaryDirectory(prefix='bunny-save-', dir=directory()) as folder:
			item = data.get('pending')
			if item and not await bot.get_messages(channel,ids=item['id']):
				data.pop('pending')
				store(data)
				item = None
			if not item:
				path = Path(folder) / f'Bunny-{time.time_ns()}.bunny'
				await db.archive_job(archive.create, path)
				digest = await db.archive_job(archive.digest, path)
				message = await bot.send_file(channel, str(path), force_document=True, silent=True)
				item = dict(id=message.id, doc=message.document.id, digest=digest, stamp=int(time.time()))
				data['pending'] = item
				store(data)
			await get_file(bot, channel, item, Path(folder) / 'verify')
			data['entries'].append(data.pop('pending'))
			if scheduled or data['next'] <= time.time():
				data['next'] = time.time()+period
			store(data)
			await rotate(bot, channel, data)

async def scheduler(bot):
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
