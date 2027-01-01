"""نطاق الحذف: ما يُحذف بالضبط ومن أين يُقرأ."""
from dataclasses import dataclass, replace
from typing import Any

from telethon import types

from handlers.user.delete import scan
from utils.kinds import Client, Event

from .checks import resolve_message_group


class Refused(Exception):
	"""The reason is already a message key."""


@dataclass(frozen=True)
class Scope:
	"""ما يُحذف بالضبط. المعاينة والتنفيذ والإعادة تقرأ النطاق نفسه."""
	count: int | None
	own: bool
	low: int = 0
	high: int = 0
	cmd_id: int | None = None
	topic: int | None = None
	from_user: object = None
	person: str = ''

	def messages(self, client: Client, chat_id: int) -> Any:
		return scan.messages_in_range(client, chat_id, self.low, self.high, self.cmd_id, self.own, self.topic, self.from_user)

	def whole(self) -> bool:
		return self.count is None and not self.low and self.from_user is None

	def rest(self, progress: Any) -> "Scope":
		high = self.high if progress.lowest is None else progress.lowest
		return replace(self, high=high, count=self.count if self.count is None else max(0, self.count - progress.units))


async def edge_bounds(client: Client, chat_id: int, edges: tuple[int, int], cmd_id: int | None) -> tuple[int, int]:
	start, end = sorted(edges)
	low, high = start, end + 1
	if start != cmd_id:
		ids, _ = await resolve_message_group(client, chat_id, start, boundary=True)
		low = min(ids)
	if end != cmd_id:
		ids, _ = await resolve_message_group(client, chat_id, end, boundary=True)
		high = max(ids) + 1
	return low, high


def scope_source(event: Event, chat: Any, own: bool, target_id: int | None) -> tuple[int | None, int | str | None]:
	"""الموضوع والمرسل اللذان يقيدان القراءة."""
	if getattr(chat, 'forum', False):
		return scan.message_topic(event.message) or scan.GENERAL, None if own else target_id
	if own:
		return None, 'me' if isinstance(chat, (types.Channel, types.Chat)) else None
	return None, target_id or None


async def build_scope(event: Event, chat: Any, count: int | None, cmd_id: int | None, own: bool, edges: tuple[int, int] | None, start: int | None, target_id: int | None, person: str = '') -> Scope:
	low, high = 0, cmd_id or 0
	if start:
		# قرار المالك 31 ديسمبر 2026: الرسالة المردود عليها تُحذف أيضاً، فالحدّ شامل لها.
		high = start + 1
	if edges:
		low, high = await edge_bounds(event.client, event.chat_id, edges, cmd_id)
	topic, from_user = scope_source(event, chat, own, target_id)
	return Scope(count, own, low, high, cmd_id, topic, from_user, person)
