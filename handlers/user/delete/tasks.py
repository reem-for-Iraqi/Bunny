from utils import localization as i18n
import logging
import asyncio
from contextlib import aclosing, nullcontext
from dataclasses import dataclass, replace
from database import exclusions
from handlers.user import confirmation, redo
from managers import limits, permissions, process_manager
from utils.ui import send_notification
from telethon import types
from .engine import batches, execute_delete_units
from .checks import has_delete_permission, get_chat_info, resolve_message_group
from .progress import Progress

PREVIEW_LIMIT = 1000

def message_topic(msg):
	reply = getattr(msg, 'reply_to', None)
	if reply is None:
		return None
	return getattr(reply, 'reply_to_top_id', None) or getattr(reply, 'reply_to_msg_id', None)

def matches(msg, chat_id, low, high, cmd_id, sender):
	if msg.id == cmd_id or msg.id < low or (high and msg.id >= high):
		return False
	if getattr(msg, 'chat_id', chat_id) != chat_id:
		return False
	return sender in (None, 'me') or getattr(msg, 'sender_id', None) == sender


async def history(client, chat_id, options):
	# البند 182: انتظار القراءة صامت ضمن الحد، ثم تُستأنف من آخر رسالة وصلت.
	while True:
		stream = client.iter_messages(chat_id, **options)
		try:
			async with aclosing(stream) if hasattr(stream, 'aclose') else nullcontext(stream):
				async for msg in stream:
					options['max_id'] = msg.id
					yield msg
			return
		except limits.WAITS as exc:
			await limits.pause(exc)


async def messages_in_range(client, chat_id, low, high, cmd_id, own, topic=None, from_user=None):
	me = await client.get_me() if own and not from_user else None
	options = {'min_id': max(0, low - 1), 'max_id': high}
	if from_user:
		options['from_user'] = from_user
	async with aclosing(history(client, chat_id, options)) as rows:
		async for msg in rows:
			if not matches(msg, chat_id, low, high, cmd_id, from_user):
				continue
			if topic is not None and message_topic(msg) != topic:
				continue
			if own and not (msg.out or (me is not None and msg.sender_id == me.id)):
				continue
			yield msg

async def history_state(client, chat_id, count, high=0, cmd_id=None, topic=None):
	# Read the same scope and album units as execution, with a fixed work ceiling.
	try:
		seen = set()
		async with aclosing(messages_in_range(client, chat_id, 0, high, cmd_id, False, topic)) as rows:
			scanned = 0
			async for msg in rows:
				gid = getattr(msg, 'grouped_id', None)
				seen.add(('g', gid) if gid else ('m', msg.id))
				if len(seen) > count:
					return 'smaller'
				scanned += 1
				if scanned >= 10000:
					return 'unknown'
		return 'covers'
	except Exception:
		return 'unknown'


async def covers_history(client, chat_id, count):
	return await history_state(client, chat_id, count) == 'covers'

class Refused(Exception):
	"""The reason is already a message key."""


@dataclass(frozen=True)
class Scope:
	"""ما يُحذف بالضبط. المعاينة والتنفيذ والإعادة تقرأ النطاق نفسه."""
	count: int | None
	own: bool
	low: int = 0
	high: int = 0
	cmd_id: int | None = None
	topic: int | None = None
	from_user: object = None

	def messages(self, client, chat_id):
		return messages_in_range(client, chat_id, self.low, self.high, self.cmd_id, self.own, self.topic, self.from_user)

	def whole(self):
		return self.count is None and not self.low and self.from_user is None

	def rest(self, progress):
		high = self.high if progress.lowest is None else progress.lowest
		return replace(self, high=high, count=self.count if self.count is None else max(0, self.count - progress.units))


async def edge_bounds(client, chat_id, edges, cmd_id):
	start, end = sorted(edges)
	low, high = start, end + 1
	if start != cmd_id:
		ids, _ = await resolve_message_group(client, chat_id, start, boundary=True)
		low = min(ids)
	if end != cmd_id:
		ids, _ = await resolve_message_group(client, chat_id, end, boundary=True)
		high = max(ids) + 1
	return low, high


