import asyncio
import logging
from datetime import datetime, timezone
from telethon import errors, functions, types, utils
from database import db
from handlers.user.transfer_checks import SERVICE, Foreign, heading, normalize, reading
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

def owned(chat):
	return isinstance(chat, types.Channel) and bool(chat.creator) and not chat.min and not chat.left

def eligible(chat, kind, name, handles):
	return owned(chat) and matches(chat, kind, name, handles) and chat.title == name and (kind != 'group' or bool(chat.megagroup))

async def candidates(client, msg, kind, name):
	"""البند 194: المحادثات المملوكة وحدها. تشابه الاسم مع محادثة لا يملكها الحساب لا يمنع الحماية."""
	handles = {text.lstrip('@').casefold() for entity, text in msg.get_entities_text() if isinstance(entity, types.MessageEntityMention)}
	if len(handles) > 1:
		return []
	if handles:
		chat = await client.get_entity('@' + next(iter(handles)))
		return [chat] if eligible(chat, kind, name, handles) else []
	return [dialog.entity async for dialog in client.iter_dialogs() if eligible(dialog.entity, kind, name, handles)]

async def prove(client, chats, owner, date):
	"""محادثة واحدة فقط يثبت سجلها أن النقل وقع مع الإشعار، وإلا لا شيء."""
	proven = []
	for chat in chats:
		try:
			proof = await identify(client, chat, owner, date)
		except errors.RPCError as exc:
			# تعذّر قراءة واحدة منها يعني أن انفراد الأخرى غير مثبت.
			if len(chats) > 1:
				logging.warning('Transfer proof incomplete: %s', type(exc).__name__)
				return None
			raise
		if proof:
			proven.append((chat, proof))
	return proven[0] if len(proven) == 1 else None

async def locate(client, msg, owner, kind, name):
	return await prove(client, await candidates(client, msg, kind, name), owner, msg.date)

async def discover(client, msg, owner):
	"""البند 186: لغة غير محفوظة. يعيد المحادثة المثبتة إذا ورد اسمها في عنوان الإشعار."""
	title = heading(msg)
	chats = [dialog.entity async for dialog in client.iter_dialogs() if owned(dialog.entity)
		and normalize(dialog.entity.title) and normalize(dialog.entity.title) in title]
	return await prove(client, chats, owner, msg.date)

def role_change(log):
	"""المستخدم ودوره قبل التغيير وبعده، أو None إذا لم يكن السجل تغيير دور واضحًا لشخص واحد."""
	if not isinstance(log.action, types.ChannelAdminLogEventActionParticipantToggleAdmin):
		return None
	before, after = log.action.prev_participant, log.action.new_participant
	uid = getattr(after, 'user_id', None)
	return (uid, before, after) if uid and getattr(before, 'user_id', None) == uid else None

def became_owner(before, after):
	return isinstance(after, types.ChannelParticipantCreator) and not isinstance(before, types.ChannelParticipantCreator)

def stepped_down(before, after):
	return isinstance(before, types.ChannelParticipantCreator) and isinstance(after, types.ChannelParticipantAdmin)

async def identify(client, chat, owner, date):
	received = set()
	former = {}
	async for entry in client.iter_admin_log(chat, limit=50, promote=True, demote=True):
		log = entry.original
		diff = (log.date - date).total_seconds()
		if diff < -2:
			break
		change = role_change(log)
		if not change:
			continue
		uid, before, after = change
		if diff > 2:
			if uid == owner or isinstance(after, types.ChannelParticipantCreator):
				return None
		elif uid == owner and became_owner(before, after):
			received.add((log.date, log.user_id))
		elif uid != owner and log.user_id == uid and stepped_down(before, after):
			former[log.date, uid] = getattr(entry, 'entities', {}).get(uid)
	if len(received) != 1 or len(former) != 1:
		return None
	stamp, uid = received.pop()
	return (uid, former[stamp, uid]) if (stamp, uid) in former else None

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
	return await locate(client, msg, user_id, kind, name) if recent(msg) else None

async def owns(client, channel, user_id):
	member = (await client(functions.channels.GetParticipantRequest(channel, types.InputPeerSelf()))).participant
	return isinstance(member, types.ChannelParticipantCreator) and member.user_id == user_id

async def rejected(client, channel, user_id, match):
	# بلغة غير محفوظة لا يكفي اختفاء الزر دليلًا، فتحسم قراءة الملكية.
	return REJECTED if not isinstance(match, Foreign) or await released(client, channel, user_id) else None

async def released(client, channel, user_id):
	try:
		return not await owns(client, channel, user_id)
	except (errors.ChannelPrivateError, errors.UserNotParticipantError):
		return True

async def resolve_transfer(client, peer, msg, user_id, match, found=None):
	"""يعيد REJECTED أو DELETED أو CONTAINED، أو None عند تعذّر الإثبات دون أي إجراء."""
	if not recent(msg) or not await enabled(user_id):
		return None
	kind, name, _ = match
	found = found or await locate(client, msg, user_id, kind, name)
	if not found or not found[1] or not found[1][0]:
		return None
	chat, proof = found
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
	state = reading(current, match)
	if state == (kind, name, None):
		return await rejected(client, channel, user_id, match)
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
