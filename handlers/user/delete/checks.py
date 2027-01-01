from telethon import types
from managers import limits, retry

async def read(func, *args, **kwargs):
	# R16: قراءات الحذف تمرّ بالسياسة المشتركة نفسها، بميزانيتها أربع محاولات واحترام FloodWait.
	return await retry.read(lambda: func(*args, **kwargs), delays=retry.WAITS, transient=retry.WAIT_ERRORS, wait=bounded)

def bounded(delay, exc):
	# البند 182: القراءة أيضًا لا تنتظر بصمت فوق الحد.
	seconds = getattr(exc, 'seconds', 0) or 0
	if seconds > limits.WAIT_LIMIT:
		raise limits.Stopped('wait', seconds) from exc
	return retry.pause(delay, exc)

async def get_chat_info(client, chat_id):
	chat = await read(client.get_entity, chat_id)
	return chat, getattr(chat, 'title', None) or getattr(chat, 'first_name', None) or str(chat_id)

async def has_delete_permission(client, chat, chat_id, own=False):
	if not isinstance(chat, (types.Channel, types.Chat, types.User)):
		return False
	if isinstance(chat, types.User) or own:
		return True
	try:
		permissions = await read(client.get_permissions, chat_id, 'me')
		return bool(permissions.is_creator or permissions.delete_messages)
	except limits.Stopped:
		raise
	except Exception:
		return False

def valid(msg, chat_id):
	return msg is not None and not isinstance(msg, types.MessageEmpty) and getattr(msg, 'chat_id', chat_id) == chat_id

async def resolve_message_group(client, chat_id, msg_id, boundary=False):
	msg = await read(client.get_messages, chat_id, ids=msg_id)
	if boundary and (msg is None or isinstance(msg, types.MessageEmpty)):
		return [msg_id], None
	if not valid(msg, chat_id) or msg.id != msg_id:
		raise ValueError
	gid = getattr(msg, 'grouped_id', None)
	if gid is None:
		return [msg_id], None
	window = list(range(max(1, msg_id - 15), msg_id + 16))
	nearby = await read(client.get_messages, chat_id, ids=window)
	ids = {m.id for m in nearby if valid(m, chat_id) and getattr(m, 'grouped_id', None) == gid}
	if msg_id not in ids:
		raise ValueError
	return sorted(ids), gid
