import json
from pathlib import Path

english_users = set()

def load_messages():
	root = Path(__file__).resolve().parents[1]
	return {
		'ar': json.loads((root / 'messages.json').read_text(encoding='utf-8')),
		'en': json.loads((root / 'messages.en.json').read_text(encoding='utf-8'))
	}

messages = load_messages()

async def load_preferences():
	from database import db
	rows = await db.fetchall("SELECT user_id FROM settings WHERE language = 'en'")
	english_users.clear()
	english_users.update(row[0] for row in rows)

def language(user_id):
	return 'en' if user_id in english_users else 'ar'

def remember(user_id, value):
	if value == 'en':
		english_users.add(user_id)
	else:
		english_users.discard(user_id)

def text(user_id, key, **values):
	group, name = key.split('.')
	template = messages[language(user_id)][group][name]
	return template.format(**values) if values else template
