"""تذكيرات الملكية (117–123 و125): مهمة واحدة لكل حساب، وحالة دائمة مستقلة عن القاعدة والنسخ الاحتياطية."""
import asyncio
import json
import logging
import re
import secrets
import time
from pathlib import Path
from weakref import WeakValueDictionary
from telethon import Button, errors, events, functions, types
import config
from database import db, models, snapshots
from managers import permissions, process_manager
from utils import localization as i18n

PERIOD = 30
CONFIRM_SECONDS = 2
REQUEST_TIMEOUT = 10
BATCH = 100
# حد الرسالة الواحدة. البقية تبقى محفوظة وتظهر بعد تأكيد ما قبلها.
SHOWN = 10
FIELDS = {'chat': int, 'hash': int, 'kind': str, 'name': str, 'at': int, 'acted': bool, 'complete': bool, 'hold': bool}

users = {}
tasks = {}
wakes = {}
# نتيجة آخر فحص في الذاكرة فقط، حتى لا يُعرض رابط قديم بعد إعادة التشغيل.
views = {}
quiet = {}
no_profile = set()
# وقائع ما زال احتواؤها جاريًا، فلا يُعرض عنها وصف غير نهائي.
working = set()
confirmations = set()
gates = WeakValueDictionary()
loaded = None
writable = True


def gate(key):
	return gates.setdefault(key, asyncio.Lock())


def store_path():
	return Path(config.TRANSFER_REMINDERS).resolve()


def parse(raw):
	result = {}
	for uid, account in json.loads(raw)['users'].items():
		items = account['items']
		for item in items.values():
			if any(type(item[name]) is not kind for name, kind in FIELDS.items()):
				raise ValueError('Invalid reminder')
		result[int(uid)] = dict(notice=account['notice'], items=items)
	return result


def read(path):
	try:
		return parse(path.read_text(encoding='utf-8'))
	except FileNotFoundError:
		return {}
	except (ValueError, KeyError, TypeError, AttributeError):
		# لا يُمسح ملف تالف. يُحفظ جانبًا ويبدأ ملف جديد.
		path.replace(path.with_name(f'{path.name}.damaged-{time.time_ns()}'))
		logging.error('Ownership reminders unreadable, damaged file kept aside')
		return {}


async def ready():
	global loaded, writable
	path = store_path()
	if loaded == path:
		return
	async with gate('store'):
		if loaded == path:
			return
		try:
			value, usable = await asyncio.to_thread(read, path), True
		except OSError as exc:
			# لا كتابة فوق ملف لم نقدر نقرأه. التذكير يستمر من الذاكرة.
			logging.error('Ownership reminders unavailable: %s', type(exc).__name__)
			value, usable = {}, False
		users.clear()
		views.clear()
		users.update(value)
		writable = usable
		loaded = path


async def save():
	if not writable:
		return False
	async with gate('store'):
		data = json.dumps(dict(version=1, users=users), ensure_ascii=False).encode()
		try:
			await db.complete(snapshots.atomic, store_path(), data)
		except OSError as exc:
			logging.error('Ownership reminders not saved: %s', type(exc).__name__)
			return False
	return True


def public_name(entity):
	name = entity.username or next((item.username for item in entity.usernames or [] if item.active), None)
	return name if re.fullmatch('[a-zA-Z0-9_]{1,32}', name or '') else None


async def add(uid, chat, former, person, date):
	await ready()
	async with gate(uid):
		account = users.setdefault(uid, dict(notice=None, items={}))
		# نقل جديد لنفس المحادثة يعني أن الواقعة السابقة انتهت، فلا يتكرر تذكيرها.
		for token in [key for key, item in account['items'].items() if item['chat'] == chat.id]:
			del account['items'][token]
		token = secrets.token_hex(8)
		person = person if isinstance(person, types.User) and not person.min and person.id == former else None
		account['items'][token] = dict(chat=chat.id, hash=chat.access_hash, kind='channel' if chat.broadcast else 'group',
			name=chat.title, at=int(date.timestamp()), former=former, former_hash=person and person.access_hash,
			acted=False, complete=False, hold=False)
		working.add(token)
		views.setdefault(uid, {})[token] = dict(link=public_name(chat), former=contact_name(person))
		await save()
	return token


async def settle(uid, token, acted, complete):
	working.discard(token)
	async with gate(uid):
		item = users.get(uid, {}).get('items', {}).get(token)
		if item is None:
			return
		item.update(acted=acted, complete=complete)
		await save()
	start(uid, now=True)


