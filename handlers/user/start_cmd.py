import re

from handlers.user import active_list, reply_target
from handlers.user.sending_task import start_sending_task
from managers import keywords, process_manager
from utils.kinds import Event, Settings
from utils.ui import discard


def matches(lower: str, start_kw: str, prefix_sym: str, suffix_sym: str) -> bool:
	# البند 104: مطابقة موحدة لحالة الأحرف في الاكتشاف والاستخراج معاً.
	return lower == start_kw.lower() or lower.startswith((f"{start_kw}{prefix_sym}".lower(), f"{start_kw}{suffix_sym}".lower()))


def split_affixes(remainder: str, prefix_sym: str, suffix_sym: str) -> tuple[str, str]:
	if prefix_sym and remainder[:len(prefix_sym)].lower() == prefix_sym.lower():
		body = remainder[len(prefix_sym):]
		# البند 148: اللاحقة تُبحث بعد استهلاك البادئة كاملة؛ البند 103: الرابط والهروب لا يُقرآن فاصلين.
		index = keywords.find_symbol(body, suffix_sym)
		if index == -1:
			return keywords.unescape(body), ""
		return keywords.unescape(body[:index]), keywords.unescape(body[index + len(suffix_sym):])
	if suffix_sym and remainder[:len(suffix_sym)].lower() == suffix_sym.lower():
		return "", keywords.unescape(remainder[len(suffix_sym):])
	return "", ""


def affixes(text: str, start_kw: str, prefix_sym: str, suffix_sym: str) -> tuple[str, str]:
	# R13: البحث على النص الأصلي نفسه بمطابقة حالة الأحرف، فلا يُقصّ بمؤشر من نص مُطبَّع مختلف الحجم.
	found = re.search(re.escape(start_kw), text, re.IGNORECASE)
	prefix, suffix = split_affixes(text[found.end():] if found else "", prefix_sym, suffix_sym)
	if prefix.startswith(' '):
		prefix = prefix[1:] + ' '
	if suffix.endswith(' '):
		suffix = ' ' + suffix[:-1]
	return prefix, suffix


async def process_start_command(event: Event, db_user_id: int, clean_text: str, text: str, start_kw: str, prefix_sym: str, suffix_sym: str, settings: Settings) -> bool:
	if not matches(clean_text.lower(), start_kw, prefix_sym, suffix_sym):
		return False
	reply_to, target_user_id, known = await reply_target.command_target(event)
	if not known:
		return True
	await discard(event, 'Start command')
	active = await active_list.sendable(db_user_id, settings)
	if not active:
		return True
	row, items = active
	prefix, suffix = affixes(text, start_kw, prefix_sym, suffix_sym)
	if settings['reply_status'] == 'continuous':
		await start_sending_task(event, reply_to, db_user_id, settings, items, prefix, suffix, fallback_mention_id=target_user_id)
		return True
	from handlers.user.interaction_reply import InteractionState
	state = InteractionState(items, prefix, suffix, target_user_id, settings['active_list_id'], db_user_id, settings['random_send'], row['is_ready'])
	await process_manager.start(db_user_id, event.chat_id, 'interaction', state)
	return True
