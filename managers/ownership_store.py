"""سجل تذكيرات الملكية الدائم، مستقل عن القاعدة والنسخ الاحتياطية."""
import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

import config
from database import db, snapshots

FIELDS = {'chat': int, 'hash': int, 'kind': str, 'name': str, 'at': int, 'acted': bool, 'complete': bool, 'hold': bool}
users: dict[Any, Any] = {}
# نتيجة آخر فحص في الذاكرة فقط، حتى لا يُعرض رابط قديم بعد إعادة التشغيل.
views: dict[Any, Any] = {}
gates: WeakValueDictionary[Any, Any] = WeakValueDictionary()
loaded = None
writable = True


def gate(key: int | str) -> asyncio.Lock:
	return gates.setdefault(key, asyncio.Lock())


def store_path() -> Path:
	return Path(config.TRANSFER_REMINDERS).resolve()


def parse(raw: str) -> dict[int, dict[str, Any]]:
	result = {}
	for uid, account in json.loads(raw)['users'].items():
		items = account['items']
		for item in items.values():
			if any(type(item[name]) is not kind for name, kind in FIELDS.items()):
				raise ValueError('Invalid reminder')
		result[int(uid)] = dict(notice=account['notice'], items=items)
	return result


def read(path: Path) -> dict[int, dict[str, Any]]:
	try:
		return parse(path.read_text(encoding='utf-8'))
	except FileNotFoundError:
		return {}
	except (ValueError, KeyError, TypeError, AttributeError):
		# لا يُمسح ملف تالف. يُحفظ جانبًا ويبدأ ملف جديد.
		path.replace(path.with_name(f'{path.name}.damaged-{time.time_ns()}'))
		logging.error('Ownership reminders unreadable, damaged file kept aside')
		return {}


async def ready() -> None:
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


async def save() -> bool:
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
