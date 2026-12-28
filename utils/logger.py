import logging
import queue
import time
import re
from collections import OrderedDict
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from pathlib import Path
import config

listener = None

class Filter(logging.Filter):
	def __init__(self):
		super().__init__()
		self.times = OrderedDict()

	def filter(self, record):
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
	def enqueue(self, record):
		try:
			self.queue.put_nowait(record)
		except queue.Full:
			pass

def close():
	global listener
	if listener:
		logging.getLogger().removeHandler(listener.input)
		listener.input.close()
		listener.stop()
		for handler in listener.handlers:
			handler.close()
		listener = None

class Sink(QueueListener):
	def enqueue_sentinel(self):
		self.queue.put(self._sentinel)

def setup_logging():
	global listener
	close()
	Path(config.LOG_FILE).parent.mkdir(parents=True,exist_ok=True)
	file = RotatingFileHandler(config.LOG_FILE, maxBytes=4194304, backupCount=7, encoding='utf-8')
	stream = logging.StreamHandler()
	for handler in (file, stream):
		handler.setFormatter(logging.Formatter('%(asctime)s | %(levelname)s | %(module)s:%(lineno)d | %(message)s'))
	buffer = queue.Queue(2048)
	listener = Sink(buffer, file, stream)
	listener.input = Background(buffer)
	listener.input.addFilter(Filter())
	logging.basicConfig(level=logging.INFO,handlers=[listener.input],force=True)
	logging.getLogger('telethon').setLevel(logging.WARNING)
	listener.start()
