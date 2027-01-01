import asyncio
import json
import logging
import os
import sqlite3
import time
from http.client import HTTPSConnection
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag

import config
from database import db
from utils import localization as i18n


def temporary(exc: BaseException) -> bool:
	if isinstance(exc, sqlite3.OperationalError):
		return (getattr(exc, 'sqlite_errorcode', 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or str(exc) in ('database is locked', 'database is busy')
	return isinstance(exc, (TimeoutError, ConnectionError, BlockingIOError, InterruptedError))

def reason(exc: BaseException) -> str:
	if isinstance(exc, (InvalidTag, FileNotFoundError)):
		return 'تعذّر فتح مفتاح الجلسات أو التحقق منه'
	if temporary(exc):
		return 'تعذّرت التهيئة مؤقتًا، ستتم إعادة المحاولة'
	return 'توقّف التشغيل لحماية البيانات. راجع التهيئة وسلامة القاعدة'

def reason_en(exc: BaseException) -> str:
	if isinstance(exc, (InvalidTag, FileNotFoundError)):
		return 'Could not open or verify the session key.'
	if temporary(exc):
		return 'Startup failed temporarily. Retrying.'
	return 'Startup stopped to protect data. Check configuration and database integrity.'

def post(text: str) -> bool:
	if not config.OWNER_ID or not config.BOT_TOKEN:
		return False
	conn = HTTPSConnection('api.telegram.org', timeout=5)
	try:
		body = json.dumps({'chat_id': config.OWNER_ID, 'text': text}).encode()
		conn.request('POST', f'/bot{config.BOT_TOKEN}/sendMessage', body, {'Content-Type': 'application/json'})
		response = conn.getresponse()
		return response.status == 200 and json.loads(response.read()).get('ok') is True
	finally:
		conn.close()

async def notify(text: str) -> bool:
	try:
		if await asyncio.to_thread(post, text):
			return True
	except Exception:
		pass
	logging.warning('تعذّر إرسال تنبيه التهيئة إلى المالك')
	return False

class Incident:
	def __init__(self) -> None:
		self.path = Path(config.LOG_FILE).parent / f'.startup-{config.OWNER_ID}.json'
		self.sent = False
		self.next_try: float = 0
		try:
			state = json.loads(self.path.read_text())
			self.sent = state['sent'] is True
			self.next_try = float(state['next'])
		except FileNotFoundError:
			pass
		except (OSError, KeyError, TypeError, ValueError):
			logging.warning('تعذّرت قراءة حالة تنبيهات التهيئة')

	def save(self) -> None:
		try:
			self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
			temp = self.path.with_suffix('.tmp')
			temp.write_text(json.dumps({'sent': self.sent, 'next': self.next_try}))
			os.replace(temp, self.path)
		except OSError:
			logging.error('تعذّر حفظ حالة تنبيهات التهيئة')

	async def failed(self, exc: BaseException) -> None:
		logging.error('تعذّر بدء التشغيل · %s · %s', reason(exc), type(exc).__name__)
		if self.sent or time.time() < self.next_try:
			return
		self.next_try = time.time() + 300
		self.save()
		self.sent = await notify('Bunny · ' + reason(exc) + '\n' + reason_en(exc))
		self.save()

	async def recovered(self) -> None:
		if self.sent:
			await notify(i18n.text(config.OWNER_ID, 'owner.recovered'))
		self.sent = False
		self.next_try = 0.0
		try:
			self.path.unlink(missing_ok=True)
		except OSError:
			self.save()

def upgrade_report_text(value: dict[str, Any]) -> str:
	def side(name: str, key: str) -> Any:
		return value.get(name, {}).get(key) if isinstance(value.get(name), dict) else None
	lines = [i18n.text(config.OWNER_ID, 'owner.upgrade_report')]
	for key, label in (('sessions', 'owner.upgrade_sessions'), ('lists', 'owner.upgrade_lists'),
		('items', 'owner.upgrade_items'), ('media', 'owner.upgrade_media')):
		lines.append(f'{i18n.text(config.OWNER_ID, label)}: {side("before", key)} → {side("after", key)}')
	failed = side('after', 'failed')
	decrypted = side('after', 'decrypted')
	lines.append(f'{i18n.text(config.OWNER_ID, "owner.upgrade_decrypt")}: {decrypted} · {failed}')
	keys = ('sessions', 'lists', 'items', 'media', 'decrypted')
	incomplete = any(side('before', k) is None or side('after', k) is None
		or side('after', k) < side('before', k) for k in keys)
	if incomplete or failed != 0 or side('after', 'missing'):
		lines.append(i18n.text(config.OWNER_ID, 'owner.upgrade_partial'))
	return '\n'.join(lines)

async def upgrade_report() -> None:
	# البند 11: ملخص واحد فقط بعد أول ترقية، ثم يُحذف فلا يتكرر عند الإقلاع التالي.
	path = Path(config.DB_PATH).resolve().parent / '.upgrade-report.json'
	if not path.is_file():
		return
	try:
		value = json.loads(path.read_text(encoding='utf-8'))
	except (OSError, ValueError):
		path.unlink(missing_ok=True)
		return
	if await notify('Bunny · ' + upgrade_report_text(value)):
		path.unlink(missing_ok=True)

async def restore_report() -> None:
	from database import restore
	result = restore.reconcile()
	if result == 'none':
		return
	key = {'finished': 'owner.restore_verified', 'rolled_back': 'owner.restore_rolled_back',
		'blocked': 'owner.restore_interrupted'}[result]
	await notify('Bunny · ' + i18n.text(config.OWNER_ID, key))
	if result == 'blocked':
		raise ValueError('Restore reconciliation blocked')


async def sweep_media() -> None:
	"""البند 178: تنظيف صامت قبل بدء البوت. فشله لا يمنع التشغيل."""
	from database import media, restore
	try:
		removed = await db.complete(lambda: media.sweep(db.get_connection, lambda: restore.read_marker() is not None))
		if removed:
			logging.info('Unused draft files removed: %s', removed)
	except Exception as exc:
		logging.warning('Draft cleanup skipped: %s', type(exc).__name__)


async def initialize(setup: Any) -> Incident | None:
	incident = Incident()
	delay = 5
	while True:
		try:
			setup()
			# R09/4: فحص الاستعادة المعلّقة قبل أي إنشاء أو ترقية للقاعدة أو بدء جلسات.
			await restore_report()
			await db.init_db()
			await upgrade_report()
			return incident
		except Exception as exc:
			await incident.failed(exc)
			if not temporary(exc):
				return None
		await asyncio.sleep(delay)
		delay = min(delay * 2, 300)