def start(uid, *, now=False):
	"""تشغيل مهمة الحساب إن كانت له وقائع، أو إيقاظ القائمة منها عند وصول واقعة."""
	if not users.get(uid, {}).get('items'):
		return
	task = tasks.get(uid)
	if task is None or task.done() or task.cancelling():
		wakes[uid] = asyncio.Event()
		task = tasks[uid] = asyncio.create_task(run(uid))
		# سحب صلاحية الحماية يوقف المهمة بالمسار المشترك نفسه.
		process_manager.features_by_task[task] = ('transfer',)
		process_manager.task_owners[task] = uid
		task.add_done_callback(lambda done: finished(uid, done))
	if now:
		wakes[uid].set()


def finished(uid, task):
	if tasks.get(uid) is task:
		tasks.pop(uid)
		wakes.pop(uid, None)


async def resume(uid):
	await ready()
	start(uid)


async def resume_members():
	await ready()
	for uid in list(users):
		if uid != config.OWNER_ID:
			start(uid)


async def halt(uid):
	task = tasks.pop(uid, None)
	wakes.pop(uid, None)
	if task and not task.done():
		task.cancel()
		await asyncio.gather(task, return_exceptions=True)
	views.pop(uid, None)
	no_profile.discard(uid)


async def suspend(uid):
	# الإيقاف يعلّق التذكير ويحفظه. بعد إزالة العضوية يلزم إثبات الملكية قبل الاستئناف.
	await halt(uid)
	await ready()
	if uid not in users:
		return
	try:
		user = await models.get_user(uid)
		if user and user['is_approved']:
			return
	except Exception as exc:
		# عند جهل حالة العضوية يُطلب إثبات الملكية احتياطًا، ولا يتعطل إيقاف الجلسة.
		logging.warning('Ownership membership unknown: %s', type(exc).__name__)
	async with gate(uid):
		for item in users[uid]['items'].values():
			item['hold'] = True
		await save()


async def forget(uid):
	"""تسجيل الخروج أو حذف العضو مع بياناته. يعيد False إذا لم يثبت الحذف من القرص."""
	await halt(uid)
	await ready()
	async with gate(uid):
		account = users.pop(uid, None)
		if account:
			await erase(uid, account['notice'])
			if not await save():
				# تُحفظ في الذاكرة حتى تحذفها المحاولة التالية.
				users[uid] = account
				return False
	return writable


async def eligible(uid):
	if uid in process_manager.blocked or not permissions.allowed(uid, 'transfer'):
		return False
	return await db.fetchone('''SELECT 1 FROM users JOIN settings USING(user_id) JOIN sessions USING(user_id)
		WHERE user_id=? AND is_approved=1 AND is_paused=0 AND is_active=1 AND logout_pending=0''', (uid,))


async def pause(uid):
	event = wakes[uid]
	try:
		await asyncio.wait_for(event.wait(), PERIOD)
	except TimeoutError:
		return False
	event.clear()
	return True


async def run(uid):
	# طلب إيقاف تزامن مع خطأ من القاعدة يصل كخطأ فقط، فيُفحص الإيقاف نفسه قبل كل دورة.
	task = asyncio.current_task()
	while not task.cancelling():
		# الواقعة الجديدة أُثبتت ملكيتها قبل لحظات، فيُرسل تنبيهها دون فحص آخر.
		new = await pause(uid)
		try:
			if not await eligible(uid):
				return
			if not new:
				await inspect(uid)
			if not await deliver(uid):
				return
		except Exception as exc:
			logging.warning('Ownership reminder delayed: %s', type(exc).__name__)


async def ask(uid, client, request):
	"""نتيجة الطلب، أو None عند تعذّره. الرفض الصريح للوصول يصل كخطأ إلى المستدعي."""
	if time.monotonic() < quiet.get(uid, 0):
		return None
	try:
		return await asyncio.wait_for(client(request), REQUEST_TIMEOUT)
	except errors.FloodWaitError as exc:
		quiet[uid] = time.monotonic() + exc.seconds + 1
	except (errors.BadRequestError, errors.ForbiddenError):
		raise
	except Exception as exc:
		logging.warning('Ownership check failed: %s', type(exc).__name__)
	return None


async def fetch(uid, client, items):
	query = functions.channels.GetChannelsRequest([types.InputChannel(item['chat'], item['hash']) for item in items])
	try:
		found = await ask(uid, client, query)
	except (errors.BadRequestError, errors.ForbiddenError) as exc:
		if len(items) > 1:
			# محادثة واحدة مرفوضة لا تحجب نتيجة البقية.
			result = {}
			for item in items:
				result.update(await fetch(uid, client, [item]))
			return result
		return {items[0]['chat']: None} if isinstance(exc, errors.ChannelPrivateError) else {}
	return {chat.id: chat for chat in found.chats} if found else {}


