import asyncio
import secrets
import time
import logging
from types import SimpleNamespace
from database import models
from managers import client_events, process_manager, permissions
import config
from handlers.user.sending_task import ListCycle, send_from, stored_items

# البند 128: هذا الملف يملك كل حالة الكتم (الطوابير والمعلّق والفحص وبدايات النطاق والتأكيد)،
# ويُنظّفها عند الإيقاف وسحب الصلاحية وإزالة العضو؛ ولا يمسّ مهام الحساب لأنها ملك process_manager.
queues = {}
pending = {}
checking = {}
since = {}
confirm = {}
# R06: تأكيد المجهولة مؤقّت ومحدود، وكل تأكيد مربوط برمز فريد لحالته.
CONFIRM_TTL = 600

# R06: ترتيب الردود يتبع وصول الرسائل، ويُسجَّل قبل أول انتظار متغيّر (الحذف المؤجّل).
sequence = {}
numbers = {}
counter = 0


def reserve(ticket, key):
	# رقم متزايد لكل رسالة، ويُحفظ الدور لكل (حساب، محادثة، شخص).
	global counter
	counter += 1
	state = sequence.setdefault(key, {"next": counter, "waiters": {}})
	state["waiters"][counter] = asyncio.Event()
	numbers[ticket] = (key[0], counter)
	return counter


async def turn(key, number):
	# يُسلَّم الدور بالترتيب: الأقدم يمر أولاً، والباقي ينتظر إشارة الخروج.
	while True:
		state = sequence.get(key)
		if state is None or state["next"] == number:
			return
		waiter = state["waiters"].get(number)
		if waiter is None:
			return
		await waiter.wait()


def release(key, number):
	# التحرير يقع دائماً، حتى لو لم يُرسل رد، فلا ينتظر أحد إلى الأبد.
	state = sequence.get(key)
	if state is None:
		return
	state["waiters"].pop(number, None)
	if state["next"] <= number:
		state["next"] = number + 1
	waiter = state["waiters"].get(state["next"])
	if waiter is not None:
		waiter.set()
	if not state["waiters"]:
		sequence.pop(key, None)


def drop_sequence(user_id):
	# R06: إيقاف الحساب أو سحب صلاحيته يُفرغ أدوار الرد ويوقظ المنتظرين، فلا يبقى أحد معلّقاً.
	for ticket, (uid, _) in list(numbers.items()):
		if uid == user_id:
			numbers.pop(ticket, None)
	for key, state in list(sequence.items()):
		if key[0] == user_id:
			for waiter in state["waiters"].values():
				waiter.set()
			sequence.pop(key, None)


ReplyQueue = ListCycle
# All exhausted cursors share two empty markers. No list or sender content is retained.
finished = {ready: ReplyQueue((), ready) for ready in (False, True)}


def revoke(feature, only=None):
	# A reply may be waiting on the database and not yet have a pending task.
	# البند 48: سحب الكتم نفسه يلغي فحص الكتم؛ وسحب الرد وحده يترك الفحص والحذف يكتملان.
	if feature == 'mute':
		for ticket, peer in list(checking.items()):
			if peer[0] != config.OWNER_ID and (only is None or peer[0] == only):
				checking.pop(ticket)
		for token in [key for key, record in confirm.items()
				if record['user_id'] != config.OWNER_ID and (only is None or record['user_id'] == only)]:
			confirm.pop(token, None)
	for key, queue in list(queues.items()):
		if key[0] != config.OWNER_ID and (only is None or key[0] == only) and (feature != 'ready' or queue.ready):
			queues.pop(key)
	for task, key in list(pending.items()):
		if key[0] != config.OWNER_ID and (only is None or key[0] == only) and (feature != 'ready' or getattr(task, 'ready', False)):
			pending.pop(task)
			if not task.cancelling():
				task.cancel()


