"""Resolve a reply only within the original chat and for a known sender."""
from typing import Any

from telethon import errors, types

from utils.kinds import Client, Event


async def lookup(call: Any) -> Any:
	# البند 150: سياسة الانتظار والإعادة مشتركة في managers.retry بدل نسخة خاصة هنا.
	from managers import retry
	return await retry.read(call)

async def sender(event: Event) -> int | None:
	try:
		message = await lookup(event.get_reply_message)
		return getattr(message, 'sender_id', None)
	except Exception:
		return None

async def command_target(event: Event) -> tuple[int | None, int | None, bool]:
	"""مرجع الرد وصاحبه. المرجع دون صاحب معروف يوقف الأمر."""
	reply_to = event.message.reply_to_msg_id
	target = await sender(event) if reply_to else None
	return reply_to, target, not reply_to or bool(target)

restored: dict[Any, Any] = {}
# البند 98: رسالة الرد تُبنى من بيانات الحدث، فلا جلب لكل إرسال؛ وحدث الحذف يُبطل المرجع.
known: dict[Any, Any] = {}
deleted: dict[Any, Any] = {}


def unnamed(chat: Any) -> bool:
	"""حذف الخاص والمجموعة العادية يصل بلا محادثة. أرقام رسائلهما لا تتكرر داخل الحساب الواحد."""
	return isinstance(chat, int) and chat > -1000000000000


def candidate(account: int, chat: Any, uid: int, current: int | None, original: int | None) -> int | None:
	target = current or original
	if (account, chat, target) in deleted or (unnamed(chat) and (account, None, target) in deleted):
		return anchor(account, chat, uid)
	return current or anchor(account, chat, uid) or original


def remember(account: int, chat: Any, message_id: int | None, uid: int | None) -> None:
	# R12: الحالة لكل حساب وُلدت فيه، فلا تتشاركها الحسابات على المحادثة نفسها.
	if chat and message_id and uid:
		deleted.pop((account, chat, message_id), None)
		known[(account, chat, message_id, uid)] = True
		if len(known) > 4096:
			known.pop(next(iter(known)))


def forget(account: int, chat: Any, message_ids: Any) -> None:
	def same(other: Any) -> bool:
		# البند 217: بلا اسم محادثة يُبطل الرقم في الخاص والمجموعات العادية وحدها.
		return other == chat if chat is not None else unnamed(other)
	for message_id in message_ids or ():
		deleted[account, chat, message_id] = True
		if len(deleted) > 4096:
			deleted.pop(next(iter(deleted)))
		for key in [k for k, mid in fresh.items() if k[0] == account and same(k[1]) and mid == message_id]:
			fresh.pop(key, None)
		for key in [k for k in known if k[0] == account and same(k[1]) and k[2] == message_id]:
			known.pop(key, None)


fresh: dict[Any, Any] = {}


def refused(exc: Exception) -> bool:
	"""رفض صريح لأن الرسالة المردود عليها غير موجودة، فلم يُرسل شيء."""
	return isinstance(exc, (errors.MessageIdInvalidError, errors.MsgIdInvalidError)) or 'REPLY_MESSAGE_ID_INVALID' in str(getattr(exc, 'message', ''))


def drop_account(account: int) -> None:
	# R16: إيقاف الحساب أو إزالته يُفرغ حالته المرجعية، فلا يبقى مرجع قديم بعد إعادة التشغيل.
	for store in (known, fresh, restored, deleted):
		for key in [k for k in store if k[0] == account]:
			store.pop(key, None)


def arrived(account: int, chat: Any, uid: int | None, message_id: int | None = None) -> None:
	# البند 99 مع R12: وصول رسالة موثّقة من الهدف يحدّث المرجع ويسمح بمحاولة رد واحدة تالية.
	if uid:
		fresh[(account, chat, uid)] = message_id
		if len(fresh) > 4096:
			fresh.pop(next(iter(fresh)))


def retry(account: int, chat: Any, uid: int) -> bool:
	# R12: تبقى المحاولة قائمة بعد السقوط إلى المنشن، ويُستخدم أحدث مرجع موثّق عند توفره.
	return (account, chat, uid) in restored


def anchor(account: int, chat: Any, uid: int) -> int | None:
	return fresh.get((account, chat, uid))


async def resolve(client: Client, account: int | None, chat: Any, message_id: int, uid: int) -> tuple[int | None, int | None]:
	# البند 98: مرجع معروف من الحدث يكفي بلا جلب؛ الجلب يبقى فقط للتأكد من بقاء الرسالة.
	if (account, chat, message_id, uid) in known:
		restored.pop((account, chat, uid), None)
		fresh.pop((account, chat, uid), None)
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
			restored.pop((account, chat, uid), None)
			fresh.pop((account, chat, uid), None)
			return other.id, None
	restored[(account, chat, uid)] = True
	return None, uid
