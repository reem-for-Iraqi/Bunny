import asyncio
import logging
from contextlib import aclosing
from dataclasses import dataclass, replace
from typing import Any

from telethon import types

from database import exclusions
from handlers.user import confirmation, redo
from handlers.user.delete import scan
from managers import limits, permissions, process_manager
from utils import localization as i18n
from utils.kinds import Client, Event
from utils.ui import discard, send_notification

from .checks import get_chat_info, has_delete_permission, resolve_message_group
from .engine import batches, execute_delete_units
from .progress import Progress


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


async def admit(event: Event, chat: Any, own: bool, cmd_id: int | None) -> None:
	if not cmd_id:
		return
	if not await has_delete_permission(event.client, chat, event.chat_id, own):
		raise Refused('delete.permission')
	await discard(event, 'Command message')


async def full_allowed(client: Client, chat_id: int, user_id: int, scope: Scope) -> bool:
	# حذف السجل بأمره المباشر فُحصت صلاحيته عند الأمر، ورسائل شخص واحد ليست سجلًا.
	if scope.own or scope.from_user is not None or scope.whole():
		return True
	if scope.count is None:
		partial = not await scan.covers_all(client, chat_id, scope.low, scope.high, scope.cmd_id, scope.topic)
	else:
		partial = await scan.history_state(client, chat_id, scope.count, scope.high, scope.cmd_id, scope.topic) == 'smaller'
	if partial:
		return True
	process_manager.tag('delete_all')
	return await permissions.require(user_id, 'delete_all')


async def whole_total(client: Client, chat_id: int, topic: int | None) -> int:
	options = {'reply_to': topic} if topic is not None else {}
	return (await client.get_messages(chat_id, limit=0, **options)).total


async def measure(client: Client, chat_id: int, scope: Scope) -> tuple[int, int, str | None]:
	"""عدد ما سيُحذف ودقته، وعدد المستثنى ضمن النطاق نفسه."""
	async with exclusions.shared(chat_id) as entry:
		_, ids, groups = entry
		# تيليجرام لا يعطي عدد رسائل «عام» وحده، فتُعدّ بالقراءة.
		if scope.whole() and scope.topic != scan.GENERAL:
			total = await whole_total(client, chat_id, scope.topic)
			# استثناءات لرسائل اختفت قد تساوي العدد أو تزيد عليه، فيُعدّ الموجود فعلًا بدل اعتباره صفرًا.
			if total > len(ids):
				return total - len(ids), len(ids), 'about'
		found = kept = scanned = 0
		async with aclosing(scope.messages(client, chat_id)) as rows, aclosing(batches(rows, scope.count)) as stream:
			async for batch in stream:
				blocked = sum(gid in groups or not ids.isdisjoint(unit) for gid, unit in batch)
				kept += blocked
				found += len(batch) - blocked
				scanned += sum(len(unit) for _, unit in batch)
				if scanned >= scan.PREVIEW_LIMIT:
					if scope.count is None:
						return found, kept, 'more_than'
					return scope.count - kept, kept, 'about'
	return found, kept, None


async def confirmed(client: Client, chat_id: int, user_id: int, name: str, scope: Scope) -> bool:
	"""البند 183: سؤال داخل المحادثة قبل أي حذف يشمل رسائل الآخرين."""
	if scope.own:
		return True
	count, excluded, accuracy = await measure(client, chat_id, scope)
	if not count:
		return True
	amount = i18n.text(user_id, 'delete.' + accuracy, count=count) if accuracy else count
	key = 'delete.confirm_user' if scope.person else 'delete.confirm'
	text = i18n.text(user_id, key, chat=name, count=amount, excluded=excluded, person=scope.person)
	return await confirmation.in_chat(user_id, client, chat_id, text, scope.topic if scope.topic != scan.GENERAL else None)


def redo_rows(user_id: int, chat_id: int, scope: Scope, stop: Any, ask: bool = False) -> list[list[Any]]:
	# الإعادة تحمل الصلاحيات نفسها التي بدأ بها العمل، وتُفحص كلها من جديد.
	features = process_manager.features_by_task.get(asyncio.current_task()) or ('delete_all',)

	async def again(client: Client) -> None:
		work = resume(client, chat_id, user_id, scope, features[1:], ask)
		await process_manager.start(user_id, chat_id, 'delete', work, feature=features[0])
	return redo.buttons(user_id, chat_id, again, stop.seconds)


def label(client_chat: Any, chat_id: int) -> str:
	return getattr(client_chat, 'title', None) or str(chat_id)


def begin(name: str, chat_id: int) -> Any:
	progress = Progress(name, chat_id)
	asyncio.current_task().delete_progress = progress
	return progress


