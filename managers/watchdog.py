"""البند 191: خيط مستقل يكتشف توقف حلقة العمل ويقفل العملية، فتعيد سياسة التشغيل إقلاعها."""
import asyncio
import logging
import os
import sys
import threading
import traceback
from pathlib import Path

import config

TICK = 5
LIMIT = 180
EXIT_CODE = 70


def marker():
	return Path(config.LOG_FILE).parent / '.unresponsive'


class Watchdog:
	def __init__(self, *, tick=TICK, limit=LIMIT, leave=os._exit):
		self.tick = tick
		self.strikes = -(-limit // tick)
		self.leave = leave
		self.beats = 0
		self.done = threading.Event()
		self.main = threading.get_ident()
		self.thread = threading.Thread(target=self.watch, name='watchdog', daemon=True)
		self.task = None

	def start(self):
		self.task = asyncio.create_task(self.beat())
		self.thread.start()

	async def beat(self):
		while True:
			self.beats += 1
			await asyncio.sleep(self.tick / 2)

	def stop(self):
		self.done.set()
		if self.task:
			self.task.cancel()

	def watch(self):
		# العدّ بالنبضات لا بالساعة، فتجميد الجهاز أو الحاوية كلها لا يُحسب تعليقًا.
		seen, missed = self.beats, 0
		while not self.done.wait(self.tick):
			current = self.beats
			missed = missed + 1 if current == seen else 0
			seen = current
			if missed >= self.strikes:
				return self.expire()

	def expire(self):
		# لا يُستخدم السجل هنا، فقد يكون قفله محجوزًا في الخيط المتوقف.
		try:
			frame = sys._current_frames().get(self.main)
			place = traceback.extract_stack(frame)[-1] if frame else None
			marker().write_text(f'{Path(place.filename).name}:{place.lineno} {place.name}' if place else 'unknown', encoding='utf-8')
		except Exception:
			pass
		self.leave(EXIT_CODE)


async def report():
	"""إشعار واحد للمالك بعد الرجوع، ثم يُحذف الأثر."""
	from utils import localization as i18n
	from utils.ui import send_notification
	path = marker()
	try:
		place = path.read_text(encoding='utf-8')
		path.unlink()
	except FileNotFoundError:
		return
	except OSError as exc:
		logging.warning('Watchdog state unavailable: %s', type(exc).__name__)
		return
	logging.error('Restarted after an unresponsive loop at %s', place[:200])
	await send_notification(config.OWNER_ID, i18n.text(config.OWNER_ID, 'owner.unresponsive'), urgent=True)