def scope_source(event, chat, own, target_id):
	"""الموضوع والمرسل اللذان يقيدان القراءة."""
	if getattr(chat, 'forum', False):
		topic = message_topic(event.message)
		if topic is None:
			raise Refused('delete.topic')
		return topic, None if own else target_id
	if own:
		return None, 'me' if isinstance(chat, (types.Channel, types.Chat)) else None
	return None, target_id or None


async def build_scope(event, chat, count, cmd_id, own, edges, start, target_id):
	low, high = 0, cmd_id or 0
	if start:
		# قرار المالك 31 ديسمبر 2026: الرسالة المردود عليها تُحذف أيضاً، فالحدّ شامل لها.
		high = start + 1
	if edges:
		low, high = await edge_bounds(event.client, event.chat_id, edges, cmd_id)
	topic, from_user = scope_source(event, chat, own, target_id)
	return Scope(count, own, low, high, cmd_id, topic, from_user)


async def admit(event, chat, own, cmd_id):
	if not cmd_id:
		return
	if not await has_delete_permission(event.client, chat, event.chat_id, own):
		raise Refused('delete.permission')
	# البند 129: فشل حذف رسالة الأمر تجميلي وله بديل، ويُسجَّل بدل ابتلاعه.
	try:
		await event.delete()
	except Exception as e:
		logging.warning("Command message delete failed: %s", type(e).__name__)


async def full_allowed(client, chat_id, user_id, scope):
	if scope.count is None or scope.own:
		return True
	if await history_state(client, chat_id, scope.count, scope.high, scope.cmd_id, scope.topic) == 'smaller':
		return True
	process_manager.tag('delete_all')
	return await permissions.require(user_id, 'delete_all')


async def whole_total(client, chat_id, topic):
	options = {'reply_to': topic} if topic is not None else {}
	return (await client.get_messages(chat_id, limit=0, **options)).total


async def measure(client, chat_id, scope):
	"""عدد ما سيُحذف ودقته، وعدد المستثنى ضمن النطاق نفسه."""
	async with exclusions.shared(chat_id) as entry:
		_, ids, groups = entry
		if scope.whole():
			total = await whole_total(client, chat_id, scope.topic)
			# استثناءات لرسائل اختفت قد تساوي العدد أو تزيد عليه، فيُعدّ الموجود فعلًا بدل اعتباره صفرًا.
			if total > len(ids):
				return total - len(ids), len(ids), 'about'
		found = kept = scanned = 0
		async with aclosing(scope.messages(client, chat_id)) as rows, aclosing(batches(rows, scope.count)) as stream:
			async for batch in stream:
				blocked = sum(gid in groups or not ids.isdisjoint(unit) for gid, unit in batch)
				kept += blocked
				found += len(batch) - blocked
				scanned += sum(len(unit) for _, unit in batch)
				if scanned >= PREVIEW_LIMIT:
					if scope.count is None:
						return found, kept, 'more_than'
					return scope.count - kept, kept, 'about'
	return found, kept, None


async def confirmed(client, chat_id, user_id, name, scope):
	"""البند 183: سؤال داخل المحادثة قبل أي حذف يشمل رسائل الآخرين."""
	if scope.own:
		return True
	count, excluded, accuracy = await measure(client, chat_id, scope)
	if not count:
		return True
	amount = i18n.text(user_id, 'delete.' + accuracy, count=count) if accuracy else count
	text = i18n.text(user_id, 'delete.confirm', chat=name, count=amount, excluded=excluded)
	return await confirmation.in_chat(user_id, client, chat_id, text, scope.topic)


def redo_rows(user_id, chat_id, scope, stop, ask=False):
	# الإعادة تحمل الصلاحيات نفسها التي بدأ بها العمل، وتُفحص كلها من جديد.
	features = process_manager.features_by_task.get(asyncio.current_task()) or ('delete_all',)

	async def again(client):
		work = resume(client, chat_id, user_id, scope, features[1:], ask)
		await process_manager.start(user_id, chat_id, 'delete', work, feature=features[0])
	return redo.buttons(user_id, chat_id, again, stop.seconds)


def label(client_chat, chat_id):
	return getattr(client_chat, 'title', None) or str(chat_id)


