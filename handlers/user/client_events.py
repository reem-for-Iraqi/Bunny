import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Callable
from functools import partial
from typing import Any

from telethon import events, types
from telethon.errors.rpcerrorlist import AuthKeyDuplicatedError

import config
from database import models
from handlers.user import command_router
from managers import event_info, permissions, process_manager
from utils.kinds import Client, Event

handlers = process_manager.handlers
in_flight = process_manager.in_flight
dispatch = process_manager.dispatch
cancel_handlers = process_manager.cancel_handlers
# البند 128: هذا الملف يملك ذاكرة الأحداث (seen) وألبومات الوارد الجارية (albums)،
# ويُنظّفها بنفسه عند التجاوز؛ ولا يملك طوابير الكتم ولا مهام الحساب.
seen: OrderedDict[Any, Any] = OrderedDict()

def forget_account(uid: int) -> None:
	# R04: لا يكمل ألبوم مؤجل ولا حارس تكرار بعد إيقاف الجلسة أو إزالة الحساب.
	for key in list(albums):
		if key[0] == uid:
			albums.pop(key, None)
	for key in list(seen):
		if key[0] == uid:
			seen.pop(key, None)


def duplicate(event: Event, uid: int) -> bool:
	# البند 139: حارس بالمعرّف للوارد والصادر معاً، فلا يُعاد معالجة الحدث نفسه بعد إعادة الاتصال.
	mid = getattr(getattr(event, 'message', None), 'id', None)
	if not mid:
		return False
	key = uid, event.chat_id, mid
	now = time.monotonic()
	if seen.get(key, 0) > now:
		return True
	seen[key] = now + 600
	seen.move_to_end(key)
	if len(seen) > 8192:
		seen.popitem(last=False)
	return False

async def user_message_handler(event: Event, db_user_id: int) -> None:
	if event_info.bot_id is not None and event.chat_id == event_info.bot_id:
		return
	with process_manager.track_handler(db_user_id):
		await handle_session_event(event, db_user_id)

async def handle_session_event(event: Event, db_user_id: int) -> None:
	try:
		from managers import session_manager
		if session_manager.clients.get(db_user_id) is not event.client or db_user_id in process_manager.blocked:
			return
		if await models.allowed(db_user_id) and not duplicate(event, db_user_id):
			await _handle_message(event, db_user_id)
	except AuthKeyDuplicatedError as exc:
		logging.error(f"AuthKeyDuplicatedError in handler for user {db_user_id}, stopping session...")
		from managers import session_manager
		session_manager.retire(db_user_id, exc)
	except Exception as e:
		logging.error(f"Unhandled error in handler for user {db_user_id}: {type(e).__name__}")

# Swap the shared dispatch table on policy changes, not inside sending loops.
owner_hooks: dict[Any, Any] = {}
member_hooks: dict[Any, Any] = {}


def refresh_hooks() -> None:
	from handlers.user.block_transfer import check_block_transfer
	from handlers.user.monitor_notices import check_and_notify_monitored_message
	from handlers.user.mute_incoming import process_mute_incoming
	owner_hooks.update(transfer=check_block_transfer, monitor=check_and_notify_monitored_message,
		mute=process_mute_incoming)
	member_hooks.clear()
	member_hooks.update((key, fn) for key, fn in owner_hooks.items() if key not in permissions.restricted)
	if 'mute' in member_hooks and 'mute_reply' in permissions.restricted:
		member_hooks['mute'] = partial(process_mute_incoming, reply_enabled=False)


def mute_hook(uid: int, hooks: dict) -> Callable[..., Any]:
	# R04: منع mute_reply فردياً لا يوقف الحذف المصرّح؛ يُطفأ الرد وحده لهذا الحساب.
	handler = hooks['mute']
	if uid != config.OWNER_ID and not permissions.allowed(uid, 'mute_reply'):
		return partial(handler, reply_enabled=False)
	return handler


ALBUM_DELAY = 0.4
albums: dict[Any, Any] = {}
flushing: set[Any] = set()


class AlbumEvent:
	# البند 89: ألبوم واحد يُعالَج كرسالة واحدة، وحذفه يحذف كل أجزائه.
	def __init__(self, parts: list[Any]) -> None:
		self.parts = parts
		self.message = parts[0].message

	async def delete(self) -> None:
		failure = None
		for part in self.parts:
			try:
				await part.delete()
			except Exception as e:
				logging.warning("Album part delete failed: %s", type(e).__name__)
				failure = failure or e
		if failure is not None:
			raise failure

	def __getattr__(self, name: str) -> Any:
		return getattr(self.parts[0], name)


async def buffer_album(event: Event, db_user_id: int, grouped_id: int) -> None:
	key = (db_user_id, event.chat_id, grouped_id)
	if key not in albums:
		if len(albums) > 1024:
			albums.pop(next(iter(albums)))
		albums[key] = []
		task = asyncio.create_task(flush_album(key))
		flushing.add(task)
		task.add_done_callback(flushing.discard)
	albums[key].append(event)


