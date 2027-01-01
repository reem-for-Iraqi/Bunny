import asyncio
import logging
from contextlib import contextmanager
from weakref import WeakKeyDictionary, WeakSet

import config
from utils import localization as i18n
from utils.ui import send_notification

# البند 128: ملكية التنظيف — هذا الملف يملك مهام الحساب (active_processes وكيانه)،
# وmute_incoming يملك طوابير الكتم، وclient_events يملك ذاكرته (seen وألبومات الوارد)،
# وmedia_cache يملك مراجع الوسائط، وsession_manager ينسّق بينها عند الإيقاف وإزالة العضو.
active_processes = {}
kinds = {}
blocked = set()
limit = 5
silent = WeakSet()
stopping = WeakSet()
features_by_task = WeakKeyDictionary()
task_owners = WeakKeyDictionary()
handlers = {}
in_flight = {}

def tag(name, *, replace=False):
	task = asyncio.current_task()
	previous = () if replace else features_by_task.get(task, ())
	features_by_task[task] = (*previous, name)

@contextmanager
def track_handler(uid):
	task = asyncio.current_task()
	active = handlers.setdefault(uid, set())
	active.add(task)
	try:
		yield
	finally:
		active.discard(task)
		if not active:
			handlers.pop(uid, None)


async def cancel_handlers(user_id):
	tasks = list(handlers.get(user_id, ()))
	for task in tasks:
		if not task.cancelling():
			task.cancel()
	if tasks:
		await asyncio.gather(*tasks, return_exceptions=True)

async def dispatch(uid, feature, handler, *args):
	# R04: السياسة الفعّالة للحساب نفسه عند الإرسال، لا عضوية الجدول المركزي وحدها؛
	# والمنع لا يُرسل رسالة لكل حدث، فيُفحص allowed لا require.
	from managers import permissions
	if uid != config.OWNER_ID and not permissions.allowed(uid, feature):
		return False
	task = asyncio.current_task()
	in_flight[task] = uid, feature
	try:
		return await handler(*args)
	finally:
		in_flight.pop(task, None)


def is_running(user_id: int, chat_id: int) -> bool:
	return chat_id in active_processes.get(user_id, {})


def process_for(user_id: int, chat_id: int):
	# البند 127: قراءة حالة العملية تمرّ من مدير العمليات، لا من بنيته الداخلية.
	return active_processes.get(user_id, {}).get(chat_id)


def has_processes(user_id: int) -> bool:
	# البند 127: هل لهذا الحساب عمليات قائمة.
	return bool(active_processes.get(user_id))

def remove_process(user_id, chat_id, expected=None):
	tasks = active_processes.get(user_id)
	if not tasks or tasks.get(chat_id) is not (expected or asyncio.current_task()):
		return
	del tasks[chat_id]
	kinds.pop((user_id, chat_id), None)
	if not tasks:
		active_processes.pop(user_id, None)

def finished(user_id, chat_id, task):
	remove_process(user_id, chat_id, task)
	if not task.cancelled() and task.exception():
		logging.error("Task failed for user %s: %s", user_id, type(task.exception()).__name__)

def add_process(user_id, chat_id, task, kind='send'):
	active_processes.setdefault(user_id, {})[chat_id] = task
	kinds[user_id, chat_id] = kind
	if isinstance(task, asyncio.Task):
		task.add_done_callback(lambda done: finished(user_id, chat_id, done))

def cancel(uid, chat, task, *, quiet=False):
	if isinstance(task, asyncio.Task):
		if quiet:
			silent.add(task)
		if not task.cancelling():
			task.cancel()
		# finished() releases the slot only after all finally blocks have run.
		return (task,)
	if task not in stopping:
		stopping.add(task)
		task.cancel()
		if not task.pending:
			remove_process(uid, chat, task)
		else:
			def settled(_):
				if all(t.done() for t in task.pending):
					remove_process(uid, chat, task)
			for pending in task.pending:
				pending.add_done_callback(settled)
	return tuple(task.pending)