def begin(name, chat_id):
	progress = Progress(name, chat_id)
	asyncio.current_task().delete_progress = progress
	return progress


async def execute(client, chat, chat_id, user_id, scope, progress):
	def again(state):
		return redo_rows(user_id, chat_id, scope.rest(state), state.stop)
	async with aclosing(scope.messages(client, chat_id)) as messages:
		await execute_delete_units(client, chat, chat_id, user_id, progress, messages, scope.count, scope.own, again)


async def resume(client, chat_id, user_id, scope, features=(), ask=False):
	# البند 182: الإعادة تكمل النطاق نفسه ولا تسأل مرة ثانية، إلا إذا وقع التوقف قبل جواب السؤال الأول.
	for name in features:
		process_manager.tag(name)
		if not await permissions.require(user_id, name):
			return
	progress = begin(str(chat_id), chat_id)
	try:
		chat, progress.name = await get_chat_info(client, chat_id)
		if ask and not await agreed(client, chat_id, user_id, progress.name, scope):
			return
		ask = False
		await execute(client, chat, chat_id, user_id, scope, progress)
	except limits.Stopped as stop:
		await waiting(user_id, chat_id, scope, progress, stop, ask)
	except Exception as e:
		logging.warning("History unavailable: %s", type(e).__name__)
		await send_notification(user_id, i18n.text(user_id, 'delete.failed'), group='delete')


async def waiting(user_id, chat_id, scope, progress, stop, ask=True):
	# انتظار طويل قبل أول حذف: إشعار واحد بالمدة، ومعه زر الإعادة إن اكتمل النطاق.
	progress.halt(stop)
	progress.sent = True
	extra = {'rows': redo_rows(user_id, chat_id, scope, stop, ask)} if scope else {}
	await send_notification(user_id, progress.summary(user_id=user_id), group='delete', chat_id=chat_id, **extra)


async def approve(client, chat_id, user_id, name, scope):
	# لم يبدأ شيء بعد، فإيقاف السؤال لا يحتاج تقريرًا.
	task = asyncio.current_task()
	task.stop_reported = True
	approved = await confirmed(client, chat_id, user_id, name, scope)
	task.stop_reported = False
	return approved


async def agreed(client, chat_id, user_id, name, scope):
	return await full_allowed(client, chat_id, user_id, scope) and await approve(client, chat_id, user_id, name, scope)


async def run_delete(event, user_id, count, cmd_id, own=False, edges=None, start=None, target_id=None):
	chat_id, client = event.chat_id, event.client
	progress = begin(label(getattr(event, 'chat', None), chat_id), chat_id)
	scope, ask = None, True
	try:
		chat, progress.name = await get_chat_info(client, chat_id)
	except limits.Stopped as stop:
		return await waiting(user_id, chat_id, scope, progress, stop)
	except Exception:
		return await send_notification(user_id, i18n.text(user_id, 'delete.permission'), group='delete')
	try:
		await admit(event, chat, own, cmd_id)
		scope = await build_scope(event, chat, count, cmd_id, own, edges, start, target_id)
		if await agreed(client, chat_id, user_id, progress.name, scope):
			ask = False
			await execute(client, chat, chat_id, user_id, scope, progress)
	except Refused as exc:
		await send_notification(user_id, i18n.text(user_id, str(exc)), group='delete')
	except limits.Stopped as stop:
		await waiting(user_id, chat_id, scope, progress, stop, ask)
	except Exception as e:
		logging.warning("History unavailable: %s", type(e).__name__)
		await send_notification(user_id, i18n.text(user_id, 'delete.album') if edges else i18n.text(user_id, 'delete.failed'), group='delete')

async def handle_delete_messages(event, db_user_id, count=None, cmd_msg_id=None, start=None):
	await run_delete(event, db_user_id, count, cmd_msg_id, start=start)

async def handle_delete_range(event, db_user_id, start_id, end_id, cmd_msg_id=None, target_id=None):
	await run_delete(event, db_user_id, None, cmd_msg_id, edges=(start_id, end_id), target_id=target_id)

async def handle_delete_my_messages(event, db_user_id, count=None, cmd_msg_id=None, start=None):
	await run_delete(event, db_user_id, count, cmd_msg_id, own=True, start=start)