async def execute(client: Client, chat: Any, chat_id: int, user_id: int, scope: Scope, progress: Any) -> None:
	def again(state: Any) -> list[list[Any]]:
		return redo_rows(user_id, chat_id, scope.rest(state), state.stop)
	async with aclosing(scope.messages(client, chat_id)) as messages:
		await execute_delete_units(client, chat, chat_id, user_id, progress, messages, scope.count, scope.own, again)


async def resume(client: Client, chat_id: int, user_id: int, scope: Scope, features: tuple[str, ...] = (), ask: bool = False) -> None:
	# البند 182: الإعادة تكمل النطاق نفسه ولا تسأل مرة ثانية، إلا إذا وقع التوقف قبل جواب السؤال الأول.
	for name in features:
		process_manager.tag(name)
		if not await permissions.require(user_id, name):
			return
	progress = begin(str(chat_id), chat_id)
	try:
		chat, progress.name = await get_chat_info(client, chat_id)
		if ask and not await agreed(client, chat_id, user_id, progress.name, scope):
			return
		ask = False
		await execute(client, chat, chat_id, user_id, scope, progress)
	except limits.Stopped as stop:
		await waiting(user_id, chat_id, scope, progress, stop, ask)
	except Exception as e:
		logging.warning("History unavailable: %s", type(e).__name__)
		await send_notification(user_id, i18n.text(user_id, 'delete.failed'), group='delete')


async def waiting(user_id: int, chat_id: int, scope: Scope | None, progress: Any, stop: Any, ask: bool = True) -> None:
	# انتظار طويل قبل أول حذف: إشعار واحد بالمدة، ومعه زر الإعادة إن اكتمل النطاق.
	progress.halt(stop)
	progress.sent = True
	extra: dict[str, Any] = {'rows': redo_rows(user_id, chat_id, scope, stop, ask)} if scope else {}
	await send_notification(user_id, progress.summary(user_id=user_id), group='delete', chat_id=chat_id, **extra)


async def approve(client: Client, chat_id: int, user_id: int, name: str, scope: Scope) -> bool:
	# لم يبدأ شيء بعد، فإيقاف السؤال لا يحتاج تقريرًا.
	task = asyncio.current_task()
	task.stop_reported = True
	approved = await confirmed(client, chat_id, user_id, name, scope)
	task.stop_reported = False
	return approved


async def agreed(client: Client, chat_id: int, user_id: int, name: str, scope: Scope) -> bool:
	return await full_allowed(client, chat_id, user_id, scope) and await approve(client, chat_id, user_id, name, scope)


async def run_delete(event: Event, user_id: int, count: int | None, cmd_id: int | None, own: bool = False, edges: tuple[Any, ...] | None = None, start: int | None = None, target_id: int | None = None, person: str = '') -> Any:
	chat_id, client = event.chat_id, event.client
	progress = begin(label(getattr(event, 'chat', None), chat_id), chat_id)
	scope, ask = None, True
	try:
		chat, progress.name = await get_chat_info(client, chat_id)
	except limits.Stopped as stop:
		return await waiting(user_id, chat_id, scope, progress, stop)
	except Exception:
		return await send_notification(user_id, i18n.text(user_id, 'delete.permission'), group='delete')
	try:
		await admit(event, chat, own, cmd_id)
		scope = await build_scope(event, chat, count, cmd_id, own, edges, start, target_id, person)
		if await agreed(client, chat_id, user_id, progress.name, scope):
			ask = False
			await execute(client, chat, chat_id, user_id, scope, progress)
	except Refused as exc:
		await send_notification(user_id, i18n.text(user_id, str(exc)), group='delete')
	except limits.Stopped as stop:
		await waiting(user_id, chat_id, scope, progress, stop, ask)
	except Exception as e:
		logging.warning("History unavailable: %s", type(e).__name__)
		await send_notification(user_id, i18n.text(user_id, 'delete.album') if edges else i18n.text(user_id, 'delete.failed'), group='delete')

async def handle_delete_messages(event: Event, db_user_id: int, count: int | None = None, cmd_msg_id: int | None = None, start: int | None = None) -> None:
	await run_delete(event, db_user_id, count, cmd_msg_id, start=start)

async def handle_delete_range(event: Event, db_user_id: int, start_id: int | None, end_id: int, cmd_msg_id: int | None = None) -> None:
	await run_delete(event, db_user_id, None, cmd_msg_id, edges=(start_id, end_id))

async def handle_delete_person(event: Event, db_user_id: int, target_id: int, person: str, count: int | None, cmd_msg_id: int) -> None:
	await run_delete(event, db_user_id, count, cmd_msg_id, target_id=target_id, person=person)

async def handle_delete_my_messages(event: Event, db_user_id: int, count: int | None = None, cmd_msg_id: int | None = None, start: None = None) -> None:
	await run_delete(event, db_user_id, count, cmd_msg_id, own=True, start=start)