def mark_muted(db_user_id, chat_id, target_id, when, message_id=None):
	# البند 84: الكتم يسري من لحظة التنفيذ وحدها؛ ما سبقها من رسائل أو تعديلات أو تفاعل لا يُمسّ.
	# R06: يُحفظ مع الوقت ترتيب الرسالة داخل المحادثة، للفصل داخل الثانية نفسها.
	if target_id:
		since[(db_user_id, chat_id, target_id)] = (when, message_id)


def drop_since(user_id, chat_id=None, target_id=None):
	for key in list(since):
		if key[0] == user_id and (chat_id is None or key[1:] == (chat_id, target_id)):
			since.pop(key, None)


async def unmuted(user_id, chat_id=None, target_id=None):
	drop_since(user_id, chat_id, target_id)
	clear_confirms(user_id, chat_id, target_id)
	def matches(peer):
		return peer[0] == user_id and (chat_id is None or peer[1:] == (chat_id, target_id))
	for ticket, peer in list(checking.items()):
		if matches(peer):
			checking.pop(ticket)
	if chat_id is None:
		drop_since(user_id)
		await clear_queues(user_id)
	else:
		for key in list(queues):
			if key[:2] == (user_id, chat_id) and key[3:] == (target_id,):
				queues.pop(key)
		await cancel_pending(lambda task, key: matches((key[0], key[1], task.target_id)))


async def clear_queues(user_id=None, list_id=None):
	def matches(key):
		return (user_id is None or key[0] == user_id) and (list_id is None or key[2] == list_id)
	for key in list(queues):
		if matches(key):
			queues.pop(key, None)
	if user_id is not None:
		clear_confirms(user_id)
		drop_sequence(user_id)
	await cancel_pending(lambda task, key: matches(key))

async def cancel_pending(matches):
	waiting = []
	for task, key in list(pending.items()):
		if matches(task, key):
			pending.pop(task)
			if not task.cancelling():
				task.cancel()
			waiting.append(task)
	if waiting:
		await asyncio.gather(*waiting, return_exceptions=True)

locks = {}


async def reply(event, key, settings, target_id):
	# البند 47: قفل لكل (حساب، محادثة، شخص) يضمن ترتيب ردود الشخص نفسه، ويُحذف مفتاحه في finally.
	user_id, chat_id, _ = key
	ticket = (user_id, chat_id, target_id)
	entry = locks.setdefault(ticket, [asyncio.Lock(), 0])
	entry[1] += 1
	try:
		async with entry[0]:
			await deliver(event, key + (target_id,), settings)
	finally:
		entry[1] -= 1
		if not entry[1]:
			locks.pop(ticket, None)


async def load_queue(key, settings, valid):
	uid, _, list_id, _ = key
	row = await models.get_list(list_id, uid)
	if not row or not valid():
		return
	if row['is_ready'] and not permissions.allowed(uid, 'ready'):
		return
	items = stored_items(row['content'])
	if not items or sum(bool(queue) or queue.waiting for queue in queues.values()) >= 256:
		return
	queue = ReplyQueue(items, row['is_ready'], list_id=list_id, shuffle=settings['random_send'])
	queues[key] = queue
	return queue


async def prepare_queue(queue, key, client, settings, valid):
	waiting = queue.waiting
	if await queue.prepare_reply(key[0], client, settings):
		return valid()
	if valid():
		if waiting:
			queues[key] = finished[queue.ready]
		else:
			queues.pop(key, None)
	return False


async def deliver(event, key, settings):
	user_id, chat_id, _, _ = key
	task = asyncio.current_task()
	def valid():
		return pending.get(task) == key[:3] and user_id not in process_manager.blocked

	queue = queues.get(key)
	if queue is None:
		queue = await load_queue(key, settings, valid)
	if queue is None or queue is finished[queue.ready] or not valid():
		return
	task.ready = queue.ready
	if not await prepare_queue(queue, key, event.client, settings, valid):
		return
	mention = None if getattr(event, 'is_group', False) and event.sender_id == chat_id else event.sender_id
	try:
		await send_from(queue, event.client, chat_id, mention_id=mention, valid=valid)
	finally:
		if valid():
			await queue.end_reply(user_id, event.client)
			if not queue and not queue.waiting and valid():
				queues[key] = finished[queue.ready]