async def excluded(uid, client, item):
	# رد مستقل ثانٍ من تيليجرام. المالك لا يُمنع من محادثته، فاجتماع الرفضين يثبت زوالها.
	query = functions.channels.GetParticipantRequest(types.InputChannel(item['chat'], item['hash']), types.InputPeerSelf())
	try:
		await ask(uid, client, query)
	except (errors.ChannelPrivateError, errors.UserNotParticipantError):
		return True
	except (errors.BadRequestError, errors.ForbiddenError):
		pass
	return False


async def owned(uid, client, item, chats):
	"""True عند ثبوت الملكية، وFalse عند ثبوت زوالها، وNone عند تعذّر الحسم."""
	if item['chat'] not in chats:
		return None
	chat = chats[item['chat']]
	if isinstance(chat, types.Channel):
		return None if chat.min else bool(chat.creator)
	return False if await excluded(uid, client, item) else None


def contact_name(user):
	if not isinstance(user, types.User) or user.deleted or user.bot:
		return None
	return public_name(user)


async def former_names(uid, client, items):
	people = {item['former']: item['former_hash'] for item in items if item['former_hash'] is not None}
	if not people:
		return {}
	try:
		found = await ask(uid, client, functions.users.GetUsersRequest([types.InputUser(*pair) for pair in people.items()]))
	except (errors.BadRequestError, errors.ForbiddenError):
		return {}
	return {user.id: contact_name(user) for user in found or () if isinstance(user, types.User)}


async def inspect(uid):
	"""فحص مجمّع واحد قبل التذكير المتكرر. لا يعيد أي إجراء حماية."""
	from managers import session_manager
	client = session_manager.clients.get(uid)
	items = dict(users.get(uid, {}).get('items', {}))
	views[uid] = {token: view for token, view in views.get(uid, {}).items() if token not in items}
	if client is None or not client.is_connected():
		return
	rows = list(items.values())
	chats = {}
	for offset in range(0, len(rows), BATCH):
		chats.update(await fetch(uid, client, rows[offset:offset + BATCH]))
	verdicts = {token: await owned(uid, client, item, chats) for token, item in items.items()}
	names = await former_names(uid, client, [items[token] for token, state in verdicts.items() if state])
	async with gate(uid):
		await apply_verdicts(uid, items, verdicts, chats, names)


async def apply_verdicts(uid, items, verdicts, chats, names):
	current = users.get(uid, {}).get('items', {})
	changed = False
	for token, state in verdicts.items():
		if state is None or token not in current:
			continue
		item = items[token]
		if state:
			chat = chats[item['chat']]
			views.setdefault(uid, {})[token] = dict(link=public_name(chat), former=names.get(item['former']))
			changed = changed or item['hold'] or item['name'] != chat.title
			item.update(name=chat.title, hold=False)
		else:
			del current[token]
			changed = True
	if changed:
		await save()


def title(item):
	return ' '.join(item['name'].split())[:128]


def chat_link(item, view):
	# الاسم العام من فحص حديث فقط. رابط المعرّف ثابت الوجهة.
	name = view and view['link']
	return f'https://t.me/{name}' if name else f"https://t.me/c/{item['chat']}/1"


def former_button(item, view, label, profile):
	name = view and view['former']
	if name:
		return Button.url(label, 'https://t.me/' + name)
	if profile and item['former']:
		return types.KeyboardInlineButton(label, types.InputInlineButtonTypeUserProfile(types.InputUser(item['former'], 0)))
	return None


def item_buttons(uid, token, item, prefix, links, profile):
	view = views.get(uid, {}).get(token)
	rows = []
	if links:
		label = prefix + i18n.text(uid, 'block_transfer.contact')
		button = former_button(item, view, label, profile)
		if button:
			rows.append([button])
		kind = 'block_transfer.open_channel' if item['kind'] == 'channel' else 'block_transfer.open_group'
		rows.append([Button.url(prefix + i18n.text(uid, kind), chat_link(item, view))])
	rows.append([Button.inline(prefix + '\u2705 ' + i18n.text(uid, 'block_transfer.checked'), f'transfer_ok_{token}'.encode())])
	return rows


def item_ids(uid, token, item, links):
	view = views.get(uid, {}).get(token)
	lines = []
	if not links:
		lines.append(i18n.text(uid, 'block_transfer.chat_id', id=f"-100{item['chat']}"))
	if item['former'] and not (links and view and view['former']):
		lines.append(i18n.text(uid, 'block_transfer.previous', uid=item['former']))
	return lines


