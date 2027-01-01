"""البند 198: إشعار واحد ظاهر لكل عملية. الجديد يحذف السابق، والجلسة تحذف ما تجاوز حد البوت."""
import asyncio
import hashlib
import json
import logging
import os
import time
from pathlib import Path

import config
from database import db

# البوت لا يحذف ما تجاوز 48 ساعة. الهامش يغطي فرق الساعات.
BOT_LIMIT = 47 * 3600
# أقصى عدد إشعارات محفوظة لكل حساب، والأقدم يُنسى أولًا.
LIMIT = 256
SAVE_DELAY = 1
entries: dict[int, dict[str, dict]] = {}
state: dict = {'writer': None, 'dirty': False}


def store_path():
	return Path(config.NOTICES).resolve()


def parse(raw):
	result = {}
	for uid, items in json.loads(raw).items():
		result[int(uid)] = {str(key): dict(id=int(item['id']), at=int(item['at']), mark=str(item['mark'])) for key, item in items.items()}
	return result


def read():
	try:
		return parse(store_path().read_text(encoding='utf-8'))
	except FileNotFoundError:
		return {}
	except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
		# فقد هذه الحالة يبقي إشعارًا قديمًا ظاهرًا فقط، فلا يوقف التشغيل.
		logging.warning('Notice state unavailable: %s', type(exc).__name__)
		return {}


async def load():
	entries.clear()
	entries.update(await asyncio.to_thread(read))


def write(raw):
	path = store_path()
	path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
	temp = path.with_suffix('.tmp')
	temp.write_text(raw, encoding='utf-8')
	os.replace(temp, path)


async def save():
	try:
		# الإلغاء ينتظر اكتمال الكتابة، فلا يبقى خيط يكتب بعد الإغلاق.
		await db.complete(write, json.dumps(entries))
	except OSError as exc:
		logging.warning('Notice state not saved: %s', type(exc).__name__)


async def save_later():
	while state['dirty']:
		await asyncio.sleep(SAVE_DELAY)
		state['dirty'] = False
		await save()
	state['writer'] = None


def changed():
	# الإشعارات المتقاربة كتابة واحدة.
	state['dirty'] = True
	if state['writer'] is None:
		state['writer'] = asyncio.create_task(save_later())


async def close():
	writer, state['writer'] = state['writer'], None
	if writer:
		writer.cancel()
		await asyncio.gather(writer, return_exceptions=True)
		await save()


def mark(text):
	return hashlib.sha256(text.strip().encode()).hexdigest()[:24]


def superseded(items, group, chat_id):
	"""السابق من العملية نفسها. إشعار الإعادة يخص محادثته، فلا يزيله إشعار محادثة أخرى."""
	return [key for key in (group, f'{group}:{chat_id}') if key in items]


async def replace(bot, uid, group, message, text, chat_id=None, keep=False):
	"""يسجّل الإشعار الجديد بعد وصوله ثم يحذف ما حل محله. keep لإشعار فيه زر إعادة لمحادثته."""
	items = entries.setdefault(uid, {})
	old = [items.pop(key) for key in superseded(items, group, chat_id)]
	shown = getattr(message, 'message', None)
	stamp = getattr(getattr(message, 'date', None), 'timestamp', time.time)()
	items[f'{group}:{chat_id}' if keep else group] = dict(id=message.id, at=int(stamp), mark=mark(shown if isinstance(shown, str) else text))
	while len(items) > LIMIT:
		items.pop(next(iter(items)))
	changed()
	for item in old:
		if item['id'] != message.id:
			await remove(bot, uid, item)


def retitle(uid, message_id, text):
	# الإشعار تعدّل في مكانه، فبصمته تتبع نصه الأخير.
	for item in entries.get(uid, {}).values():
		if item['id'] == message_id:
			item['mark'] = mark(text)
			changed()


def forget(uid, message_id):
	items = entries.get(uid, {})
	for key in [key for key, item in items.items() if item['id'] == message_id]:
		del items[key]
		changed()


def drop(uid):
	if entries.pop(uid, None) is not None:
		changed()


async def remove(bot, uid, item):
	try:
		if time.time() - item['at'] < BOT_LIMIT:
			await bot.delete_messages(uid, [item['id']])
		else:
			await remove_by_session(bot, uid, item)
	except Exception as exc:
		logging.warning('Old notice kept: %s', type(exc).__name__)


async def remove_by_session(bot, uid, item):
	# رقم الرسالة يختلف بين البوت والحساب، فالدليل هو الوقت والنص معًا.
	from managers import session_manager
	client = session_manager.clients.get(uid)
	if client is None or not client.is_connected():
		return
	peer = (await bot.get_me()).username
	async for message in client.iter_messages(peer, offset_date=item['at'] + 1, limit=20):
		stamp = int(message.date.timestamp())
		if stamp < item['at']:
			return
		if stamp == item['at'] and not message.out and mark(message.message or '') == item['mark']:
			await client.delete_messages(peer, [message.id])
			return
