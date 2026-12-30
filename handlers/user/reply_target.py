"""Resolve a reply only within the original chat and for a known sender."""
import asyncio
from telethon import errors, types

async def lookup(call):
	# البند 150: سياسة الانتظار والإعادة مشتركة في managers.retry بدل نسخة خاصة هنا.
	from managers import retry
	return await retry.read(call)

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


fresh = {}


def arrived(chat, uid, message_id=None):
	# البند 99 مع R12: وصول رسالة موثّقة من الهدف يحدّث المرجع ويسمح بمحاولة رد واحدة تالية.
	if uid:
		fresh[(chat, uid)] = message_id
		if len(fresh) > 4096:
			fresh.pop(next(iter(fresh)))


def retry(chat, uid):
	# R12: تبقى المحاولة قائمة بعد السقوط إلى المنشن، ويُستخدم أحدث مرجع موثّق عند توفره.
	return (chat, uid) in restored


def anchor(chat, uid):
	return fresh.get((chat, uid))


async def resolve(client, chat, message_id, uid):
	# البند 98: مرجع معروف من الحدث يكفي بلا جلب؛ الجلب يبقى فقط للتأكد من بقاء الرسالة.
	if (chat, message_id, uid) in known:
		restored.pop((chat, uid), None)
		fresh.pop((chat, uid), None)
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
			restored.pop((chat, uid), None)
			fresh.pop((chat, uid), None)
			return other.id, None
	restored[(chat, uid)] = True
	return None, uid
