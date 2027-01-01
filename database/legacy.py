"""قوائم الكود القديم تحفظ التنسيق كعلامات داخل النص. يُحوَّل مرة واحدة عند أول ترقية."""
import json
import logging
import sqlite3
from typing import Any

from telethon.extensions import markdown


def entry(entity: Any) -> dict[str, Any]:
	fields = {key: value for key, value in entity.to_dict().items() if key in ('offset', 'length', 'url', 'language')}
	return dict(type=type(entity).__name__.removeprefix('MessageEntity').lower(), **fields)


def convert(item: Any) -> Any:
	"""يعيد العنصر بنصه الظاهر وتنسيقه المحفوظ، أو العنصر نفسه إذا لم يكن فيه تنسيق."""
	plain = isinstance(item, str)
	if not plain and (not isinstance(item, dict) or item.get('type') != 'text' or 'entities' in item):
		return item
	content = item if plain else item.get('content')
	if not isinstance(content, str):
		return item
	text, entities = markdown.parse(content)
	if not text or not entities:
		return item
	return dict({'type': 'text'} if plain else item, content=text, entities=[entry(entity) for entity in entities])


def convert_lists(conn: sqlite3.Connection) -> None:
	for key, content in conn.execute('SELECT list_id, content FROM lists').fetchall():
		try:
			items = json.loads(content)
			after = [convert(item) for item in items]
		except (TypeError, ValueError, AttributeError) as exc:
			# قائمة غير مقروءة تبقى كما هي، ولا توقف الترقية.
			logging.warning('List formatting kept as stored: %s', type(exc).__name__)
			continue
		if after != items:
			conn.execute('UPDATE lists SET content = ? WHERE list_id = ?', (json.dumps(after, ensure_ascii=False), key))
