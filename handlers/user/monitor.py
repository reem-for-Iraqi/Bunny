from utils.setup_env import numeric_id
from telethon import events, Button, types
from utils import localization as i18n
from utils.ui import send_or_edit, set_state, get_state, get_back_button
from database import models
from handlers.user import paging
from managers import notices
import asyncio
import logging
import time

async def monitor_dashboard(event, client):
	user_id = event.sender_id
	set_state(user_id, None)
	
	monitored_users = await models.get_monitored_users(user_id)
	
	buttons = []
	for user in monitored_users:
		target_name = user['target_name']
		target_id = user['target_id']
		is_paused = user['is_paused']
		status = i18n.text(user_id, 'monitor.paused' if is_paused else 'monitor.active')
		buttons.append([Button.inline(f"{status} · {target_name}", f"monitor_manage_{target_id}".encode('utf-8'))])
		
	after = [[Button.inline(i18n.text(user_id, 'monitor.add_btn'), b'monitor_add')], get_back_button(i18n.text(user_id, 'settings.back'), b'user_settings')]
	text, buttons = paging.layout(user_id, 'monitor', i18n.text(user_id, 'monitor.title'), buttons, after=after)
	await send_or_edit(event, client, text, buttons)

async def manage_user_dashboard(event, client, override_target_id=None):
	user_id = event.sender_id
	if override_target_id is not None:
		target_id = override_target_id
	else:
		data = event.data.decode('utf-8')
		target_id = int(data.split('_')[2])
	
	monitored_user = await models.get_monitored_user(user_id, target_id)
	if not monitored_user:
		await monitor_dashboard(event, client)
		return
		
	is_paused = monitored_user['is_paused']
	toggle_btn_text = i18n.text(user_id, 'monitor.resume_btn') if is_paused else i18n.text(user_id, 'monitor.pause_btn')
	
	buttons = [
		[Button.inline(toggle_btn_text, f"monitor_toggle_{target_id}".encode('utf-8'))],
		[Button.inline(i18n.text(user_id, 'monitor.delete_btn'), f"monitor_delete_{target_id}".encode('utf-8'))],
		get_back_button(i18n.text(user_id, 'settings.back'), b'monitor_dashboard')
	]
	
	await send_or_edit(event, client, monitored_user['target_name'], buttons, parse_mode=None)

async def toggle_monitor_status(event, client):
	user_id = event.sender_id
	data = event.data.decode('utf-8')
	target_id = int(data.split('_')[2])
	
	monitored_user = await models.get_monitored_user(user_id, target_id)
	if monitored_user:
		new_status = not monitored_user['is_paused']
		await models.update_monitor_status(user_id, target_id, new_status)
		
	await manage_user_dashboard(event, client, override_target_id=target_id)

async def delete_monitored_user(event, client):
	user_id = event.sender_id
	data = event.data.decode('utf-8')
	target_id = int(data.split('_')[2])
	
	await models.remove_monitored_user(user_id, target_id)
	await monitor_dashboard(event, client)

async def add_monitor_start(event, client):
	user_id = event.sender_id
	set_state(user_id, 'monitor_add')
	await send_or_edit(
		event, client,
		i18n.text(user_id, 'monitor.ask_user'),
		buttons=[get_back_button(i18n.text(user_id, 'settings.back'), b'monitor_dashboard')]
	)

async def add_monitor_process(event, client):
	user_id = event.sender_id
	if get_state(user_id) != "monitor_add":
		return
	
	text = event.message.text.strip().replace("@", "")
	await event.delete()
	
	try:
		if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
			target_id = numeric_id(text, signed=True)
		else:
			target_id = text
		
		entity = await client.get_entity(target_id)
		if not isinstance(entity, types.User) or entity.deleted or entity.bot:
			raise ValueError("Expected a person")
		
		target_actual_id = entity.id
		target_name = getattr(entity, "first_name", getattr(entity, "title", str(target_actual_id)))
		
		await models.add_monitored_user(user_id, target_actual_id, target_name)
	except Exception:
		# البند 52: فشل البحث أو الحفظ وحده يُظهر «لم يتم العثور».
		return await send_or_edit(
			event, client,
			i18n.text(user_id, "monitor.not_found"),
			buttons=[get_back_button(i18n.text(user_id, "settings.back"), b"monitor_dashboard")]
		)
	set_state(user_id, None)
	try:
		await monitor_dashboard(event, client)
	except Exception:
		# البند 52: الحفظ تم؛ فشل اللوحة له رسالته ولا يُعاد الإدخال.
		await send_or_edit(
			event, client,
			i18n.text(user_id, "monitor.saved_no_panel"),
			buttons=[get_back_button(i18n.text(user_id, "settings.back"), b"monitor_dashboard")]
		)

