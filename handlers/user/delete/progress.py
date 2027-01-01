import asyncio
from typing import Any

from telethon import events, types

import config
from utils import localization as i18n
from utils.kinds import Client, Event


class Progress:
	def __init__(self, name: str, chat_id: int) -> None:
		self.name = name
		self.chat_id = chat_id
		self.chat: Any = None
		self.channel = False
		self.deleted = 0
		self.unknown = 0
		self.pending: dict[Any, Any] = {}
		self.excluded = 0
		self.reason = ''
		self.sent = False
		self.stop = None
		self.units = 0
		self.lowest = None
		self.unit_of: dict[Any, Any] = {}
		self.unit_members: dict[Any, Any] = {}

	async def update(self, event: Event) -> None:
		if event.chat_id != self.chat_id and (self.channel or event.chat_id is not None):
			return
		self.deleted += self.discard(event.deleted_ids)

	def discard(self, ids: list[int]) -> int:
		# البند 114: الألبوم عنصر واحد في التقرير، والتفصيل بالرسائل يبقى داخلياً.
		count = 0
		for mid in ids:
			block, offset = divmod(mid, 1024)
			mask = self.pending.get(block, 0)
			bit = 1 << offset
			if mask & bit:
				if mask == bit:
					del self.pending[block]
				else:
					self.pending[block] = mask ^ bit
				if self.clear(mid):
					count += 1
		self.unknown -= count
		return count

	def clear(self, mid: int) -> bool:
		unit = self.unit_of.get(mid, ('m', mid))
		members = self.unit_members.get(unit)
		if members is None:
			return True
		members.discard(mid)
		if members:
			return False
		self.unit_members.pop(unit, None)
		return True

	def begin(self, ids: list[int], units: dict[int, Any] | None = None) -> None:
		units = units or {}
		for mid in ids:
			unit = units.get(mid, ('m', mid))
			self.unit_of[mid] = unit
			self.unit_members.setdefault(unit, set()).add(mid)
			block, offset = divmod(mid, 1024)
			mask = self.pending.get(block, 0)
			bit = 1 << offset
			if not mask & bit:
				self.pending[block] = mask | bit
		self.unknown = len(self.unit_members)

	def passed(self, batch: list[tuple[int | None, list[Any]]]) -> None:
		# البند 182: أين وصل التنفيذ، فتكمل الإعادة الباقي وحده.
		self.units += len(batch)
		self.lowest = min(batch[-1][1])

	def halt(self, stop: Any) -> None:
		self.reason = 'delete.limit'
		self.stop = stop

	async def settle(self, seconds: float | None = None) -> None:
		seconds = config.DELETE_CONFIRM_WAIT if seconds is None else seconds
		if seconds <= 0:
			return
		end = asyncio.get_running_loop().time() + seconds
		while self.unknown and asyncio.get_running_loop().time() < end:  # noqa: ASYNC110 - المهلة قصيرة والفحص كل عُشر ثانية
			await asyncio.sleep(0.1)

	def attach(self, client: Client, chat: Any) -> None:
		self.channel = isinstance(chat, types.Channel)
		if hasattr(client, 'add_event_handler'):
			client.add_event_handler(self.update, events.MessageDeleted())

	def detach(self, client: Client) -> None:
		if hasattr(client, 'remove_event_handler'):
			client.remove_event_handler(self.update, events.MessageDeleted)

	def summary(self, stopped: bool = False, user_id: int | None = None) -> str:
		unknown = self.unknown
		if stopped:
			key = 'delete.stopped'
		elif self.reason:
			if self.reason == 'delete.refused':
				return i18n.text(user_id, 'delete.refused')
			if self.reason == 'delete.permission' and not self.deleted and not unknown:
				return i18n.text(user_id, self.reason)
			key = 'delete.unverified' if self.reason == 'delete.permission' else self.reason
		elif not self.deleted and not unknown:
			key = 'delete.excluded' if self.excluded else 'delete.empty'
		else:
			key = 'delete.done'
		title = i18n.text(user_id, key)
		name = i18n.text(user_id, 'delete.saved_messages') if user_id is not None and self.chat_id == user_id else self.name
		text = i18n.text(user_id, 'delete.summary', title=title, chat=name)
		if self.deleted or (stopped and not unknown):
			text += ' ' + i18n.text(user_id, 'delete.confirmed', count=self.deleted)
		if unknown:
			text += ' ' + i18n.text(user_id, 'delete.unknown', count=unknown)
		if self.stop and not stopped:
			text += ' ' + self.stop.text(user_id) + '.'
		return text
