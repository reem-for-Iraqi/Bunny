import asyncio
import logging
from datetime import datetime, timezone
from telethon import errors, functions, types, utils
from database import db
from handlers.user.transfer_checks import SERVICE, classify, normalize
from handlers.user.transfer_contain import REQUEST_TIMEOUT, protect
from managers import retry

# البند 117: ستة أعضاء فأقل. وثلاث قراءات للعملية كلها بما فيها التأكيد.
DELETE_LIMIT = 6
COUNT_READS = 3
REJECTED = 'rejected'
DELETED = 'deleted'
CONTAINED = 'contained'

def matches(chat, kind, name, handles):
	if not isinstance(chat, (types.Channel, types.Chat)):
		return False
	if bool(getattr(chat, 'broadcast', False)) != (kind == 'channel'):
		return False
	if normalize(chat.title) != normalize(name):
		return False
	username = getattr(chat, 'username', None)
	return not handles or bool(username and username.casefold() in handles)

def recent(msg):
	return 0 <= (datetime.now(timezone.utc) - msg.date).total_seconds() <= 180

async def target(client, msg, kind, name):
	handles = {text.lstrip('@').casefold() for entity, text in msg.get_entities_text() if isinstance(entity, types.MessageEntityMention)}
	if len(handles) > 1:
		return None
	if handles:
		chat = await client.get_entity('@' + next(iter(handles)))
	else:
		chat = None
		async for dialog in client.iter_dialogs():
			if not matches(dialog.entity, kind, name, handles):
				continue
			if chat is not None:
				return None
			chat = dialog.entity
	if not isinstance(chat, types.Channel) or not matches(chat, kind, name, handles):
		return None
	if chat.title != name or chat.min or chat.left or not chat.creator:
		return None
	if kind == 'group' and not chat.megagroup:
		return None
	return chat

async def identify(client, chat, owner, date):
	received = set()
	former = {}
	async for entry in client.iter_admin_log(chat, limit=50, promote=True, demote=True):
		log = entry.original
		diff = (log.date - date).total_seconds()
		if diff < -2:
			break
		if not isinstance(log.action, types.ChannelAdminLogEventActionParticipantToggleAdmin):
			continue
		before = log.action.prev_participant
		after = log.action.new_participant
		uid = getattr(after, 'user_id', None)
		if not uid or getattr(before, 'user_id', None) != uid:
			continue
		if diff > 2:
			if uid == owner or isinstance(after, types.ChannelParticipantCreator):
				return None
			continue
		if uid == owner and isinstance(after, types.ChannelParticipantCreator) and not isinstance(before, types.ChannelParticipantCreator):
			received.add((log.date, log.user_id))
		if uid != owner and log.user_id == uid and isinstance(before, types.ChannelParticipantCreator) and isinstance(after, types.ChannelParticipantAdmin):
			former[log.date, uid] = getattr(entry, 'entities', {}).get(uid)
	if len(received) != 1 or len(former) != 1:
		return None
	stamp, uid = received.pop()
	if (stamp, uid) in former:
		return uid, former[stamp, uid]

async def enabled(user_id):
	return await db.fetchone(
		"SELECT 1 FROM settings JOIN users USING(user_id) WHERE user_id = ? AND is_active = 1 AND block_transfer = 1 AND is_approved = 1 AND is_paused = 0",
		(user_id,)
	)

async def member_count(client, chat):
	try:
		people = await client.get_participants(chat, limit=0)
	except (OSError, EOFError, errors.RPCError):
		return None
	total = getattr(people, 'total', None)
	return total if type(total) is int and total > 0 else None

async def verified_count(client, chat, attempts=3):
	# R07: ميزانية محاولات العدّ تُحسب فعلياً، فالفحص النهائي داخل الثلاث لا رابع بعدها.
	tried = 0
	for delay in (0, 1, 2)[:attempts]:
		if delay:
			await asyncio.sleep(delay)
		tried += 1
		total = await member_count(client, chat)
		if total is not None:
			return total, tried
	return None, tried

async def search(client, msg, user_id, match):
	kind, name, _ = match
	if not recent(msg):
		return None
	chat = await target(client, msg, kind, name)
	if not chat:
		return None
	proof = await identify(client, chat, user_id, msg.date)
	if not proof:
		return None
	return chat, proof

async def owns(client, channel, user_id):
	member = (await client(functions.channels.GetParticipantRequest(channel, types.InputPeerSelf()))).participant
	return isinstance(member, types.ChannelParticipantCreator) and member.user_id == user_id

async def resolve_transfer(client, peer, msg, user_id, match, found=None):
	"""يعيد REJECTED أو DELETED أو CONTAINED، أو None عند تعذّر الإثبات دون أي إجراء."""
	if not recent(msg) or not await enabled(user_id):
		return None
	kind, name, _ = match
	if found:
		chat, proof = found
	else:
		chat = await target(client, msg, kind, name)
		if not chat:
			return None
		proof = await identify(client, chat, user_id, msg.date)
	if not proof or not proof[0]:
		return None
	channel = utils.get_input_channel(chat)
	async with asyncio.TaskGroup() as tasks:
		role = tasks.create_task(owns(client, channel, user_id))
		# الحذف يحتاج قراءتين ناجحتين، فإذا تعذّرت الأوليان لم تبقَ قراءة تكفي للتأكيد.
		participants = tasks.create_task(verified_count(client, chat, COUNT_READS - 1))
	if not role.result():
		return None
	count, tried = participants.result()
	return await confirm_transfer(client, peer, msg, user_id, match, chat, channel, count, tried, proof)

async def confirmed_small(client, chat, count, tried):
	# قراءة كبيرة واحدة تمنع الحذف لبقية الواقعة، والعدد الصغير السابق وحده لا يكفي.
	if count is None or count > DELETE_LIMIT:
		return False
	total, _ = await verified_count(client, chat, COUNT_READS - tried)
	return total is not None and total <= DELETE_LIMIT

async def delete_chat(client, channel):
	# البند 166: الطلب مرة واحدة. الرفض أو المهلة لا يُعاد بعدهما الحذف، ويُحسم الأمر بقراءة الملكية.
	try:
		await asyncio.wait_for(client(functions.channels.DeleteChannelRequest(channel)), REQUEST_TIMEOUT)
		return True
	except Exception as exc:
		logging.warning('Transferred chat not deleted: %s', type(exc).__name__)
		return False

async def confirm_transfer(client, peer, msg, user_id, match, chat, channel, count=None, tried=COUNT_READS, proof=None):
	kind, name, _ = match
	current = await client.get_messages(peer, ids=msg.id)
	if not current or current.id != msg.id or current.chat_id != SERVICE or current.sender_id != SERVICE:
		return None
	if current.out or current.fwd_from or current.date != msg.date:
		return None
	state = classify(current)
	if state == (kind, name, None):
		return REJECTED
	if state != match:
		return None
	small = await confirmed_small(client, chat, count, tried)
	if not await enabled(user_id) or not recent(msg):
		return None
	if small and await delete_chat(client, channel):
		return DELETED
	if not await retry.read(lambda: asyncio.wait_for(owns(client, channel, user_id), REQUEST_TIMEOUT)):
		return None
	await protect(client, chat, user_id, proof, msg.date)
	return CONTAINED
