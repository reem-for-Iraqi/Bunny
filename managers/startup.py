from utils import localization as i18n
import asyncio
import json
import logging
import os
import sqlite3
import time
from http.client import HTTPSConnection
from pathlib import Path
from cryptography.exceptions import InvalidTag
import config
from database import db

def temporary(exc):
	if isinstance(exc, sqlite3.OperationalError):
		return (getattr(exc, 'sqlite_errorcode', 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or str(exc) in ('database is locked', 'database is busy')
	return isinstance(exc, (TimeoutError, ConnectionError, BlockingIOError, InterruptedError))

def reason(exc):
	if isinstance(exc, (InvalidTag, FileNotFoundError)):
		return 'تعذّر فتح مفتاح الجلسات أو التحقق منه'
	if temporary(exc):
		return 'تعذّرت التهيئة مؤقتًا، ستتم إعادة المحاولة'
	return 'توقّف التشغيل لحماية البيانات. راجع التهيئة وسلامة القاعدة'

def reason_en(exc):
	if isinstance(exc, (InvalidTag, FileNotFoundError)):
		return 'Could not open or verify the session key.'
	if temporary(exc):
		return 'Startup failed temporarily. Retrying.'
	return 'Startup stopped to protect data. Check configuration and database integrity.'

def post(text):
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

async def notify(text):
	try:
		if await asyncio.to_thread(post, text):
			return True
	except Exception:
		pass
	logging.warning('تعذّر إرسال تنبيه التهيئة إلى المالك')
	return False

class Incident:
	def __init__(self):
		self.path = Path(config.LOG_FILE).parent / f'.startup-{config.OWNER_ID}.json'
		self.sent = False
		self.next_try = 0
		try:
			state = json.loads(self.path.read_text())
			self.sent = state['sent'] is True
			self.next_try = float(state['next'])
		except FileNotFoundError:
			pass
		except (OSError, KeyError, TypeError, ValueError):
			logging.warning('تعذّرت قراءة حالة تنبيهات التهيئة')

	def save(self):
		try:
			self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
			temp = self.path.with_suffix('.tmp')
			temp.write_text(json.dumps({'sent': self.sent, 'next': self.next_try}))
			os.replace(temp, self.path)
		except OSError:
			logging.error('تعذّر حفظ حالة تنبيهات التهيئة')

	async def failed(self, exc):
		logging.error('تعذّر بدء التشغيل · %s · %s', reason(exc), type(exc).__name__)
		if self.sent or time.time() < self.next_try:
			return
		self.next_try = time.time() + 300
		self.save()
		self.sent = await notify('Telyx · ' + reason(exc) + '\n' + reason_en(exc))
		self.save()

	async def recovered(self):
		if self.sent:
			await notify(i18n.text(config.OWNER_ID, 'owner.recovered'))
		self.sent = False
		self.next_try = 0
		try:
			self.path.unlink(missing_ok=True)
		except OSError:
			self.save()

async def initialize(setup):
	incident = Incident()
	delay = 5
	while True:
		try:
			setup()
			await db.init_db()
			return incident
		except Exception as exc:
			await incident.failed(exc)
			if not temporary(exc):
				return None
		await asyncio.sleep(delay)
		delay = min(delay * 2, 300)
