import logging
import os
from logging.handlers import TimedRotatingFileHandler
import config

def setup_logging():
	log_dir = os.path.dirname(config.LOG_FILE)
	if log_dir:
		os.makedirs(log_dir, exist_ok=True)

	formatter = logging.Formatter(
		"%(asctime)s | %(levelname)s | %(module)s | %(message)s",
		datefmt="%Y-%m-%d %H:%M:%S",
	)

	file_handler = TimedRotatingFileHandler(
		config.LOG_FILE,
		when="midnight",
		interval=1,
		backupCount=config.LOG_RETENTION_DAYS,
		encoding="utf-8",
	)
	file_handler.setFormatter(formatter)

	stream_handler = logging.StreamHandler()
	stream_handler.setFormatter(formatter)

	root_logger = logging.getLogger()
	root_logger.setLevel(logging.INFO)
	for h in list(root_logger.handlers):
		root_logger.removeHandler(h)
		h.close()
	root_logger.addHandler(file_handler)
	root_logger.addHandler(stream_handler)

	logging.getLogger("telethon").setLevel(logging.WARNING)