async def delete_notification(event, client):
	notices.forget(event.sender_id, getattr(event, 'message_id', None))
	try:
		await event.delete()
	except Exception:
		pass

MEDIA_KINDS = ('photo', 'video', 'sticker', 'voice', 'audio', 'gif', 'document')
NAME_PERIOD = 21600
notify_tasks = set()
NOTIFY_LIMIT = 32
EXCERPT_LIMIT = 350


def media_kind(message):
	# البند 53: عند غياب الوصف يُعرض نوع الوسيط، بلا تحميل أو حفظ للملف.
	for kind in MEDIA_KINDS:
		if getattr(message, kind, None):
			return kind
	return None


def excerpt(user_id, event):
	# البند 55: 350 حرفاً كحد أقصى مع إشارة واضحة، ولا سلسلة إشعارات.
	text = event.message.message or ""
	kind = media_kind(event.message)
	if not text:
		return i18n.text(user_id, 'monitor.media_' + kind) if kind else text
	if len(text) > EXCERPT_LIMIT:
		return text[:EXCERPT_LIMIT] + '…' + chr(10) + i18n.text(user_id, 'monitor.too_long')
	return text


def message_link(chat, chat_id, message_id):
	username = getattr(chat, 'username', None)
	if username:
		return f"https://t.me/{username}/{message_id}"
	if isinstance(chat, types.Channel) and str(chat_id).startswith('-100'):
		return f"https://t.me/c/{str(chat_id)[4:]}/{message_id}"
	return None


async def original_exists(event):
	# البند 60: التحقق من بقاء الرسالة الأصلية قبل عرض زر القراءة.
	try:
		found = await event.client.get_messages(event.chat_id, ids=event.message.id)
	except Exception as exc:
		logging.warning("Monitor original check failed: %s", type(exc).__name__)
		return False
	# R15: الرسالة الفارغة أو بلا معرّف غير قابلة للتحقق، فلا زر قراءة لها.
	return found is not None and getattr(found, "id", None) is not None


latest = {}
last_sent = {}
heard = {}
NOTICE_GAP = 5
# البند 199: الصوت لأول رسالة، ثم بعد سكوت هذه المدة من آخر رسالة له.
QUIET_GAP = 600


def note(store, key, value):
	store.pop(key, None)
	store[key] = value
	if len(store) > 4096:
		store.pop(next(iter(store)))


def continuing(key):
	"""هل كتب الشخص نفسه قريبًا؟ عندها يتحدث الإشعار دون صوت."""
	before, now = heard.get(key), time.monotonic()
	note(heard, key, now)
	return before is not None and now - before < QUIET_GAP


async def hold(key, event):
	"""البند 180: عند الكتابة السريعة يُرسل الأخير وحده. يعيد None إذا وصلت رسالة أحدث أثناء الانتظار."""
	note(latest, key, event)
	sent = last_sent.get(key)
	wait = NOTICE_GAP - (time.monotonic() - sent) if sent is not None else 0
	if wait > 0:
		await asyncio.sleep(wait)
	return latest.get(key) is event


