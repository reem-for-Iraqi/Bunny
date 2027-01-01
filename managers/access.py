import asyncio
import logging
import sqlite3
from typing import Any
from weakref import WeakValueDictionary

from telethon import TelegramClient, events

import config
from database import models
from utils import localization as i18n
from utils.kinds import Client, Event, Row
from utils.ui import contact_button, send_or_edit, set_state


class OrderedBot(TelegramClient):
	"""Serialize the whole event, including state checks and all matching handlers."""

	def __init__(self, *args: Any, **kwargs: Any) -> None:
		super().__init__(*args, **kwargs)
		self.gates: WeakValueDictionary[Any, Any] = WeakValueDictionary()
		self.members = asyncio.Semaphore(16)
		self.active: dict[Any, Any] = {}
		self.closing = False
		self.generation = 0

	def gate(self, uid: int) -> asyncio.Lock:
		return self.gates.setdefault(uid, asyncio.Lock())

	async def ordered(self, uid: int, callback: Any, update: Any) -> Any:
		from managers import recovery
		if self.closing or recovery.maintenance:
			return None
		generation = self.generation
		async with self.gate(uid):
			if uid == config.OWNER_ID:
				return await self.deliver(uid, callback, update, generation)
			async with self.members:
				return await self.deliver(uid, callback, update, generation)

	async def deliver(self, uid: int, callback: Any, update: Any, generation: int) -> Any:
		from managers import recovery
		if self.closing or recovery.maintenance or generation != self.generation:
			return None
		self.active[uid] = asyncio.current_task()
		try:
			return await callback(update)
		finally:
			self.active.pop(uid, None)

	async def drain_members(self, timeout: float = 10) -> None:
		self.generation += 1
		tasks = [task for uid, task in self.active.items() if uid != config.OWNER_ID]
		if tasks:
			_, pending = await asyncio.wait(tasks, timeout=timeout)
			if pending:
				raise TimeoutError('Restore paused: active member operations')

	async def _dispatch_update(self, update: Any) -> Any:
		# Telethon 1.x dispatches several callbacks for the same update.
		event = events.CallbackQuery.build(update) or events.NewMessage.build(update, self_id=self._mb_entity_cache.self_id)
		if event is None or event.sender_id is None:
			return await super()._dispatch_update(update)
		await self.ordered(event.sender_id, super()._dispatch_update, update)
		return None


async def membership(uid: int) -> Row:
	for delay in (0, .1, .3):
		if delay:
			await asyncio.sleep(delay)
		try:
			return await models.get_user(uid)
		except (OSError, sqlite3.OperationalError):
			if delay == .3:
				raise
	return None

async def check(event: Event) -> None:
	try:
		await authorize(event)
	except events.StopPropagation:
		raise
	except Exception as exc:
		logging.warning('Access denied: %s', type(exc).__name__)
		raise events.StopPropagation from None

def inline_answer(event: Event) -> bool:
	"""البند 183: زر التأكيد داخل المحادثة. صاحبه يُفحص عند الضغط، ولا يُراسل غيره."""
	if getattr(event, 'via_inline', False) is not True:
		return False
	if not event.data.startswith(b'ask_'):
		raise events.StopPropagation
	return True

async def authorize(event: Event) -> None:
	from managers import button_features, permissions, recovery
	if inline_answer(event) and not recovery.maintenance:
		return
	if recovery.maintenance or not event.is_private or getattr(event, 'out', False):
		raise events.StopPropagation
	user_id = event.sender_id
	try:
		user = await membership(user_id)
	except Exception:
		await event.respond(i18n.text(user_id, 'start.access_retry'))
		raise events.StopPropagation from None
	if user and user['is_approved'] and not user['is_paused']:
		feature = button_features.bot_feature(event)
		if feature and not await permissions.require(user_id, feature):
			if getattr(event, 'data', None) is None:
				set_state(user_id, None)
			else:
				await event.answer()
			raise events.StopPropagation
		return
	set_state(user_id, None)
	paused = user and user['is_paused']
	if not paused and getattr(event, 'raw_text', '') == '/start':
		return
	if getattr(event, 'data', None) == b'close_notif':
		return
	if getattr(event, 'data', None) is not None:
		await event.answer()
	text = i18n.text(user_id, 'start.paused' if paused else 'start.inactive')
	buttons = contact_button(user_id, 'permissions.contact')
	await send_or_edit(event, event.client, text, buttons)
	raise events.StopPropagation

def register_access(bot: Client) -> None:
	bot.add_event_handler(check, events.NewMessage())
	bot.add_event_handler(check, events.CallbackQuery())
