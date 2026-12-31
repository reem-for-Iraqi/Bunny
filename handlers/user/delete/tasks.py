from utils import localization as i18n
import logging
import asyncio
from contextlib import aclosing, nullcontext
from utils.ui import send_notification
from telethon import types
from .engine import execute_delete_units
from .checks import has_delete_permission, get_chat_info, resolve_message_group
from .progress import Progress

def message_topic(msg):
	reply = getattr(msg, 'reply_to', None)
	if reply is None:
		return None
	return getattr(reply, 'reply_to_top_id', None) or getattr(reply, 'reply_to_msg_id', None)

def matches(msg, chat_id, low, high, cmd_id, sender):
	if msg.id == cmd_id or msg.id < low or (high and msg.id >= high):
		return False
	if getattr(msg, 'chat_id', chat_id) != chat_id:
		return False
	return sender in (None, 'me') or getattr(msg, 'sender_id', None) == sender


async def messages_in_range(client, chat_id, low, high, cmd_id, own, topic=None, from_user=None):
	me = await client.get_me() if own and not from_user else None
	options = {'min_id': max(0, low - 1), 'max_id': high}
	if from_user:
		options['from_user'] = from_user
	history = client.iter_messages(chat_id, **options)
	async with aclosing(history) if hasattr(history, 'aclose') else nullcontext(history):
		async for msg in history:
			if not matches(msg, chat_id, low, high, cmd_id, from_user):
				continue
			if topic is not None and message_topic(msg) != topic:
				continue
			if own and not (msg.out or (me is not None and msg.sender_id == me.id)):
				continue
			yield msg

async def history_state(client, chat_id, count, high=0, cmd_id=None, topic=None):
	# Read the same scope and album units as execution, with a fixed work ceiling.
	try:
		seen = set()
		async with aclosing(messages_in_range(client, chat_id, 0, high, cmd_id, False, topic)) as rows:
			scanned = 0
			async for msg in rows:
				gid = getattr(msg, 'grouped_id', None)
				seen.add(('g', gid) if gid else ('m', msg.id))
				if len(seen) > count:
					return 'smaller'
				scanned += 1
				if scanned >= 10000:
					return 'unknown'
		return 'covers'
	except Exception:
		return 'unknown'


async def covers_history(client, chat_id, count):
	return await history_state(client, chat_id, count) == 'covers'

async def run_delete(event, user_id, count, cmd_id, own=False, edges=None, start=None, target_id=None):
	chat_id = event.chat_id
	client = event.client
	task = asyncio.current_task()
	progress = Progress(getattr(getattr(event, 'chat', None), 'title', None) or str(chat_id), chat_id)
	task.delete_progress = progress
	try:
		chat, name = await get_chat_info(client, chat_id)
		progress.name = name
	except Exception:
		return await send_notification(user_id, i18n.text(user_id, 'delete.permission'))
	try:
		if cmd_id:
			if not await has_delete_permission(client, chat, chat_id, own):
				return await send_notification(user_id, i18n.text(user_id, 'delete.permission'))
			# البند 129: فشل حذف رسالة الأمر تجميلي وله بديل، ويُسجَّل بدل ابتلاعه.
			try:
				await event.delete()
			except Exception as e:
				logging.warning("Command message delete failed: %s", type(e).__name__)
		low, high = 0, cmd_id or 0
		if start:
			# قرار المالك 31 ديسمبر 2026: الرسالة المردود عليها تُحذف أيضاً، فالحدّ شامل لها.
			high = start + 1
		if edges:
			start, end = sorted(edges)
			low, high = start, end + 1
			if start != cmd_id:
				ids, _ = await resolve_message_group(client, chat_id, start, boundary=True)
				low = min(ids)
			if end != cmd_id:
				ids, _ = await resolve_message_group(client, chat_id, end, boundary=True)
				high = max(ids) + 1
		topic = None
		from_user = None
		if getattr(chat, 'forum', False):
			topic = message_topic(event.message)
			if topic is None:
				return await send_notification(user_id, i18n.text(user_id, 'delete.topic'))
		elif own and isinstance(chat, (types.Channel, types.Chat)):
			from_user = 'me'
		if count is not None and not own and await history_state(client, chat_id, count, high, cmd_id, topic) != 'smaller':
			from managers import permissions, process_manager
			process_manager.tag('delete_all')
			if not await permissions.require(user_id, 'delete_all'):
				return
		if target_id and not own:
			from_user = target_id
		async with aclosing(messages_in_range(client, chat_id, low, high, cmd_id, own, topic, from_user)) as messages:
			await execute_delete_units(client, chat, chat_id, user_id, progress, messages, count, own)
	except Exception as e:
		logging.warning("History unavailable: %s", type(e).__name__)
		await send_notification(user_id, i18n.text(user_id, 'delete.album') if edges else i18n.text(user_id, 'delete.failed'))

async def handle_delete_messages(event, db_user_id, count=None, cmd_msg_id=None, start=None):
	await run_delete(event, db_user_id, count, cmd_msg_id, start=start)

async def handle_delete_range(event, db_user_id, start_id, end_id, cmd_msg_id=None, target_id=None):
	await run_delete(event, db_user_id, None, cmd_msg_id, edges=(start_id, end_id), target_id=target_id)

async def handle_delete_my_messages(event, db_user_id, count=None, cmd_msg_id=None, start=None):
	await run_delete(event, db_user_id, count, cmd_msg_id, own=True, start=start)
