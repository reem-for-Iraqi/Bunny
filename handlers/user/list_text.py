"""قراءة اسم القائمة وأسطرها مع تنسيقها."""
import unicodedata
from typing import Any

from handlers.user.list_items import ENTITY_TYPES, utf16_len


def list_name(text: str) -> str | None:
	name = text.strip()
	if 1 <= len(name) <= 50 and any(unicodedata.category(c)[0] in 'LNPS' for c in name):
		return name
	return None


def entity_dict(entity: Any, offset: int, length: int) -> dict[str, Any] | None:
	# البند 164: نحفظ نوع الكيان وإزاحته داخل نص العنصر بوحدات UTF-16، كما يفهمها تيليجرام.
	name = type(entity).__name__.removeprefix('MessageEntity').lower()
	if name not in ENTITY_TYPES or offset < 0 or length <= 0:
		return None
	entry = dict(type=name, offset=offset, length=length)
	if name == 'pre':
		entry['language'] = getattr(entity, 'language', '') or ''
	url = getattr(entity, 'url', None)
	if url:
		entry['url'] = url
	return entry


def lines_with_entities(message: Any) -> list[dict[str, Any]] | None:
	text = getattr(message, 'message', None)
	if text is None:
		return None
	entities = list(getattr(message, 'entities', None) or [])
	result, offset = [], 0
	for raw_line in text.split(chr(10)):
		line = raw_line.rstrip(chr(13))
		width = utf16_len(line)
		content = line.strip()
		if content:
			lead = utf16_len(line[:len(line) - len(line.lstrip())])
			kept = []
			for entity in entities:
				if entity.offset < offset or entity.offset + entity.length > offset + width:
					continue
				entry = entity_dict(entity, entity.offset - offset - lead, entity.length)
				if entry:
					kept.append(entry)
			item = dict(type='text', content=content)
			if kept:
				item['entities'] = kept
			result.append(item)
		# البند 169: ما حُذف من نهاية السطر محسوب في مواضع تيليجرام.
		offset += utf16_len(raw_line) + 1
	return result


def lines(text: str) -> list[dict[str, str]]:
	return [{"type": "text", "content": line.strip()} for line in text.splitlines() if line.strip()]