def single(uid, token, item, links):
	say = lambda key, **values: i18n.text(uid, 'block_transfer.' + key, **values)
	lines = ['\u26a0\ufe0f ' + say('alert'), say('moved', name=title(item))]
	if item['acted']:
		lines.append(say('protected'))
	if not item['complete']:
		lines.append(say('incomplete'))
	lines.append(say('still_yours' if token in views.get(uid, {}) else 'unverified'))
	return '\n\n'.join(lines + item_ids(uid, token, item, links) + [say('repeat')])


def several(uid, shown, hidden, links):
	say = lambda key, **values: i18n.text(uid, 'block_transfer.' + key, **values)
	blocks = ['\u26a0\ufe0f ' + say('alert'), say('moved_many')]
	for number, (token, item) in enumerate(shown, 1):
		lines = [f'{number}. «{title(item)}»']
		if item['acted']:
			lines.append(say('protected_one'))
		if not item['complete']:
			lines.append(say('incomplete'))
		lines.append(say('yours_one' if token in views.get(uid, {}) else 'unverified_one'))
		blocks.append('\n'.join(lines + item_ids(uid, token, item, links)))
	if hidden:
		blocks.append(say('more', count=hidden))
	return '\n\n'.join(blocks + [say('check_many'), say('repeat')])


def render(uid, *, links=True, profile=True):
	items = [(token, item) for token, item in users[uid]['items'].items() if not item['hold'] and token not in working]
	if not items:
		return None
	shown = items[:SHOWN]
	if len(items) == 1:
		text = single(uid, *shown[0], links)
	else:
		text = several(uid, shown, len(items) - len(shown), links)
	rows = []
	for number, (token, item) in enumerate(shown, 1):
		rows += item_buttons(uid, token, item, '' if len(items) == 1 else f'{number} · ', links, profile)
	return text, rows


async def post(uid, method, *args, **kwargs):
	"""إرسال أو تحديث. إذا رفض تيليجرام زرًا يُستبدل بالمعرّف ويبقى زر التأكيد."""
	for links, profile in ((True, True), (True, False), (False, False)):
		if profile and uid in no_profile:
			continue
		content = render(uid, links=links, profile=profile)
		if content is None:
			return None
		try:
			return await method(uid, *args, content[0], buttons=content[1], parse_mode=None, link_preview=False, **kwargs)
		except errors.MessageNotModifiedError:
			return None
		except errors.BadRequestError as exc:
			if profile:
				no_profile.add(uid)
			logging.warning('Ownership reminder buttons refused: %s', type(exc).__name__)
		except Exception as exc:
			logging.warning('Ownership reminder not sent: %s', type(exc).__name__)
			return None
	return None


async def erase(uid, message_id):
	from managers import session_manager
	bot = session_manager.bot_client
	if not bot or not message_id:
		return
	try:
		await bot.delete_messages(uid, message_id)
	except Exception as exc:
		logging.warning('Ownership reminder cleanup failed: %s', type(exc).__name__)


async def deliver(uid):
	from managers import session_manager
	async with gate(uid):
		account = users.get(uid)
		if not account:
			return False
		if not account['items']:
			await drop(uid)
			return False
		bot = session_manager.bot_client
		sent = await post(uid, bot.send_message, silent=False) if bot else None
		if sent:
			old, account['notice'] = account['notice'], sent.id
			await save()
			await erase(uid, old)
	return True


async def drop(uid):
	account = users.pop(uid)
	views.pop(uid, None)
	await save()
	await erase(uid, account['notice'])


async def acknowledge(event, bot):
	uid = event.sender_id
	token = event.data.decode().removeprefix('transfer_ok_')
	try:
		await event.answer()
	except Exception as exc:
		logging.warning('Ownership button answer failed: %s', type(exc).__name__)
	await ready()
	async with gate(uid):
		account = users.get(uid, {})
		known = account.get('items', {}).pop(token, None)
		current = account.get('notice')
		if known and account['items']:
			await save()
			if current:
				await post(uid, bot.edit_message, current)
		elif known:
			await drop(uid)
	if event.message_id != current:
		# زر من إشعار أقدم لم يُحذف.
		await erase(uid, event.message_id)
	if not known:
		return
	if uid not in users:
		await halt(uid)
	task = asyncio.create_task(confirm(uid, bot))
	confirmations.add(task)
	task.add_done_callback(confirmations.discard)


async def confirm(uid, bot):
	try:
		message = await bot.send_message(uid, i18n.text(uid, 'block_transfer.stopped'), parse_mode=None, silent=True)
	except Exception as exc:
		logging.warning('Ownership confirmation not sent: %s', type(exc).__name__)
		return
	await asyncio.sleep(CONFIRM_SECONDS)
	await erase(uid, message.id)


def register(bot):
	bot.add_event_handler(lambda e: acknowledge(e, bot), events.CallbackQuery(pattern=rb'transfer_ok_[0-9a-f]{16}$'))
