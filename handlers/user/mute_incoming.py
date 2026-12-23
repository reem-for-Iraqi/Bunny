import asyncio
import json
import random
import logging
from collections import deque
from database import models
from managers import process_manager
from handlers.user.sending_task import available, send_item

queues = {}
pending = {}
checking = {}

async def unmuted(user_id, chat_id=None, target_id=None):
	def matches(peer):
		return peer[0] == user_id and (chat_id is None or peer[1:] == (chat_id, target_id))
	for ticket, peer in list(checking.items()):
		if matches(peer):
			checking.pop(ticket)
	if chat_id is None:
		await clear_queues(user_id)
	else:
		await cancel_pending(lambda task, key: matches((key[0], key[1], task.target_id)))


async def clear_queues(user_id=None, list_id=None):
	def matches(key):
		return (user_id is None or key[0] == user_id) and (list_id is None or key[2] == list_id)
	for key in list(queues):
		if matches(key):
			queues.pop(key, None)
	await cancel_pending(lambda task, key: matches(key))

async def cancel_pending(matches):
	waiting = []
	for task, key in list(pending.items()):
		if matches(task, key):
			pending.pop(task)
			if not task.cancelling():
				task.cancel()
			waiting.append(task)
	if waiting:
		await asyncio.gather(*waiting, return_exceptions=True)

async def reply(event, key, settings):
	user_id, chat_id, list_id = key
	task = asyncio.current_task()
	def valid():
		return pending.get(task) == key and user_id not in process_manager.blocked

	if not queues.get(key):
		row = await models.get_list(list_id, user_id)
		if not row or not valid():
			return
		items = json.loads(row['content'])
		if not items:
			return
		if settings['random_send']:
			random.shuffle(items)
		if len(queues) >= 256:
			queues.pop(next(iter(queues)))
		queues.setdefault(key, deque(items))
	if not valid():
		return
	while queues[key] and not available(queues[key][0]):
		queues[key].popleft()
	if not queues[key]:
		queues.pop(key)
		return
	item = queues[key].popleft()
	if not queues[key]:
		queues.pop(key)
	await send_item(event.client, chat_id, item, mention_id=event.sender_id, valid=valid)

async def process_mute_incoming(event, db_user_id):
	ticket = object()
	checking[ticket] = (db_user_id, event.chat_id, event.sender_id)
	try:
		return await handle_muted(event, db_user_id, ticket)
	finally:
		checking.pop(ticket, None)

async def handle_muted(event, db_user_id, ticket):
	chat_id = event.chat_id
	if not await models.is_user_muted(db_user_id, chat_id, event.sender_id):
		return False
	if ticket not in checking:
		return True
	try:
		await event.delete()
	except Exception as e:
		logging.warning("Mute delete failed: %s", type(e).__name__)
	settings = await models.get_settings(db_user_id)
	if ticket not in checking or not settings or not settings['mute_reply'] or not settings['active_list_id'] or db_user_id in process_manager.blocked:
		return True
	key = (db_user_id, chat_id, settings['active_list_id'])
	task = asyncio.create_task(reply(event, key, settings))
	task.target_id = event.sender_id
	pending[task] = key
	checking.pop(ticket)
	try:
		await task
	except asyncio.CancelledError:
		if asyncio.current_task().cancelling():
			raise
	except Exception as e:
		logging.warning("Mute reply failed: %s", type(e).__name__)
	finally:
		pending.pop(task, None)
	return True