def take_confirm(token):
	# R06: الاستهلاك ذرّي بالرمز نفسه؛ الرمز القديم أو المنتهي لا يُرجع شيئاً.
	record = confirm.pop(token, None)
	if not record or record['expires'] < time.monotonic():
		return None
	return record


def clear_confirms(user_id, chat_id=None, target_id=None):
	# R06: التنظيف يخص الحساب (أو حالته بعينها) ولا يمسّ تأكيدات غيره.
	for token in [key for key, record in confirm.items()
			if record['user_id'] == user_id and (chat_id is None or (record['chat_id'], record['target_id']) == (chat_id, target_id))]:
		confirm.pop(token, None)


def pending_question(uid, chat, target, command):
	now = time.monotonic()
	for token, record in list(confirm.items()):
		if record['expires'] < now:
			confirm.pop(token, None)
		elif (record['user_id'], record['chat_id'], record['target_id']) == (uid, chat, target):
			if command:
				confirm.pop(token, None)
			else:
				return True
	return len(confirm) >= 512


async def ask_group(db_user_id, event, target_id, command=None):
	# البند 86: هوية مجموعة قد تكون عدة مشرفين، فلا حذف قبل موافقة صريحة، وتنبيه واحد لكل حالة.
	# R06: تنبيه واحد لكل حالة، ولا يُعاد السؤال لكل رسالة بعد قبول الكتم.
	if pending_question(db_user_id, event.chat_id, target_id, command):
		return True
	from managers import session_manager
	from telethon import Button
	from utils import localization as i18n
	bot = session_manager.bot_client
	if not bot:
		return True
	token = secrets.token_hex(8)
	record = dict(user_id=db_user_id, client=event.client, chat_id=event.chat_id, target_id=target_id,
		message_id=getattr(getattr(event, 'message', None), 'id', None), command=command,
		settings=None if command else await models.get_settings(db_user_id),
		expires=time.monotonic() + CONFIRM_TTL)
	buttons = [[Button.inline(i18n.text(db_user_id, 'mute.confirm_yes'), f'mute_group_yes_{token}'.encode()),
		Button.inline(i18n.text(db_user_id, 'mute.confirm_no'), f'mute_group_no_{token}'.encode())]]
	confirm[token] = record
	asyncio.get_running_loop().call_later(CONFIRM_TTL, confirm.pop, token, None)
	try:
		await bot.send_message(db_user_id, i18n.text(db_user_id, 'mute.confirm_group'), buttons=buttons)
	except Exception as e:
		confirm.pop(token, None)
		logging.warning("Mute confirm failed: %s", type(e).__name__)
		return True
	return True


async def accept_mute(record):
	from datetime import datetime, timezone
	from managers import access, session_manager
	uid, chat = record['user_id'], record['chat_id']
	user = await access.membership(uid)
	if not user or not user['is_approved'] or user['is_paused']:
		return
	if chat != record['target_id'] or session_manager.clients.get(uid) is not record['client']:
		return
	if uid in process_manager.blocked or not permissions.allowed(uid, 'mute') or time.monotonic() > record['expires']:
		return
	chat_name, target_name = record['command']
	await models.add_muted_user(uid, chat, chat_name, chat, target_name)
	mark_muted(uid, chat, chat, datetime.now(timezone.utc).replace(microsecond=0), record['message_id'])


async def confirm_group(record):
	if record.get('command'):
		return await accept_mute(record)
	# البند 86: بعد «نعم» تُحذف الرسالة وتُعالج كالمسار العادي، وبفشل الحذف لا رد (البند 45).
	try:
		await record['client'].delete_messages(record['chat_id'], [record['message_id']])
	except Exception as e:
		logging.warning("Mute delete failed: %s", type(e).__name__)
		return
	settings = record['settings']
	if not settings or not settings['mute_reply'] or not settings['active_list_id'] or record['user_id'] in process_manager.blocked:
		return
	event = SimpleNamespace(client=record['client'], chat_id=record['chat_id'], sender_id=None,
		message=SimpleNamespace(id=record['message_id']))
	key = (record['user_id'], record['chat_id'], settings['active_list_id'])
	task = asyncio.create_task(reply(event, key, settings, record['target_id']))
	task.target_id = record['target_id']
	pending[task] = key
	try:
		await task
	except asyncio.CancelledError:
		if asyncio.current_task().cancelling():
			raise
	except Exception as e:
		logging.warning("Mute reply failed: %s", type(e).__name__)
	finally:
		pending.pop(task, None)


