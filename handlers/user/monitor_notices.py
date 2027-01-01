"""تجهيز إشعارات المراقبة وإرسالها."""
import asyncio
import logging
import time
from typing import Any

from telethon import Button, types

from database import models
from managers import notices
from utils import links
from utils import localization as i18n
from utils.kinds import Client, Event
from utils.ui import discard


async def delete_notification(event: Event, client: Client) -> None:
	notices.forget(event.sender_id, getattr(event, 'message_id', None))
	await discard(event, 'Notice')


MEDIA_KINDS = ('photo', 'video', 'sticker', 'voice', 'audio', 'gif', 'document')
notify_tasks: set[Any] = set()
serving: dict[tuple[int, int, int], asyncio.Task[Any]] = {}
NOTIFY_LIMIT = 32
EXCERPT_LIMIT = 350


def media_kind(message: Any) -> str | None:
	# البند 53: عند غياب الوصف يُعرض نوع الوسيط، بلا تحميل أو حفظ للملف.
	for kind in MEDIA_KINDS:
		if getattr(message, kind, None):
			return kind
	return None


def excerpt(user_id: int, event: Event) -> str:
	# البند 55: 350 حرفاً كحد أقصى مع إشارة واضحة، ولا سلسلة إشعارات.
	text = event.message.message or ""
	kind = media_kind(event.message)
	if not text:
		return i18n.text(user_id, 'monitor.media_' + kind) if kind else text
	if len(text) > EXCERPT_LIMIT:
		return text[:EXCERPT_LIMIT] + '…' + chr(10) + i18n.text(user_id, 'monitor.too_long')
	return text


def message_link(chat: Any, chat_id: int, message_id: int) -> str | None:
	username = getattr(chat, 'username', None)
	if username:
		return f"https://t.me/{username}/{message_id}"
	if isinstance(chat, types.Channel) and str(chat_id).startswith('-100'):
		return f"https://t.me/c/{str(chat_id)[4:]}/{message_id}"
	return None


async def original_exists(event: Event) -> bool:
	# البند 60: التحقق من بقاء الرسالة الأصلية قبل عرض زر القراءة.
	try:
		found = await event.client.get_messages(event.chat_id, ids=event.message.id)
	except Exception as exc:
		logging.warning("Monitor original check failed: %s", type(exc).__name__)
		return False
	# R15: الرسالة الفارغة أو بلا معرّف غير قابلة للتحقق، فلا زر قراءة لها.
	return found is not None and getattr(found, "id", None) is not None


latest: dict[Any, Any] = {}
last_sent: dict[Any, Any] = {}
heard: dict[Any, Any] = {}
NOTICE_GAP = 5
# البند 199: الصوت لأول رسالة، ثم بعد سكوت هذه المدة من آخر رسالة له.
QUIET_GAP = 600


def note(store: dict[int | tuple[int, ...], Any], key: tuple[int, int, int], value: Any) -> None:
	store.pop(key, None)
	store[key] = value
	if len(store) > 4096:
		store.pop(next(iter(store)))


def continuing(key: tuple[int, int, int]) -> bool:
	"""هل كتب الشخص نفسه قريبًا؟ عندها يتحدث الإشعار دون صوت."""
	before, now = heard.get(key), time.monotonic()
	note(heard, key, now)
	return before is not None and now - before < QUIET_GAP


async def hold(key: tuple[int, int, int], event: Event) -> bool:
	"""البند 180: عند الكتابة السريعة يُرسل الأخير وحده. يعيد None إذا وصلت رسالة أحدث أثناء الانتظار."""
	note(latest, key, event)
	sent = last_sent.get(key)
	wait = NOTICE_GAP - (time.monotonic() - sent) if sent is not None else 0
	if wait > 0:
		await asyncio.sleep(wait)
	return latest.get(key) is event


async def wanted(db_user_id: int, sender_id: int) -> bool:
	"""البند 214: قد يُوقف الحساب أو المراقبة أثناء الانتظار. انقطاع الجلسة وحده لا يمنع الإشعار."""
	from managers import process_manager
	if db_user_id in process_manager.blocked:
		return False
	try:
		monitored = await models.get_monitored_user(db_user_id, sender_id)
	except Exception as exc:
		logging.warning('Monitor recheck failed: %s', type(exc).__name__)
		return True
	return bool(monitored and not monitored['is_paused'])


