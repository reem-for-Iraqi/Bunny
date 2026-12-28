from utils import localization as i18n
import asyncio
import config
from weakref import WeakSet
import logging
from utils.ui import send_notification

active_processes = {}
kinds = {}
blocked = set()
limit = 5
silent = WeakSet()

def is_running(user_id, chat_id):
	return chat_id in active_processes.get(user_id, {})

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

def cancel_feature(feature):
	# Remove just the matching tasks, without waiting for network cleanup.
	for uid, tasks in list(active_processes.items()):
		if uid == config.OWNER_ID:
			continue
		for chat, task in list(tasks.items()):
			if feature not in getattr(task, 'features', ()):
				continue
			if isinstance(task, asyncio.Task):
				silent.add(task)
			task.cancel()
			remove_process(uid, chat, task)


async def start(user_id, chat_id, kind, work, *, feature=None):
	error = None
	current = asyncio.current_task()
	features = (feature or ('delete_all' if kind == 'delete' else kind),)
	if kinds.get((user_id, chat_id)) == 'prepare' and active_processes[user_id][chat_id] is current:
		features = current.features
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
	if user_id in blocked:
		error = 'tasks.paused'
	elif is_running(user_id, chat_id):
		error = 'tasks.busy'
	elif len(active_processes.get(user_id, {})) >= limit:
		error = 'tasks.limit'
	if error:
		if asyncio.iscoroutine(work):
			work.close()
		await send_notification(user_id, i18n.text(user_id, error), topic=error)
		return False
	task = asyncio.create_task(work) if asyncio.iscoroutine(work) else work
	task.features = features
	add_process(user_id, chat_id, task, kind)
	return True

def member_counts():
	counts = [len(items) for uid, items in active_processes.items() if uid != config.OWNER_ID and items]
	return sum(counts), len(counts)

async def stop_members():
	waiting = set()
	count = 0
	for uid, items in list(active_processes.items()):
		if uid == config.OWNER_ID:
			continue
		for key, task in list(items.items()):
			count += 1
			if isinstance(task, asyncio.Task):
				silent.add(task)
				waiting.add(task)
			else:
				waiting.update(task.pending)
			task.cancel()
			remove_process(uid, key, task)
	if waiting:
		await asyncio.gather(*waiting, return_exceptions=True)
	return count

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
		if not isinstance(task, asyncio.Task) or not task.cancelling():
			task.cancel()
		if isinstance(task, asyncio.Task):
			waiting.append(task)
		else:
			remove_process(user_id, key, task)
			waiting.extend(task.pending)
	if waiting:
		await asyncio.gather(*waiting, return_exceptions=True)
	for key, task in deletions:
		if task.cancelled() and not getattr(task, 'stop_reported', False):
			task.stop_reported = True
			progress = getattr(task, 'delete_progress', None)
			if not progress:
				await send_notification(user_id, i18n.text(user_id, 'delete.before', chat=key))
			elif not progress.sent:
				await send_notification(user_id, progress.summary(stopped=True, user_id=user_id))
	return count