async def process_mute_incoming(event, db_user_id: int, *, reply_enabled: bool = True) -> bool:
	ticket = object()
	target_id = client_events.identity(event)
	checking[ticket] = (db_user_id, event.chat_id, target_id)
	key = (db_user_id, event.chat_id, target_id)
	number = reserve(ticket, key)
	try:
		return await handle_muted(event, db_user_id, ticket, reply_enabled, target_id)
	finally:
		release(key, number)
		numbers.pop(ticket, None)
		checking.pop(ticket, None)

def before_start(start, date, mid):
	# R17: رسالة سابقة للحظة الكتم لا تُحذف، وفي الثانية نفسها يحكم ترتيب المعرّف داخل المحادثة.
	if start is None or date is None:
		return False
	start_date, start_id = start if isinstance(start, tuple) else (start, None)
	if start_date is not None and date < start_date:
		return True
	return bool(start_date is not None and date == start_date and start_id is not None and mid is not None and mid <= start_id)


async def send_reply(event, db_user_id, chat_id, target_id, settings, ticket):
	# R17: مهمة الرد تُسجَّل وتُنظَّف في مكان واحد، والإلغاء لا يُبتلع.
	key = (db_user_id, chat_id, settings['active_list_id'])
	# R06: الرد ينتظر دوره قبل إنشاء المهمة، فلا يسبق ردُّ رسالةٍ متأخرةٍ ردَّ رسالةٍ أقدم.
	entry = numbers.get(ticket)
	if entry is not None:
		await turn((db_user_id, chat_id, target_id), entry[1])
	task = asyncio.create_task(reply(event, key, settings, target_id))
	task.target_id = target_id
	pending[task] = key
	checking.pop(ticket)
	try:
		await task
	except asyncio.CancelledError:
		if asyncio.current_task().cancelling():
			raise
	except Exception as e:
		logging.warning("Mute reply failed: %s", type(e).__name__)
	finally:
		pending.pop(task, None)


async def handle_muted(event, db_user_id: int, ticket, reply_enabled: bool, target_id) -> bool:
	chat_id = event.chat_id
	if not target_id or not await models.is_user_muted(db_user_id, chat_id, target_id):
		return False
	if ticket not in checking:
		return True
	# البند 84: رسالة سابقة للحظة تنفيذ الكتم لا تُحذف ولا تستهلك عنصراً من القائمة.
	start = since.get((db_user_id, chat_id, target_id))
	date = getattr(getattr(event, 'message', None), 'date', None)
	mid = getattr(getattr(event, 'message', None), 'id', None)
	if before_start(start, date, mid):
		return True
	if target_id == chat_id and getattr(event, 'is_group', False) and start is None and reply_enabled:
		return await ask_group(db_user_id, event, target_id)
	try:
		await event.delete()
	except Exception as e:
		# البند 45: عند فشل الحذف أو فقدان الصلاحية أو الانقطاع لا رد ولا استهلاك لعنصر،
		# وسجل الكتم لا يتغيّر؛ تُحاول الرسالة التالية الحذف من جديد بلا فحص مسبق.
		logging.warning("Mute delete failed: %s", type(e).__name__)
		return True
	if not reply_enabled:
		return True
	settings = await models.get_settings(db_user_id)
	if ticket not in checking or not settings or not settings['mute_reply'] or not settings['active_list_id'] or db_user_id in process_manager.blocked:
		return True
	await send_reply(event, db_user_id, chat_id, target_id, settings, ticket)
	return True
