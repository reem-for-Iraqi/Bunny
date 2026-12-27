import logging
from collections import OrderedDict
import time
import asyncio
from managers.keywords import conflicts, normalize, accepts, ambiguous
from telethon import events
from telethon.errors.rpcerrorlist import AuthKeyDuplicatedError
from database import models
from managers import process_manager

handlers = {}
seen = OrderedDict()

def duplicate(event, uid):
	if not getattr(event, 'out', False) or not getattr(event.message, 'id', None):
		return False
	key = uid, event.chat_id, event.message.id
	now = time.monotonic()
	if seen.get(key, 0) > now:
		return True
	seen[key] = now + 600
	seen.move_to_end(key)
	if len(seen) > 8192:
		seen.popitem(last=False)
	return False

async def cancel_handlers(user_id):
	tasks = list(handlers.get(user_id, ()))
	for task in tasks:
		if not task.cancelling():
			task.cancel()
	if tasks:
		await asyncio.gather(*tasks, return_exceptions=True)

async def user_message_handler(event, db_user_id):
	task = asyncio.current_task()
	active = handlers.setdefault(db_user_id, set())
	active.add(task)
	try:
		from managers import session_manager
		if session_manager.clients.get(db_user_id) is not event.client or db_user_id in process_manager.blocked:
			return
		if await models.allowed(db_user_id) and not duplicate(event, db_user_id):
			await _handle_message(event, db_user_id)
	except AuthKeyDuplicatedError:
		logging.error(f"AuthKeyDuplicatedError in handler for user {db_user_id}, stopping session...")
		from managers import session_manager
		worker = session_manager.workers.get(db_user_id)
		if worker:
			worker.cancel()
	except Exception as e:
		logging.error(f"Unhandled error in handler for user {db_user_id}: {type(e).__name__}")

	finally:
		active.discard(task)
		if not active:
			handlers.pop(db_user_id, None)

async def _handle_message(event, db_user_id):
	chat_id = event.chat_id

	if getattr(event.message, 'fwd_from', None):
		if not getattr(event, 'out', False):
			from handlers.user.mute_incoming import process_mute_incoming
			await process_mute_incoming(event, db_user_id)
		return

	from handlers.user.block_transfer import check_block_transfer
	if await check_block_transfer(event, db_user_id):
		return

	from handlers.user.monitor import check_and_notify_monitored_message
	await check_and_notify_monitored_message(event, db_user_id)

	is_outgoing = getattr(event, 'out', False) or event.sender_id == db_user_id
	
	if not is_outgoing:
		from handlers.user.mute_incoming import process_mute_incoming
		if await process_mute_incoming(event, db_user_id):
			return
		from handlers.user.interaction_reply import process_interaction_reply, InteractionState
		if isinstance(process_manager.active_processes.get(db_user_id, {}).get(chat_id), InteractionState):
			await process_interaction_reply(event, db_user_id)
		return

	cmds = {k: normalize(v) for k, v in (await models.get_commands() or {}).items() if k != 'id'}
	stop_kw = cmds.get('stop_keyword', 'stop').lower() if cmds else 'stop'
	mute_kw = cmds.get('mute_keyword', 'mute').lower() if cmds else 'mute'
	unmute_kw = cmds.get('unmute_keyword', 'unmute').lower() if cmds else 'unmute'
	kickall_kw = cmds.get('kickall_keyword', 'kickall').lower() if cmds else 'kickall'
	
	text = event.message.message or ""
	clean_text = text.strip().lower()
	
	from handlers.user.stop_cmd import process_stop_command
	if await process_stop_command(event, db_user_id, clean_text, stop_kw):
		return
	if await process_stop_command(event, db_user_id, clean_text, cmds.get('kick_stop_keyword', 'stopkick'), 'kick'):
		return
	bad = conflicts(cmds)
	if not clean_text or ambiguous(cmds, clean_text) or any(accepts(cmds, key, clean_text)
		for key, word in cmds.items() if word in bad and key.endswith('_keyword')):
		return
	from handlers.user.delete import process_delete_command
	if await process_delete_command(event, db_user_id, cmds, True):
		return

	from handlers.user.kick_all import handle_kickall
	if clean_text == kickall_kw:
		async def kick():
			try:
				await event.delete()
			except Exception:
				pass
			await handle_kickall(event, db_user_id)
		await process_manager.start(db_user_id, chat_id, 'kick', kick())
		return

	from handlers.user.mute_cmd import process_mute_command
	if await process_mute_command(event, db_user_id, clean_text, mute_kw, unmute_kw): return
	
	for key in ('mention_keyword', 'repeat_keyword', 'start_keyword'):
		if accepts(cmds, key, clean_text):
			work = prepare_send(event, db_user_id, key, cmds, clean_text, text)
			await process_manager.start(db_user_id, chat_id, 'prepare', work)
			return

async def prepare_send(event, user_id, key, cmds, clean, text):
	from handlers.user.mention_cmd import process_mention_command
	from handlers.user.repeat_cmd import process_repeat_command
	from handlers.user.start_cmd import process_start_command
	settings = await models.get_settings(user_id)
	if not settings:
		return
	args = event, user_id, clean, text.lstrip(), cmds[key]
	if key == 'repeat_keyword':
		await process_repeat_command(*args, settings)
	else:
		asyncio.current_task().list_id = settings['active_list_id']
		if key == 'mention_keyword':
			await process_mention_command(*args, settings)
		else:
			await process_start_command(*args, cmds['prefix_symbol'], cmds['suffix_symbol'], settings)

def register_user_client_handlers(client, db_user_id):
	if getattr(client, '_telyx_bound', False):
		return
	import functools
	handler = functools.partial(user_message_handler, db_user_id=db_user_id)
	client.add_event_handler(handler, events.NewMessage)
	client._telyx_bound = True
