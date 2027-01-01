"""عناصر القوائم: قراءتها وتنسيقها وصلاحيتها للإرسال."""
import json
import unicodedata
from typing import Any

from telethon import types

from database import media
from managers import media_cache
from utils.kinds import Client

MAX_ITEM_CHARS = 2500
ENTITY_TYPES = {
	'bold': types.MessageEntityBold, 'italic': types.MessageEntityItalic,
	'underline': types.MessageEntityUnderline, 'strike': types.MessageEntityStrike,
	'code': types.MessageEntityCode, 'pre': types.MessageEntityPre,
	'texturl': types.MessageEntityTextUrl,
}


def utf16_len(text: str) -> int:
	return len(str(text).encode('utf-16-le')) // 2


def entity_fields(entry: dict[str, Any] | str | None) -> tuple[Any, dict[str, str]] | None:
	if not isinstance(entry, dict) or not isinstance(entry.get('type'), str):
		return None
	cls = ENTITY_TYPES.get(entry['type'])
	if cls is types.MessageEntityPre:
		language = entry.get('language')
		return cls, dict(language=language if isinstance(language, str) else '')
	if cls is types.MessageEntityTextUrl:
		url = entry.get('url')
		if not isinstance(url, str) or not url.strip():
			return None
		return cls, dict(url=url)
	return (cls, {}) if cls else None


def build_entities(item: dict[str, Any] | str, mention_text: str, prefix: str, content: str, suffix: str, mention_id: int | None = None) -> list[Any] | None:
	stored = item.get('entities') if isinstance(item, dict) else None
	if not isinstance(stored, list) or not stored:
		return None
	head = utf16_len(mention_text) + utf16_len(prefix)
	bounds = {0}
	end = 0
	for char in content:
		end += 2 if ord(char) > 65535 else 1
		bounds.add(end)
	built = []
	for entry in stored:
		fields = entity_fields(entry)
		if not fields:
			return None
		offset, length = entry.get('offset'), entry.get('length')
		if type(offset) is not int or type(length) is not int or length <= 0:
			return None
		if offset not in bounds or offset + length not in bounds:
			return None
		cls, extra = fields
		built.append(cls(offset=head + offset, length=length, **extra))
	if mention_id:
		built.insert(0, types.MessageEntityMentionName(0, utf16_len(mention_text) - 1, mention_id))
	return built or None


def count_chars(text: str) -> int:
	# البند 105: العدّ لا يشمل علامات الترقيم ولا التشكيل ولا المسافات.
	return sum(1 for char in str(text) if unicodedata.category(char)[0] not in 'PZ' and unicodedata.category(char) != 'Mn')


def parse_item(item: dict[str, Any] | int | str) -> dict:
	if isinstance(item, dict):
		return item
	return {"type": "text", "content": str(item)}


def too_long(item: dict[str, str] | str) -> bool:
	# البند 105 مع R12: الحد 2500 حرفاً يُطبَّق قبل نداء تيليجرام في كل الأوضاع.
	parsed = parse_item(item)
	return parsed['type'] == 'text' and count_chars(parsed.get('content', '')) > MAX_ITEM_CHARS


def drop_unavailable(items: Any, client: Client | None = None) -> None:
	# البند 126: تخطّي العناصر غير المتاحة من مقدمة الطابور منطق واحد يشاركه الإرسال والتفاعل ورد الكتم.
	while items and not available(items[0], client):
		items.popleft()


def regroup(parts: list[Any]) -> list[dict[str, Any]]:
	# البند 168: النص يُرسل وحده، والألبوم يجمع الوسائط فقط في موضع أول وسيط.
	files = [part for part in parts if part.get('type') != 'text']
	if len(files) < 2:
		return parts
	album = {'type': 'album', 'parts': files}
	return [album if part is files[0] else part for part in parts if part is files[0] or part.get('type') == 'text']


def stored_items(content: str) -> list[Any]:
	# البند 168: القوائم المحفوظة قبل الإصلاح تُقرأ مفصولة دون تعديل القاعدة.
	result = []
	for item in json.loads(content):
		parts = album_parts(item) if isinstance(item, dict) and item.get('type') == 'album' else []
		if any(part.get('type') == 'text' for part in parts):
			result.extend(regroup(parts))
		else:
			result.append(item)
	return result


def album_parts(item: dict[str, Any]) -> list[Any]:
	# البند 89: الألبوم عنصر واحد يحمل أجزاءه بترتيبها، وكل جزء ملف مستقل.
	return [part for part in item.get('parts') or [] if isinstance(part, dict)]


def available(item: dict[str, Any] | str, client: Client | None = None) -> bool:
	if isinstance(item, dict) and item.get('type') == 'album':
		parts = album_parts(item)
		return bool(parts) and all(available(part, client) for part in parts)
	if not isinstance(item, dict) or item.get('type') not in ('voice', 'media', 'sticker'):
		return True
	try:
		path = media.resolve(item.get('file_path', ''))
		if client is not None and media_cache.lookup(client, path)[1]:
			return True
		return path.is_file() and path.stat().st_size > 0
	except (OSError, ValueError, TypeError):
		return False
