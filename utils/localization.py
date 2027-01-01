import json
from pathlib import Path
from typing import Any

from utils import links

english_users: set[Any] = set()

def load_messages() -> dict[str, dict[str, dict[str, Any]]]:
	root = Path(__file__).resolve().parents[1]
	return {
		'ar': json.loads((root / 'messages.json').read_text(encoding='utf-8')),
		'en': json.loads((root / 'messages.en.json').read_text(encoding='utf-8'))
	}

messages = load_messages()

async def load_preferences() -> None:
	from database import db
	rows = await db.fetchall("SELECT user_id FROM settings WHERE language = 'en'")
	english_users.clear()
	english_users.update(row[0] for row in rows)

def language(user_id: int | None) -> str:
	return 'en' if user_id in english_users else 'ar'

def remember(user_id: int, value: str) -> None:
	if value == 'en':
		english_users.add(user_id)
	else:
		english_users.discard(user_id)

def text(user_id: int | None, key: str, **values: Any) -> str:
	group, name = key.split('.')
	template = messages[language(user_id)][group][name]
	if any(isinstance(value, links.Text) for value in values.values()):
		return links.fill(template, values)
	return template.format(**values) if values else template
