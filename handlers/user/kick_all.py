import asyncio
import logging
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from telethon import Button
from telethon.errors import ChatAdminRequiredError
from telethon.tl.types import Channel, ChannelParticipantCreator, ChannelParticipantsAdmins, ChannelParticipantsBots, Chat, ChatParticipant, ChatParticipantCreator

from handlers.user import confirmation, redo
from handlers.user.kick_sweep import Bar, Sweep
from managers import limits, notices, process_manager, session_manager
from utils import links
from utils import localization as i18n
from utils.kinds import Client, Event
from utils.ui import discard, send_notification


async def finish(user_id: int, status: Any, text: str) -> None:
	if status:
		try:
			buttons = [[Button.inline(i18n.text(user_id, 'delete.close_btn'), b'close_notif')]]
			await status.edit(text, buttons=buttons, **links.options(text))
			notices.retitle(user_id, status.id, text)
			return
		except Exception:
			pass
	await send_notification(user_id, text, group='kick')

async def permitted(client: Client, chat: Any, me: Any) -> bool:
	# البند 145: فحص واحد للصلاحية قبل البدء وقبل المحاولة الثانية.
	perms = await client.get_permissions(chat, me)
	return perms.is_creator or getattr(perms, 'ban_users', False)


async def member_count(client: Client, chat: Any, fallback: int | str) -> int | str:
	# البند 145: يُقرأ العدد قبل التنفيذ وبعد التقرير بالأرقام. بيانات المحادثة لا تحمله غالبًا، فيُطلب من قائمة الأعضاء.
	for read in (lambda: read_total(client, chat), lambda: read_entity(client, chat)):
		try:
			count = await read()
		except Exception:
			continue
		if type(count) is int and count >= 0:
			return count
	return fallback


async def read_total(client: Client, chat: Any) -> Any:
	return (await client.get_participants(chat, limit=0)).total


async def read_entity(client: Client, chat: Any) -> Any:
	return (await client.get_entity(chat)).participants_count


async def permission_entry(db_user_id: int, client: Client, chat: Any) -> Any:
	# R17: فحص واحد قبل البدء؛ الفشل يرسل رسالة المنع ولا يبدأ شيئاً.
	try:
		me = await client.get_me()
		has_perm = await permitted(client, chat, me)
	except Exception as exc:
		if not isinstance(exc, ChatAdminRequiredError):
			logging.error("Kickall permission check error: %s", type(exc).__name__)
		await send_notification(db_user_id, i18n.text(db_user_id, "kickall.no_permission"), group='kick')
		return None
	if not has_perm:
		await send_notification(db_user_id, i18n.text(db_user_id, "kickall.no_permission"), group='kick')
		return None
	return me


def demotable(person: Any, rights: Any) -> bool:
	# البند 183: المالك ينزّل الجميع، والمشرف ينزّل من يسمح له تيليجرام بتعديله فقط.
	return rights.is_creator or bool(getattr(rights, 'add_admins', False) and getattr(person.participant, 'can_edit', False))


async def plan_admins(client: Client, chat: Any, me: Any) -> tuple[list[Any], set[int]]:
	"""يعيد المشرفين الذين يُنزّلون أولًا، ومعرّفات من يُتخطّون."""
	rights = await client.get_permissions(chat, me)
	people = await limits.patient(lambda: client.get_participants(chat, filter=ChannelParticipantsAdmins()))
	lower, skip = [], set()
	for person in people:
		# المجموعة العادية تعيد كل أعضائها هنا.
		if person.id == me.id or person.bot or isinstance(person.participant, ChatParticipant):
			continue
		if isinstance(person.participant, (ChannelParticipantCreator, ChatParticipantCreator)) or not demotable(person, rights):
			skip.add(person.id)
		elif isinstance(chat, Channel):
			lower.append(person)
	return lower, skip


async def bots(client: Client, chat: Any) -> int:
	try:
		return (await client.get_participants(chat, limit=0, filter=ChannelParticipantsBots())).total
	except Exception:
		return 0


