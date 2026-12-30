import asyncio
import logging
from collections import deque
from managers import process_manager
from handlers.user import reply_target
from handlers.user.sending_task import available, send_item

class InteractionState:
	def __init__(self, items, prefix, suffix, target_id, list_id):
		self.items = deque(items)
		self.prefix = prefix
		self.suffix = suffix
		self.target_user_id = target_id
		self.list_id = list_id
		self.pending = set()
		self.lock = asyncio.Lock()

	def cancel(self):
		self.items.clear()
		for task in self.pending:
			task.cancel()

async def deliver(event, state):
	reply, mention = event.id, None
	if state.target_user_id:
		reply, mention = await reply_target.resolve(event.client, event.chat_id, reply, state.target_user_id)
	if state.items and not asyncio.current_task().cancelling():
		await send_item(event.client, event.chat_id, state.items.popleft(), state.prefix, state.suffix, reply, mention)

async def process_interaction_reply(event, db_user_id):
	state = process_manager.active_processes.get(db_user_id, {}).get(event.chat_id)
	if not isinstance(state, InteractionState):
		return False
	if state.target_user_id and event.sender_id != state.target_user_id:
		return True
	async with state.lock:
		while state.items and not available(state.items[0], event.client):
			state.items.popleft()
		if not state.items:
			process_manager.remove_process(db_user_id, event.chat_id, state)
			return True
		task = asyncio.create_task(deliver(event, state))
		state.pending.add(task)
		try:
			await task
		except Exception as e:
			logging.warning("Interaction skipped: %s", type(e).__name__)
		finally:
			state.pending.discard(task)
			if not state.items:
				process_manager.remove_process(db_user_id, event.chat_id, state)
	return True
