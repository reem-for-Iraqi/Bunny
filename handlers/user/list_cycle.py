"""دورة قراءة القائمة وتكرارها."""
import asyncio
import random
from collections import deque
from typing import Any

from database import models
from handlers.user import list_items
from managers import permissions
from utils.kinds import Client, Settings


class ListCycle(deque):
	"""A private cursor over one snapshot. Refresh only at a cycle boundary."""
	def __init__(self, items: list[Any] | str | tuple[Any, ...], ready: int = False, *, list_id: int | None = None, shuffle: int = False) -> None:
		super().__init__()
		self.list_id = list_id
		self.ready = ready
		self.version = models.list_version(list_id)
		self.source = tuple(items)
		self.last = None
		self.waiting = False
		self.begin(shuffle)

	def begin(self, shuffle: int) -> None:
		order = list(self.source)
		if shuffle and order:
			random.shuffle(order)
			if order[0] == self.last:
				for i, item in enumerate(order):
					if item != self.last:
						order[0], order[i] = item, order[0]
						break
		self.extend(order)

	async def refresh(self, uid: int | None) -> bool:
		version = models.list_version(self.list_id)
		if self.version is not version:
			row = await models.get_list(self.list_id, uid)
			if not row:
				return False
			self.version = version
			self.source = tuple(list_items.stored_items(row['content']))
			self.ready = row['is_ready']
		return not self.ready or permissions.allowed(uid, 'ready')

	async def preferences(self, uid: int | None, settings: Settings | None = None) -> dict[str, Any] | None:
		if not self.list_id or not permissions.allowed(uid, 'repeat_list'):
			return None
		if settings is None:
			settings = await models.get_settings(uid)
		if settings and settings.get('repeat_list') and permissions.allowed(uid, 'repeat_list'):
			return settings
		return None

	async def end_reply(self, uid: int, client: Client) -> None:
		list_items.drop_unavailable(self, client)
		if not self and not asyncio.current_task().cancelling():
			self.waiting = bool(await self.preferences(uid))
			if not self.waiting:
				self.finish()

	async def prepare_reply(self, uid: int | None, client: Client, settings: Settings | None = None) -> bool:
		# A reply cycle starts only on the next eligible incoming event.
		if self.waiting:
			self.waiting = False
			if not await self.advance(uid, client, settings):
				self.finish()
		list_items.drop_unavailable(self, client)
		return bool(self)

	async def advance(self, uid: int | None, client: Client, settings: Settings | None = None) -> bool:
		settings = await self.preferences(uid, settings)
		if not settings or not await self.refresh(uid):
			return False
		if not permissions.allowed(uid, 'repeat_list'):
			return False
		self.source = tuple(item for item in self.source if list_items.available(item, client) and not list_items.too_long(item))
		self.begin(settings['random_send'])
		return bool(self)

	def finish(self) -> None:
		self.waiting = False
		self.clear()
		self.source = ()
		self.last = None