async def flush_album(key: tuple) -> None:
	await asyncio.sleep(ALBUM_DELAY)
	parts = albums.pop(key, None)
	if not parts:
		return
	# R11: يُعاد فحص الجلسة والسياسة بعد التجميع، فلا يُستهلك ألبوم حساب أُوقف أو استُبدل عميله.
	from managers import session_manager
	current = session_manager.clients.get(key[0])
	if key[0] != config.OWNER_ID and (key[0] in process_manager.blocked or (current is not None and current is not parts[0].client)):
		return
	if not owner_hooks:
		refresh_hooks()
	with process_manager.track_handler(key[0]):
		await route_message(AlbumEvent(sorted(parts, key=lambda part: part.id or 0)), key[0], owner_hooks if key[0] == config.OWNER_ID else member_hooks)


async def _handle_message(event: Event, db_user_id: int) -> None:
	if event_info.bot_message(event):
		return
	if not owner_hooks:
		refresh_hooks()
	hooks = owner_hooks if db_user_id == config.OWNER_ID else member_hooks
	# البند 89: أجزاء الألبوم تُجمَّع قبل قرار الرد والاستهلاك؛ الوسائط المستقلة لا تُجمَّع.
	inbound = event_info.classify(event)
	if inbound.grouped_id is not None:
		await buffer_album(event, db_user_id, inbound.grouped_id)
		return
	await route_message(event, db_user_id, hooks)


async def route_message(event: Event, db_user_id: int, hooks: dict) -> None:
	chat_id = event.chat_id
	inbound = event_info.classify(event)
	if inbound.forwarded:
		if not inbound.outgoing and 'mute' in hooks:
			await dispatch(db_user_id, 'mute', mute_hook(db_user_id, hooks), event, db_user_id)
		return

	# البند 99: وصول رسالة جديدة من الشخص يعيد مسار الرد بعد التحول إلى المنشن.
	from handlers.user import reply_target
	reply_target.arrived(db_user_id, chat_id, inbound.identity, getattr(event.message, 'id', None))
	# البند 98: مرجع الرد يُسجَّل من الحدث نفسه، فلا جلب عند كل إرسال.
	reply_target.remember(db_user_id, chat_id, getattr(event.message, 'id', None), inbound.identity)
	if 'transfer' in hooks and await dispatch(db_user_id, 'transfer', hooks['transfer'], event, db_user_id):
		return
	if 'monitor' in hooks:
		await dispatch(db_user_id, 'monitor', hooks['monitor'], event, db_user_id)

	if inbound.outgoing or inbound.sender_id == db_user_id:
		await command_router.outgoing(event, db_user_id)
		return
	if 'mute' in hooks and await dispatch(db_user_id, 'mute', mute_hook(db_user_id, hooks), event, db_user_id):
		return
	from handlers.user.interaction_reply import InteractionState, process_interaction_reply
	if isinstance(process_manager.process_for(db_user_id, chat_id), InteractionState):
		await process_interaction_reply(event, db_user_id)


def register_user_client_handlers(client: Client, db_user_id: int) -> None:
	if getattr(client, '_bunny_bound', False):
		return
	handler = partial(user_message_handler, db_user_id=db_user_id)
	client.add_event_handler(handler, events.NewMessage)
	# البند 87: حدث الترقية الرسمي ينقل سجلات الكتم فوراً.
	client.add_event_handler(partial(deleted_handler, db_user_id=db_user_id), events.MessageDeleted)
	# R05: رسالة الترقية خدمة (MessageService)، فلا يبنيها ChatAction ولا NewMessage؛
	# يُلتقط التحديث الخام بمرشّح ضيّق على إجراء الترقية الرسمي وحده.
	client.add_event_handler(partial(migration_handler, db_user_id=db_user_id),
		events.Raw([types.UpdateNewMessage, types.UpdateNewChannelMessage],
			func=lambda update: isinstance(getattr(getattr(update, 'message', None), 'action', None), types.MessageActionChatMigrateTo)))
	client._bunny_bound = True


async def deleted_handler(event: Event, db_user_id: int) -> None:
	# البند 98: حذف الرسالة الأصلية يُبطل مرجع الرد المخزَّن، فيرجع الإرسال إلى المنشن.
	from handlers.user import reply_target
	reply_target.forget(db_user_id, event.chat_id, getattr(event, 'deleted_ids', None))


async def migration_handler(update: Any, db_user_id: int) -> None:
	try:
		from telethon import utils

		from handlers.user.mute import migrate_muted_chat, upgraded_chat_id
		message = getattr(update, 'message', None)
		action = getattr(message, 'action', None)
		# R05: لا ترحيل إلا من إجراء الترقية الرسمي على المجموعة القديمة نفسها.
		if not isinstance(action, types.MessageActionChatMigrateTo) or action.channel_id is None:
			return
		peer = getattr(message, 'peer_id', None)
		if peer is None:
			return
		await migrate_muted_chat(db_user_id, utils.get_peer_id(peer), upgraded_chat_id(action.channel_id))
	except Exception as exc:
		logging.warning('Mute migration failed: %s', type(exc).__name__)