async def deliver_notification(db_user_id, event):
	# البند 88: الإشعار في مهمة مستقلة قابلة للإلغاء، فلا يُلغي سحبُ صلاحية المراقبة حذفَ الرسالة المكتومة.
	from managers import session_manager
	key = db_user_id, event.chat_id, event.sender_id
	silent = continuing(key)
	try:
		if not await hold(key, event):
			return
		try:
			sender = await event.get_sender()
		except Exception as exc:
			# R15: تعذّر قراءة المرسل يُستبدل بمعرّفه، فلا يسقط الإشعار.
			logging.warning("Monitor sender lookup failed: %s", type(exc).__name__)
			sender = None
		user_name = getattr(sender, "first_name", "") or getattr(sender, "title", "") or str(event.sender_id)
		try:
			chat = await event.get_chat()
		except Exception as exc:
			# R15: تعذّر قراءة المحادثة يُسقط الرابط وحده، ويبقى الإشعار قائماً.
			logging.warning("Monitor chat lookup failed: %s", type(exc).__name__)
			chat = None
		chat_name = getattr(chat, "title", None) or str(event.chat_id)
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
		message = await bot.send_message(db_user_id, notification_text, buttons=buttons, parse_mode=None, silent=silent)
		note(last_sent, key, time.monotonic())
		await notices.replace(bot, db_user_id, f'monitor:{event.chat_id}:{event.sender_id}', message, notification_text)
	except asyncio.CancelledError:
		raise
	except Exception as exc:
		# البند 158: نوع الخطأ وحده بلا نصه ولا بيانات المستخدم.
		logging.warning("Monitor notify failed: %s", type(exc).__name__)


async def check_and_notify_monitored_message(event, db_user_id):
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
	if len(notify_tasks) >= NOTIFY_LIMIT:
		logging.warning("Monitor notify skipped: too many tasks")
		return
	task = asyncio.create_task(deliver_notification(db_user_id, event))
	# يُوسم عند الإنشاء ليجده سحب صلاحية المراقبة قبل أن يبدأ.
	process_manager.features_by_task[task] = ('monitor',)
	process_manager.task_owners[task] = db_user_id
	notify_tasks.add(task)
	task.add_done_callback(notify_tasks.discard)


async def names(bot):
	# البند 58: فحص أسماء المراقَبين كل ست ساعات، صامت، ويُحدَّث الاسم المحفوظ عند تغيّره.
	while True:
		await asyncio.sleep(NAME_PERIOD)
		await check_names()


async def check_names():
	# R15: فشل صف واحد قراءةً أو كتابةً لا يوقف بقية الصفوف ولا يُسقط المهمة كلها.
	from managers import session_manager, permissions
	try:
		rows = await models.all_monitored_users()
	except Exception as exc:
		logging.warning("Monitor names read failed: %s", type(exc).__name__)
		return
	for row in rows:
		client = session_manager.clients.get(row["db_user_id"])
		if client is None or not permissions.allowed(row["db_user_id"], "monitor"):
			continue
		try:
			entity = await client.get_entity(row["target_id"])
			name = getattr(entity, "first_name", "") or getattr(entity, "title", "")
			if name and name != row["target_name"]:
				await models.update_monitor_name(row["db_user_id"], row["target_id"], name)
		except Exception as exc:
			logging.warning("Monitor name check failed: %s", type(exc).__name__)
			continue


def register_monitor_handlers(bot):
	bot.add_event_handler(lambda e: monitor_dashboard(e, bot), events.CallbackQuery(data=b'monitor_dashboard'))
	bot.add_event_handler(lambda e: manage_user_dashboard(e, bot), events.CallbackQuery(pattern=b'monitor_manage_.*'))
	bot.add_event_handler(lambda e: toggle_monitor_status(e, bot), events.CallbackQuery(pattern=b'monitor_toggle_.*'))
	bot.add_event_handler(lambda e: delete_monitored_user(e, bot), events.CallbackQuery(pattern=b'monitor_delete_.*'))
	bot.add_event_handler(lambda e: add_monitor_start(e, bot), events.CallbackQuery(data=b'monitor_add'))
	bot.add_event_handler(lambda e: add_monitor_process(e, bot), events.NewMessage(func=lambda e: get_state(e.sender_id) == 'monitor_add'))
	bot.add_event_handler(lambda e: delete_notification(e, bot), events.CallbackQuery(pattern=b'delnotif'))
