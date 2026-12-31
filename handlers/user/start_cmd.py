import json
import re
from database import models
from managers import permissions
from managers import process_manager
from managers import keywords
from handlers.user import reply_target
from handlers.user.sending_task import start_sending_task

async def process_start_command(event, db_user_id, clean_text, text, start_kw, prefix_sym, suffix_sym, settings):
	lower = clean_text.lower()
	# البند 104: مطابقة موحدة لحالة الأحرف في الاكتشاف والاستخراج معاً.
	if lower == start_kw.lower() or lower.startswith(f"{start_kw}{prefix_sym}".lower()) or lower.startswith(f"{start_kw}{suffix_sym}".lower()):
		reply_to = event.message.reply_to_msg_id
		target_user_id = await reply_target.sender(event) if reply_to else None
		if reply_to and not target_user_id:
			return True
		try:
			await event.delete()
		except Exception: pass

		if not settings['active_list_id']: return True
			
		list_data = await models.get_list(settings['active_list_id'], db_user_id)
		if not await permissions.list_allowed(db_user_id, list_data):
			return True
			
		items = json.loads(list_data['content'])
		if not items: return True

		# R13: البحث على النص الأصلي نفسه بمطابقة حالة الأحرف، فلا يُقصّ بمؤشر من نص مُطبَّع مختلف الحجم.
		found = re.search(re.escape(start_kw), text, re.IGNORECASE)
		remainder = text[found.end():] if found else ""
		prefix = ""
		suffix = ""
		
		if prefix_sym and remainder[:len(prefix_sym)].lower() == prefix_sym.lower():
			body = remainder[len(prefix_sym):]
			# البند 148: اللاحقة تُبحث بعد استهلاك البادئة كاملة؛ البند 103: الرابط والهروب لا يُقرآن فاصلين.
			slash_idx = keywords.find_symbol(body, suffix_sym)
			if slash_idx != -1:
				prefix = keywords.unescape(body[:slash_idx])
				suffix = keywords.unescape(body[slash_idx+len(suffix_sym):])
			else:
				prefix = keywords.unescape(body)
		elif suffix_sym and remainder[:len(suffix_sym)].lower() == suffix_sym.lower():
			suffix = keywords.unescape(remainder[len(suffix_sym):])
			
		if prefix.startswith(' '):
			prefix = prefix[1:] + ' '
			
		if suffix.endswith(' '):
			suffix = ' ' + suffix[:-1]
			
		reply_status = settings['reply_status']
		if reply_status == 'continuous':
			await start_sending_task(event, reply_to, db_user_id, settings, items, prefix, suffix, loop_forever=True, fallback_mention_id=target_user_id)
		else:
			from handlers.user.interaction_reply import InteractionState
			if settings['random_send']:
				import random
				random.shuffle(items)
			state = InteractionState(items, prefix, suffix, target_user_id, settings['active_list_id'], db_user_id)
			await process_manager.start(db_user_id, event.chat_id, 'interaction', state)
		return True
	return False