async def halted(uid: int, status: Any, chat_id: int, name: str, sweep: Any, total: Any, stop: Any) -> None:
	"""البندان 181 و182: إشعار واحد بالعدد والسبب يحل محل رسالة التقدم."""
	text = i18n.text(uid, 'kickall.stopped_report', chat=name, kicked=sweep.kicked, total=total, reason=stop.text(uid))
	if stop.reason == 'kick_rights':
		return await finish(uid, status, text)

	def rows(seconds: int = 0) -> list[list[Any]]:
		return redo.buttons(uid, chat_id, again, seconds, sweep.chat)

	async def again(client: Client) -> None:
		await process_manager.start(uid, chat_id, 'kick', resume(client, uid, chat_id, name, rows))
	await send_notification(uid, text, urgent=True, rows=rows(stop.seconds), group='kick', chat_id=chat_id)
	if status:
		await discard(status)
	return None


async def resume(client: Client, uid: int, chat_id: int, name: str, rows: Callable[[], list[list[Any]]]) -> None:
	try:
		chat = await limits.patient(lambda: client.get_entity(chat_id))
	except Exception as exc:
		return await redo.unreachable(uid, chat_id, name, exc, rows, 'kick')

	async def get_chat() -> Any:
		return chat
	await handle_kickall(SimpleNamespace(client=client, chat_id=chat_id, get_chat=get_chat), uid, confirmed=True)
	return None


async def execute(uid: int, chat_id: int, status: Any, sweep: Any, lower: list[Any], name: str, total: int | str) -> None:
	bar = Bar(uid, status, name, total)
	if lower:
		await bar.demoting(len(lower))
		await sweep.demote(lower)
	await bar.kicking()
	await sweep.run(bar.kicking)
	after = await member_count(sweep.client, sweep.chat, "?")
	await finish(uid, status, i18n.text(uid, "kickall.done", chat=name, kicked=sweep.kicked, skipped=sweep.skipped, before=total, after=after))


async def supervise(uid: int, chat_id: int, status: Any, sweep: Any, lower: list[Any], name: str, total: int | str) -> None:
	try:
		await execute(uid, chat_id, status, sweep, lower, name, total)
	except limits.Stopped as stop:
		await halted(uid, status, chat_id, name, sweep, total, stop)
	except asyncio.CancelledError:
		if asyncio.current_task() in process_manager.silent:
			if status:
				await discard(status)
		elif not limits.online(sweep.client):
			await halted(uid, status, chat_id, name, sweep, total, limits.Stopped('offline'))
		else:
			await finish(uid, status, i18n.text(uid, "kickall.stopped", chat=name, kicked=sweep.kicked, skipped=sweep.skipped, total=total))
		raise
	except Exception as e:
		logging.error("Removal failed: %s", type(e).__name__)
		await finish(uid, status, i18n.text(uid, 'kickall.error', error=type(e).__name__))


async def handle_kickall(event: Event, db_user_id: int, confirmed: bool = False) -> None:
	client = event.client
	chat = await event.get_chat()
	if not isinstance(chat, (Channel, Chat)):
		return
	me = await permission_entry(db_user_id, client, chat)
	if me is None:
		return
	name = links.named(chat, getattr(chat, "title", str(event.chat_id)))
	total = await member_count(client, chat, getattr(chat, "participants_count", None) or "?")
	try:
		lower, skip = await plan_admins(client, chat, me)
	except Exception as exc:
		logging.warning('Admin list unavailable: %s', type(exc).__name__)
		lower, skip = [], None
	if confirmed:
		status = await send_notification(db_user_id, i18n.text(db_user_id, "kickall.started", chat=name), group='kick', chat_id=event.chat_id)
	else:
		kept = len(skip or ())
		count = max(0, total - 1 - kept - await bots(client, chat)) if isinstance(total, int) else total
		question = i18n.text(db_user_id, 'kickall.confirm', chat=name, count=count, skipped='?' if skip is None else kept)
		status = await confirmation.in_bot(db_user_id, question, keep=True)
		if not status:
			return
		await notices.replace(session_manager.bot_client, db_user_id, 'kick', status, question, event.chat_id)
	await supervise(db_user_id, event.chat_id, status, Sweep(client, chat, me.id, skip or ()), lower, name, total)
