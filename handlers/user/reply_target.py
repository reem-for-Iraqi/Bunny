"""Resolve a reply only within the original chat and for a known sender."""
import asyncio
from telethon import errors, types

async def lookup(call):
	for delay in (0, .1, .3):
		if delay:
			await asyncio.sleep(delay)
		try:
			return await call()
		except (OSError, EOFError, errors.TimedOutError, errors.ServerError):
			if delay == .3:
				raise

async def sender(event):
	try:
		message = await lookup(event.get_reply_message)
		return getattr(message, 'sender_id', None)
	except Exception:
		return None

restored = {}
# البند 98: رسالة الرد تُبنى من بيانات الحدث، فلا جلب لكل إرسال؛ وحدث الحذف يُبطل المرجع.
known = {}


def remember(chat, message_id, uid):
	if chat and message_id and uid:
		known[(chat, message_id, uid)] = True
		if len(known) > 4096:
			known.pop(next(iter(known)))


def forget(chat, message_ids):
	for message_id in message_ids or ():
		known.pop((chat, message_id), None)
		for key in [k for k in known if k[0] == chat and k[1] == message_id]:
			known.pop(key, None)


def arrived(chat, uid):
	# البند 99: وصول رسالة جديدة من الشخص يمسح علم التحول إلى المنشن بلا أي فحص إضافي.
	if uid:
		restored.pop((chat, uid), None)


def retry(chat, uid):
	return (chat, uid) in restored


async def resolve(client, chat, message_id, uid):
	# البند 98: مرجع معروف من الحدث يكفي بلا جلب؛ الجلب يبقى فقط للتأكد من بقاء الرسالة.
	if (chat, message_id, uid) in known:
		return message_id, None
	message = await lookup(lambda: client.get_messages(chat, ids=message_id))
	if message and not isinstance(message, types.MessageEmpty):
		if message.sender_id != uid:
			raise ValueError('Unexpected sender')
		return message_id, None
	recent = await lookup(lambda: client.get_messages(chat, from_user=uid, limit=1))
	if recent:
		other = recent[0]
		if other.sender_id != uid or other.chat_id != chat:
			raise ValueError('Unexpected replacement')
		if other.id != message_id:
			return other.id, None
	restored[(chat, uid)] = True
	return None, uid
