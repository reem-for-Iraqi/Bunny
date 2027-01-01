import asyncio
import logging
from typing import Any

from handlers.user import reply_target
from handlers.user.item_sender import send_from
from handlers.user.list_cycle import ListCycle
from managers import process_manager
from utils.kinds import Event


class InteractionState:
	def __init__(self, items: list[Any], prefix: str, suffix: str, target_id: int | None, list_id: int, account: int | None = None, shuffle: bool = False, ready: bool = False) -> None:
		self.items = ListCycle(items, ready, list_id=list_id, shuffle=shuffle)
		self.cancelled = False
		self.prefix = prefix
		self.suffix = suffix
		self.target_user_id = target_id
		self.list_id = list_id
		self.account = account
		self.pending: set[Any] = set()
		self.lock = asyncio.Lock()

	def cancel(self) -> None:
		self.cancelled = True
		self.items.finish()
		for task in self.pending:
			task.cancel()

async def deliver(event: Event, state: InteractionState) -> None:
	if not await state.items.prepare_reply(state.account, event.client):
		return
	reply, mention = event.id, None
	if state.target_user_id:
		reply, mention = await reply_target.resolve(event.client, state.account, event.chat_id, reply, state.target_user_id)
	if not asyncio.current_task().cancelling():
		try:
			await send_from(state.items, event.client, event.chat_id, state.prefix, state.suffix, reply_to=reply, mention_id=mention)
		finally:
			if not state.cancelled and state.account:
				await state.items.end_reply(state.account, event.client)

async def process_interaction_reply(event: Event, db_user_id: int) -> bool:
	state = process_manager.process_for(db_user_id, event.chat_id)
	if not isinstance(state, InteractionState):
		return False
	if state.target_user_id and event.sender_id != state.target_user_id:
		return True
	async with state.lock:
		if state.cancelled or process_manager.process_for(db_user_id, event.chat_id) is not state:
			return True
		task = asyncio.create_task(deliver(event, state))
		state.pending.add(task)
		try:
			await task
		except Exception as e:
			logging.warning("Interaction skipped: %s", type(e).__name__)
		finally:
			state.pending.discard(task)
			if not state.items and not state.items.waiting:
				process_manager.remove_process(db_user_id, event.chat_id, state)
	return True
