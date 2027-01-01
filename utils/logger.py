import logging
import queue
import re
import time
from collections import OrderedDict
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from pathlib import Path
from typing import Any

import config

listener: Any = None

class Filter(logging.Filter):
	def __init__(self) -> None:
		super().__init__()
		self.times: OrderedDict[Any, Any] = OrderedDict()

	def filter(self, record: Any) -> bool:
		now = time.monotonic()
		key = record.name, record.pathname, record.lineno, record.levelno, hash(str(record.msg)), record.exc_info and record.exc_info[0]
		if self.times.get(key, 0) > now:
			return False
		self.times[key] = now+30
		self.times.move_to_end(key)
		if len(self.times) > 512:
			self.times.popitem(last=False)
		record.exc_text = None
		if record.exc_info:
			record.msg = record.exc_info[0].__name__
			record.args = ()
			record.exc_info = None
		if record.name.startswith('telethon'):
			record.msg, record.args = 'Telegram transport event', ()
		elif re.search(r'\d{6,}:\S+|[\w-]{64,}|password|api_hash|[+]\d{8,}', record.getMessage(), re.I):
			record.msg, record.args = 'Sensitive details withheld', ()
		return True

class Background(QueueHandler):
	dropped = 0

	def enqueue(self, record: Any) -> None:
		# البند 158: عدّاد واحد للسجلات الساقطة بدل سجل لكل إسقاط.
		if Background.dropped:
			count, Background.dropped = Background.dropped, 0
			summary = logging.LogRecord(record.name, logging.WARNING, record.pathname, record.lineno,
				'Log records dropped: %d', (count,), None)
			try:
				self.queue.put_nowait(summary)
			except queue.Full:
				Background.dropped += count
		try:
			self.queue.put_nowait(record)
		except queue.Full:
			Background.dropped += 1

def close() -> None:
	global listener
	if listener:
		logging.getLogger().removeHandler(listener.input)
		listener.input.close()
		listener.stop()
		for handler in listener.handlers:
			handler.close()
		listener = None

class Sink(QueueListener):
	queue: Any
	_sentinel: Any

	def enqueue_sentinel(self) -> None:
		self.queue.put(self._sentinel)

def setup_logging() -> None:
	global listener
	close()
	Path(config.LOG_FILE).parent.mkdir(parents=True,exist_ok=True)
	file = RotatingFileHandler(config.LOG_FILE, maxBytes=4194304, backupCount=7, encoding='utf-8')
	stream = logging.StreamHandler()
	for handler in (file, stream):
		handler.setFormatter(logging.Formatter('%(asctime)s | %(levelname)s | %(module)s:%(lineno)d | %(message)s'))
	buffer: queue.Queue[Any] = queue.Queue(2048)
	listener = Sink(buffer, file, stream)
	listener.input = Background(buffer)
	listener.input.addFilter(Filter())
	logging.basicConfig(level=logging.INFO,handlers=[listener.input],force=True)
	logging.getLogger('telethon').setLevel(logging.WARNING)
	listener.start()