async def deliver_notification(db_user_id: int, event: Event) -> None:
	# البند 88: الإشعار في مهمة مستقلة قابلة للإلغاء، فلا يُلغي سحبُ صلاحية المراقبة حذفَ الرسالة المكتومة.
	key = db_user_id, event.chat_id, event.sender_id
	try:
		while True:
			silent = continuing(key)
			if await hold(key, event):
				if await wanted(db_user_id, event.sender_id):
					await send_notice(db_user_id, event, silent)
				if latest.get(key) is event:
					return
			# البند 213: مهمة واحدة لكل شخص في كل مجموعة، تكمل بأحدث رسالة وصلت أثناء العمل.
			event = latest.get(key)
			if event is None:
				return
	finally:
		serving.pop(key, None)


async def send_notice(db_user_id: int, event: Event, silent: bool) -> None:
	from managers import session_manager
	key = db_user_id, event.chat_id, event.sender_id
	try:
		try:
			sender = await event.get_sender()
		except Exception as exc:
			# R15: تعذّر قراءة المرسل يُستبدل بمعرّفه، فلا يسقط الإشعار.
			logging.warning("Monitor sender lookup failed: %s", type(exc).__name__)
			sender = None
		user_name = links.named(sender, getattr(sender, "first_name", "") or getattr(sender, "title", "") or str(event.sender_id))
		try:
			chat = await event.get_chat()
		except Exception as exc:
			# R15: تعذّر قراءة المحادثة يُسقط الرابط وحده، ويبقى الإشعار قائماً.
			logging.warning("Monitor chat lookup failed: %s", type(exc).__name__)
			chat = None
		chat_name = links.named(chat, getattr(chat, "title", None) or str(event.chat_id))
		message_text = excerpt(db_user_id, event)
		notification_text = i18n.text(db_user_id, "monitor.notification", user_name=user_name, chat_name=chat_name, message=message_text)
		# البند 54: زر القراءة فقط لرابط رسالة صالح.
		link = message_link(chat, event.chat_id, event.message.id)
		if link and not await original_exists(event):
			link = None
		close = Button.inline(i18n.text(db_user_id, "monitor.delete_notif_btn"), b"delnotif")
		buttons = [[Button.url(i18n.text(db_user_id, "monitor.read_btn"), link), close] if link else [close]]
		# البند 179: نص الشخص واسمه واسم المحادثة كما كُتبت دون تنسيق.
		bot = session_manager.bot_client
		message = await links.send(bot.send_message, db_user_id, notification_text, buttons=buttons, silent=silent)
		note(last_sent, key, time.monotonic())
		await notices.replace(bot, db_user_id, f'monitor:{event.chat_id}:{event.sender_id}', message, notification_text)
	except Exception as exc:
		# البند 158: نوع الخطأ وحده بلا نصه ولا بيانات المستخدم.
		logging.warning("Monitor notify failed: %s", type(exc).__name__)


async def check_and_notify_monitored_message(event: Event, db_user_id: int) -> None:
	if getattr(event.message, "fwd_from", None):
		return
	if not event.is_group or not event.sender_id or event.out:
		return
	try:
		monitored = await models.get_monitored_user(db_user_id, event.sender_id)
	except Exception as exc:
		logging.warning("Monitor check failed: %s", type(exc).__name__)
		return
	if not monitored or monitored["is_paused"]:
		return
	# شروط الإرسال تُفحص قبل إنشاء المهمة، فلا تُجهَّز إشعارات لا يمكن إرسالها.
	from managers import process_manager, session_manager
	if not session_manager.bot_client or db_user_id in process_manager.blocked:
		return
	if session_manager.clients.get(db_user_id) is not event.client:
		return
	key = db_user_id, event.chat_id, event.sender_id
	if key in serving:
		note(latest, key, event)
		note(heard, key, time.monotonic())
		return
	# الحد لكل عضو على عدد من يكتبون معًا، فلا يضيّع عضو إشعارات غيره.
	if sum(owner == db_user_id for owner, _, _ in serving) >= NOTIFY_LIMIT:
		logging.warning("Monitor notify skipped: too many tasks")
		return
	task = asyncio.create_task(deliver_notification(db_user_id, event))
	# يُوسم عند الإنشاء ليجده سحب صلاحية المراقبة قبل أن يبدأ.
	process_manager.features_by_task[task] = ('monitor',)
	process_manager.task_owners[task] = db_user_id
	notify_tasks.add(task)
	task.add_done_callback(notify_tasks.discard)
	serving[key] = task
	# مهمة أُلغيت قبل أن تبدأ لا تصل إلى تنظيفها.
	task.add_done_callback(lambda done: serving.pop(key) if serving.get(key) is done else None)
