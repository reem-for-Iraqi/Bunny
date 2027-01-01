import asyncio
import logging
import re
import unicodedata
from typing import Any

from telethon import types

import config
from utils import localization as i18n
from utils.ui import send_notification

SERVICE = 777000
unclassified = 0
templates = {
	'تم نقل قناة': ('channel', 'رفض نقل القناة'),
	'تم نقل مجموعة': ('group', 'رفض نقل المجموعة'),
	'channel transferred to you': ('channel', 'reject channel transfer'),
	'group transferred to you': ('group', 'reject group transfer')
}

def warn(msg: Any) -> None:
	"""تنبيه المالك عند تعذّر تصنيف إشعار رسمي. الرقم والعدد للمبرمج في السجل وحده."""
	global unclassified
	unclassified += 1
	logging.warning('Unclassified transfer notice %s, count since start %s', msg.id, unclassified)
	owner = config.OWNER_ID
	if not owner:
		return None
	try:
		asyncio.get_running_loop().create_task(
			send_notification(owner, i18n.text(owner, 'block_transfer.unclassified'), urgent=True)
		)
	except (RuntimeError, KeyError):
		pass
	return None

def normalize(text: str) -> str:
	value = unicodedata.normalize('NFKC', text)
	return ''.join(c for c in value if unicodedata.category(c) not in ('Cf', 'Mn') and c != 'ـ').strip().casefold()

def tips(msg: Any) -> bool:
	for entity, shown in msg.get_entities_text():
		if not isinstance(entity, (types.MessageEntityUrl, types.MessageEntityTextUrl)):
			continue
		target = getattr(entity, 'url', None) or shown
		if re.fullmatch(r'(?:https://)?t\.me/telegramtips(?:ar)?(?:/[0-9]+)?/?(?:[?#]\S*)?', target, re.I | re.ASCII):
			return True
	return False

def callback(msg: Any) -> tuple[str, bytes] | None:
	markup = msg.reply_markup
	if not isinstance(markup, types.ReplyInlineMarkup) or len(markup.rows) != 1:
		return None
	buttons = markup.rows[0].buttons
	if len(buttons) != 1:
		return None
	button = buttons[0]
	action = getattr(button, 'type', None) or button
	if type(action).__name__ not in ('InlineButtonTypeCallback', 'KeyboardButtonCallback'):
		return None
	if any(getattr(x, 'url', None) or getattr(x, 'requires_password', False) for x in (button, action)):
		return None
	data = getattr(action, 'data', None)
	if isinstance(data, bytes) and len(data) == 46:
		return normalize(button.text), data
	return None

class Foreign(tuple):
	"""البند 186: إشعار بالشكل الرسمي وبلغة غير محفوظة، ثبت نقله من سجل المشرفين."""


def heading(msg: Any) -> str:
	return normalize((msg.message or '').strip().partition('\n')[0])


def foreign_button(msg: Any) -> bytes | None:
	"""بيانات الزر إذا طابق الشكل وحده: العلامة والرابط وزر واحد. النقل نفسه يُثبت لاحقًا."""
	title = heading(msg)
	if not title.startswith('\u26a0') or title[1:].partition(':')[0].strip() in templates or not tips(msg):
		return None
	button = callback(msg)
	return button[1] if button else None


def reading(msg: Any, match: Foreign | tuple[str, str, bytes]) -> Any:
	"""حالة الإشعار بعد إعادة قراءته، بنفس صيغة المطابقة الأولى."""
	if not isinstance(match, Foreign):
		return classify(msg)
	if not getattr(msg.reply_markup, 'rows', None):
		return match[0], match[1], None
	return match if foreign_button(msg) == match[2] else None


def classify(msg: Any, quiet: bool = False) -> str | tuple[str, str, bytes | None] | None:
	report = (lambda _: None) if quiet else warn
	raw = (msg.message or '').strip()
	title, _, body = raw.partition('\n')
	prefix, _, name = title.replace('：', ':').partition(':')
	prefix = normalize(prefix)
	if not prefix.startswith('\u26a0'):
		return None
	prefix = prefix[1:].strip()
	if prefix not in templates:
		return None
	kind, label = templates[prefix]
	name = name.strip()
	if prefix.startswith('تم'):
		match = re.fullmatch(r'(.+?)\s+إليك[.۔]?', name)
		if not match:
			return report(msg)
		name = match[1]
	if not name or not body or not tips(msg):
		return report(msg)
	tail = normalize(body.splitlines()[-1])
	if re.fullmatch(r'\u274c\s*(?:تم رفض النقل|(?:the )?transfer (?:was )?rejected)[.!]?', tail):
		if not getattr(msg.reply_markup, 'rows', None):
			return kind, name, None
		return report(msg)
	button = callback(msg)
	if not button or button[0] != label:
		return report(msg)
	return kind, name, button[1]
