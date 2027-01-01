import logging
from functools import partial
from collections import OrderedDict
import time
import asyncio
from managers.keywords import conflicts, normalize, accepts, ambiguous
from telethon import events, types
from telethon.errors.rpcerrorlist import AuthKeyDuplicatedError
from database import models
from managers import process_manager, permissions
import config

handlers = process_manager.handlers
in_flight = process_manager.in_flight
dispatch = process_manager.dispatch
cancel_handlers = process_manager.cancel_handlers
bot_id = None
# البند 128: هذا الملف يملك ذاكرة الأحداث (seen) وألبومات الوارد الجارية (albums)،
# ويُنظّفها بنفسه عند التجاوز؛ ولا يملك طوابير الكتم ولا مهام الحساب.
seen = OrderedDict()

def forget_account(uid: int):
	# R04: لا يكمل ألبوم مؤجل ولا حارس تكرار بعد إيقاف الجلسة أو إزالة الحساب.
	for key in list(albums):
		if key[0] == uid:
			albums.pop(key, None)
	for key in list(seen):
		if key[0] == uid:
			seen.pop(key, None)


def duplicate(event, uid):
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

async def user_message_handler(event, db_user_id):
	if bot_id is not None and event.chat_id == bot_id:
		return
	with process_manager.track_handler(db_user_id):
		await handle_session_event(event, db_user_id)

async def handle_session_event(event, db_user_id):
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
owner_hooks = {}
member_hooks = {}


def refresh_hooks():
	from handlers.user.block_transfer import check_block_transfer
	from handlers.user.monitor import check_and_notify_monitored_message
	from handlers.user.mute_incoming import process_mute_incoming
	owner_hooks.update(transfer=check_block_transfer, monitor=check_and_notify_monitored_message,
		mute=process_mute_incoming)
	member_hooks.clear()
	member_hooks.update((key, fn) for key, fn in owner_hooks.items() if key not in permissions.restricted)
	if 'mute' in member_hooks and 'mute_reply' in permissions.restricted:
		member_hooks['mute'] = partial(process_mute_incoming, reply_enabled=False)


def mute_hook(uid: int, hooks: dict):
	# R04: منع mute_reply فردياً لا يوقف الحذف المصرّح؛ يُطفأ الرد وحده لهذا الحساب.
	handler = hooks['mute']
	if uid != config.OWNER_ID and not permissions.allowed(uid, 'mute_reply'):
		return partial(handler, reply_enabled=False)
	return handler


def identity(event):
	# البند 85: هوية القناة هوية مستقلة، لا تُنسب إلى شخص ولا تُستبدل بمعرّف مرسل آخر.
	return getattr(event, 'sender_id', None) or getattr(getattr(event, 'sender_chat', None), 'id', None)


class Inbound:
	# البند 92: استخراج واحد لبيانات الحدث، وكل ميزة تطبّق سياستها على هذه القيم بلا قراءة ثانية.
	def __init__(self, event):
		self.sender_id = getattr(event, 'sender_id', None)
		self.chat_id = event.chat_id
		self.identity = identity(event)
		self.outgoing = bool(getattr(event, 'out', False))
		self.forwarded = bool(getattr(event.message, 'fwd_from', None))
		self.grouped_id = getattr(event.message, 'grouped_id', None)
		self.is_group = bool(getattr(event, 'is_group', False))
		self.bot = bot_message(event)
		self.album = bool(getattr(event, 'parts', None))


def classify(event):
	return Inbound(event)


def bot_message(event):
	# البند 50: رسائل البوت المضمّن تُعامل كعضو عادي، فلا تُسقط هنا؛ يُستثنى فقط الخاص بالبوت نفسه.
	return ((bot_id is not None and event.chat_id == bot_id)
		or getattr(getattr(event, 'chat', None), 'bot', False) is True)


ALBUM_DELAY = 0.4
albums = {}


class AlbumEvent:
	# البند 89: ألبوم واحد يُعالَج كرسالة واحدة، وحذفه يحذف كل أجزائه.
	def __init__(self, parts):
		self.parts = parts
		self.message = parts[0].message

	async def delete(self):
		failure = None
		for part in self.parts:
			try:
				await part.delete()
			except Exception as e:
				logging.warning("Album part delete failed: %s", type(e).__name__)
				failure = failure or e
		if failure is not None:
			raise failure

	def __getattr__(self, name):
		return getattr(self.parts[0], name)


async def buffer_album(event, db_user_id: int, grouped_id: int):
	key = (db_user_id, event.chat_id, grouped_id)
	if key not in albums:
		if len(albums) > 1024:
			albums.pop(next(iter(albums)))
		albums[key] = []
		asyncio.create_task(flush_album(key))
	albums[key].append(event)


async def flush_album(key: tuple):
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


async def _handle_message(event, db_user_id: int):
	if bot_message(event):
		return
	if not owner_hooks:
		refresh_hooks()
	hooks = owner_hooks if db_user_id == config.OWNER_ID else member_hooks
	# البند 89: أجزاء الألبوم تُجمَّع قبل قرار الرد والاستهلاك؛ الوسائط المستقلة لا تُجمَّع.
	inbound = classify(event)
	if inbound.grouped_id is not None:
		await buffer_album(event, db_user_id, inbound.grouped_id)
		return
	await route_message(event, db_user_id, hooks)


