from utils import localization as i18n
import logging
import asyncio
from contextlib import aclosing, nullcontext
from utils.ui import send_notification
from .engine import execute_delete_units
from .checks import has_delete_permission, get_chat_info, resolve_message_group
from .progress import Progress

async def messages_in_range(client, chat_id, low, high, cmd_id, own):
	me = await client.get_me() if own else None
	history = client.iter_messages(chat_id, min_id=max(0, low - 1), max_id=high)
	async with aclosing(history) if hasattr(history, 'aclose') else nullcontext(history):
		async for msg in history:
			if msg.id == cmd_id or getattr(msg, 'chat_id', chat_id) != chat_id:
				continue
			if own and not (msg.out or msg.sender_id == me.id):
				continue
			yield msg

async def run_delete(event, user_id, count, cmd_id, own=False, edges=None):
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
			try:
				await event.delete()
			except Exception:
				pass
		low, high = 0, cmd_id or 0
		if edges:
			start, end = sorted(edges)
			low, high = start, end + 1
			if start != cmd_id:
				ids, _ = await resolve_message_group(client, chat_id, start, boundary=True)
				low = min(ids)
			if end != cmd_id:
				ids, _ = await resolve_message_group(client, chat_id, end, boundary=True)
				high = max(ids) + 1
		async with aclosing(messages_in_range(client, chat_id, low, high, cmd_id, own)) as messages:
			await execute_delete_units(client, chat, chat_id, user_id, progress, messages, count, own)
	except Exception as e:
		logging.warning("History unavailable: %s", type(e).__name__)
		await send_notification(user_id, i18n.text(user_id, 'delete.album') if edges else i18n.text(user_id, 'delete.failed'))

async def handle_delete_messages(event, db_user_id, count=None, cmd_msg_id=None):
	await run_delete(event, db_user_id, count, cmd_msg_id)

async def handle_delete_range(event, db_user_id, start_id, end_id, cmd_msg_id=None):
	await run_delete(event, db_user_id, None, cmd_msg_id, edges=(start_id, end_id))

async def handle_delete_my_messages(event, db_user_id, count=None, cmd_msg_id=None):
	await run_delete(event, db_user_id, count, cmd_msg_id, own=True)
