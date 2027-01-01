"""البند 198: إشعار واحد ظاهر لكل عملية. الجديد يحذف السابق، والجلسة تحذف ما تجاوز حد البوت."""
import asyncio
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import config
from database import db
from utils.kinds import Client

# البوت لا يحذف ما تجاوز 48 ساعة. الهامش يغطي فرق الساعات.
BOT_LIMIT = 47 * 3600
# أقصى عدد إشعارات محفوظة لكل حساب، والأقدم يُنسى أولًا.
LIMIT = 256
SAVE_DELAY = 1
entries: dict[int, dict[str, dict]] = {}
state: dict = {'writer': None, 'dirty': False}


def store_path() -> Path:
	return Path(config.NOTICES).resolve()


def parse(raw: str) -> dict[int, dict[str, dict[str, Any]]]:
	result = {}
	for uid, items in json.loads(raw).items():
		result[int(uid)] = {str(key): dict(id=int(item['id']), at=int(item['at']), mark=str(item['mark'])) for key, item in items.items()}
	return result


def read() -> dict[int, dict[str, dict[str, Any]]]:
	try:
		return parse(store_path().read_text(encoding='utf-8'))
	except FileNotFoundError:
		return {}
	except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
		# فقد هذه الحالة يبقي إشعارًا قديمًا ظاهرًا فقط، فلا يوقف التشغيل.
		logging.warning('Notice state unavailable: %s', type(exc).__name__)
		return {}


async def load() -> None:
	entries.clear()
	entries.update(await asyncio.to_thread(read))


def write(raw: str) -> None:
	path = store_path()
	path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
	temp = path.with_suffix('.tmp')
	temp.write_text(raw, encoding='utf-8')
	os.replace(temp, path)


async def save() -> None:
	try:
		# الإلغاء ينتظر اكتمال الكتابة، فلا يبقى خيط يكتب بعد الإغلاق.
		await db.complete(write, json.dumps(entries))
	except OSError as exc:
		logging.warning('Notice state not saved: %s', type(exc).__name__)


async def save_later() -> None:
	while state['dirty']:
		await asyncio.sleep(SAVE_DELAY)
		state['dirty'] = False
		await save()
	state['writer'] = None


def changed() -> None:
	# الإشعارات المتقاربة كتابة واحدة.
	state['dirty'] = True
	if state['writer'] is None:
		state['writer'] = asyncio.create_task(save_later())


async def close() -> None:
	writer, state['writer'] = state['writer'], None
	if writer:
		writer.cancel()
		await asyncio.gather(writer, return_exceptions=True)
		await save()


def mark(text: str) -> str:
	return hashlib.sha256(text.strip().encode()).hexdigest()[:24]


def superseded(items: dict[str, dict[str, Any]], group: str, chat_id: int | None) -> list[str]:
	"""السابق من العملية نفسها. إشعار الإعادة يخص محادثته، فلا يزيله إشعار محادثة أخرى."""
	return [key for key in (group, f'{group}:{chat_id}') if key in items]


async def replace(bot: Client, uid: int, group: str, message: Any, text: str, chat_id: int | None = None, keep: bool = False) -> None:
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


def retitle(uid: int, message_id: int, text: str) -> None:
	# الإشعار تعدّل في مكانه، فبصمته تتبع نصه الأخير.
	for item in entries.get(uid, {}).values():
		if item['id'] == message_id:
			item['mark'] = mark(text)
			changed()


def forget(uid: int, message_id: int | None) -> None:
	items = entries.get(uid, {})
	for key in [key for key, item in items.items() if item['id'] == message_id]:
		del items[key]
		changed()


def drop(uid: int) -> None:
	if entries.pop(uid, None) is not None:
		changed()


async def remove(bot: Client, uid: int, item: dict[str, Any]) -> None:
	try:
		if time.time() - item['at'] < BOT_LIMIT:
			await bot.delete_messages(uid, [item['id']])
		else:
			await remove_by_session(bot, uid, item)
	except Exception as exc:
		logging.warning('Old notice kept: %s', type(exc).__name__)


async def remove_by_session(bot: Client, uid: int, item: dict[str, Any]) -> None:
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