async def route_message(event, db_user_id: int, hooks: dict):
	chat_id = event.chat_id
	inbound = classify(event)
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
		await outgoing(event, db_user_id)
		return
	if 'mute' in hooks and await dispatch(db_user_id, 'mute', mute_hook(db_user_id, hooks), event, db_user_id):
		return
	from handlers.user.interaction_reply import process_interaction_reply, InteractionState
	if isinstance(process_manager.process_for(db_user_id, chat_id), InteractionState):
		await process_interaction_reply(event, db_user_id)


async def outgoing(event, db_user_id):
	cmds = {k: normalize(v) for k, v in (await models.get_commands() or {}).items() if k != 'id'}
	stop_kw = cmds.get('stop_keyword', 'stop')
	text = event.message.message or ""
	clean_text = text.strip().lower()
	
	from handlers.user.stop_cmd import process_stop_command
	if await process_stop_command(event, db_user_id, clean_text, stop_kw):
		return
	if await process_stop_command(event, db_user_id, clean_text, cmds.get('kick_stop_keyword', 'stopkick'), 'kick'):
		return
	if not clean_text:
		return
	bad = conflicts(cmds)
	if any(accepts(cmds, key, clean_text) for key, word in cmds.items() if word in bad and key.endswith('_keyword')):
		# البند 10: يتجاوز الأمر المتعارض وحده ويُنبّه المالك، بدل تظليله بصمت.
		from utils import localization as i18n
		from utils.ui import send_notification
		await send_notification(db_user_id, i18n.text(db_user_id, 'errors.command_conflict', command=clean_text), urgent=True)
		return
	if ambiguous(cmds, clean_text):
		return
	from handlers.user.delete import process_delete_command
	if await process_delete_command(event, db_user_id, cmds, True):
		return

	await run_command(event, db_user_id, cmds, text, clean_text)

async def run_command(event, db_user_id, cmds, text, clean_text):
	chat_id = event.chat_id
	mute_kw = cmds.get('mute_keyword', 'mute').lower() if cmds else 'mute'
	unmute_kw = cmds.get('unmute_keyword', 'unmute').lower() if cmds else 'unmute'
	kickall_kw = cmds.get('kickall_keyword', 'kickall').lower() if cmds else 'kickall'
	
	from handlers.user.kick_all import handle_kickall
	if clean_text == kickall_kw:
		async def kick():
			# البند 129: حذف رسالة الأمر تجميلي (kickall يعمل بعدها)، ويُسجَّل فشله.
			try:
				await event.delete()
			except Exception as e:
				logging.warning("Command message delete failed: %s", type(e).__name__)
			await handle_kickall(event, db_user_id)
		from handlers.user import confirmation
		await confirmation.supersede(db_user_id, chat_id)
		await process_manager.start(db_user_id, chat_id, 'kick', kick())
		return

	from handlers.user.mute_cmd import process_mute_command, discard_command
	if clean_text in (mute_kw, unmute_kw):
		feature = 'mute' if clean_text == mute_kw else 'unmute'
		if not permissions.allowed(db_user_id, feature):
			# البند 185: الأمر يُحذف في كل الحالات، ومنها الميزة الممنوعة.
			await discard_command(event)
			await permissions.require(db_user_id, feature)
		else:
			await dispatch(db_user_id, feature, process_mute_command, event, db_user_id, clean_text, mute_kw, unmute_kw)
		return
	
	for key in ('mention_keyword', 'repeat_keyword', 'start_keyword'):
		if accepts(cmds, key, clean_text):
			work = prepare_send(event, db_user_id, key, cmds, clean_text, text)
			feature = {'mention_keyword': 'mention', 'repeat_keyword': 'repeat'}.get(key)
			await process_manager.start(db_user_id, chat_id, 'prepare', work, feature=feature)
			return

async def prepare_send(event, user_id, key, cmds, clean, text):
	from handlers.user.mention_cmd import process_mention_command
	from handlers.user.repeat_cmd import process_repeat_command
	from handlers.user.start_cmd import process_start_command
	settings = await models.get_settings(user_id)
	if not settings:
		return
	# R04: قد يُسحب الإذن أثناء انتظار قراءة الإعدادات، فلا يُرسل عمل قديم بعدها.
	feature = {'mention_keyword': 'mention', 'repeat_keyword': 'repeat'}.get(key)
	if feature and not permissions.allowed(user_id, feature):
		return
	if key == 'start_keyword':
		feature = 'send' if settings['reply_status'] == 'continuous' else 'interaction'
		if not await permissions.require(user_id, feature):
			return
		process_manager.tag(feature, replace=True)
	args = event, user_id, clean, text.lstrip(), cmds[key]
	if key == 'repeat_keyword':
		await process_repeat_command(*args, settings)
	else:
		asyncio.current_task().list_id = settings['active_list_id']
		if key == 'mention_keyword':
			await process_mention_command(*args, settings)
		else:
			await process_start_command(*args, cmds['prefix_symbol'], cmds['suffix_symbol'], settings)

def register_user_client_handlers(client, db_user_id):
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


async def deleted_handler(event, db_user_id: int):
	# البند 98: حذف الرسالة الأصلية يُبطل مرجع الرد المخزَّن، فيرجع الإرسال إلى المنشن.
	from handlers.user import reply_target
	reply_target.forget(db_user_id, event.chat_id, getattr(event, 'deleted_ids', None))


async def migration_handler(update, db_user_id: int):
	try:
		from handlers.user.mute import migrate_muted_chat, upgraded_chat_id
		from telethon import utils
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
