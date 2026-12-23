from pathlib import Path
import json

MESSAGES = {}

def load_messages():
	global MESSAGES
	try:
		with open(Path(__file__).resolve().parents[1] / "messages.json", "r", encoding="utf-8") as f:
			MESSAGES = json.load(f)
	except FileNotFoundError:
		MESSAGES = {}

def get_msg(key, default="", **kwargs):
	keys = key.split('.')
	d = MESSAGES
	for k in keys:
		if isinstance(d, dict) and k in d:
			d = d[k]
		else:
			return default or "Error: Text not found"
	result = d if isinstance(d, str) else (default or "Error: Text not found")
	if kwargs:
		try:
			result = result.format(**kwargs)
		except (KeyError, IndexError):
			pass
	return result