def member_tasks():
	return [(uid, chat, task) for uid, items in active_processes.items()
		if uid != config.OWNER_ID for chat, task in items.items()]

def cancel_feature(feature, only=None):
	# البند 26: سحب صلاحية من عضو واحد يلغي عملياته هو وحدها، والمنع المركزي يلغي للجميع.
	for task, (uid, name) in list(in_flight.items()):
		if uid != config.OWNER_ID and name == feature and not task.cancelling() and (only is None or uid == only):
			task.cancel()
	for uid, chat, task in member_tasks():
		if (only is None or uid == only) and feature in features_by_task.get(task, ()):
			cancel(uid, chat, task, quiet=True)
	# مهام مستقلة موسومة بميزة ولا تتبع محادثة، مثل إشعار المراقبة.
	for task, names in list(features_by_task.items()):
		owner = task_owners.get(task)
		if owner is None or owner == config.OWNER_ID:
			continue
		if feature in names and not task.done() and not task.cancelling() and (only is None or owner == only):
			task.cancel()

def unavailable(user_id, chat_id):
	if user_id in blocked:
		return 'tasks.paused'
	if is_running(user_id, chat_id):
		return 'tasks.busy'
	if len(active_processes.get(user_id, {})) >= limit:
		return 'tasks.limit'

async def start(user_id, chat_id, kind, work, *, feature=None):
	current = asyncio.current_task()
	features = (feature or ('delete_all' if kind == 'delete' else kind),)
	if kinds.get((user_id, chat_id)) == 'prepare' and active_processes[user_id][chat_id] is current:
		features = features_by_task[current]
		remove_process(user_id, chat_id, current)
	if current.cancelling():
		if asyncio.iscoroutine(work):
			work.close()
		return False
	from managers import permissions
	for name in features:
		if name != 'prepare' and not permissions.allowed(user_id, name):
			if asyncio.iscoroutine(work):
				work.close()
			await permissions.require(user_id, name)
			return False
	error = unavailable(user_id, chat_id)
	if error:
		if asyncio.iscoroutine(work):
			work.close()
		await send_notification(user_id, i18n.text(user_id, error), topic=error, group='work')
		return False
	task = asyncio.create_task(work) if asyncio.iscoroutine(work) else work
	features_by_task[task] = features
	add_process(user_id, chat_id, task, kind)
	return True

def member_counts():
	counts = [len(items) for uid, items in active_processes.items() if uid != config.OWNER_ID and items]
	return sum(counts), len(counts)

async def stop_members():
	items = member_tasks()
	waiting = [t for uid, key, task in items for t in cancel(uid, key, task, quiet=True)]
	await asyncio.gather(*waiting, return_exceptions=True)
	return len(items)

async def stop(user_id, chat_id=None, kind=None):
	targets = list(active_processes.get(user_id, {}).items())
	waiting = []
	deletions = []
	count = 0
	for key, task in targets:
		if chat_id is not None and chat_id != key:
			continue
		if kind and kind != kinds.get((user_id, key)):
			continue
		count += 1
		if kinds.get((user_id, key)) == 'delete':
			deletions.append((key, task))
		waiting.extend(cancel(user_id, key, task))
	if waiting:
		await asyncio.gather(*waiting, return_exceptions=True)
	await report_stopped(user_id, deletions)
	return count

async def report_stopped(user_id, deletions):
	for key, task in deletions:
		if task.cancelled() and not getattr(task, 'stop_reported', False):
			task.stop_reported = True
			progress = getattr(task, 'delete_progress', None)
			if not progress:
				await send_notification(user_id, i18n.text(user_id, 'delete.before', chat=key), group='delete', chat_id=key)
			elif not progress.sent:
				await send_notification(user_id, progress.summary(stopped=True, user_id=user_id), group='delete', chat_id=key)
