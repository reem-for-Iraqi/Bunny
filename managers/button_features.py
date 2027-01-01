"""الميزة التي يخصها كل زر أو خطوة مفتوحة في البوت."""
import re

from utils import ui
from utils.kinds import Event

# خطوات البلاغ. ميزة البلاغ تستخدم الأسماء نفسها.
REPORT_LINKS = 'report_links'
REPORT_REASON = 'report_reason'
REPORT_COMMENT = 'report_comment'
REPORT_STATES = (REPORT_LINKS, REPORT_REASON, REPORT_COMMENT)


def state_feature(uid: int, state: str | None) -> str | None:
	if state in REPORT_STATES:
		return 'report'
	if state == 'monitor_add':
		return 'monitor'
	if state in ('list_ask_name', 'list_ask_content') and not ui.get_data(uid).get('is_append'):
		return 'create_list'
	return None


def bot_feature(event: Event) -> str | None:
	"""Cover old keyboards and messages in multi-step forms as well as new buttons."""
	data = getattr(event, 'data', None)
	uid = event.sender_id
	if data is None:
		if re.match(r'/start(?:\s|$)', getattr(event, 'raw_text', '') or ''):
			return None
		return state_feature(uid, ui.get_state(uid))
	if data.startswith(b'report_'):
		return 'report'
	if data.startswith((b'monitor_', b'page_monitor_')):
		return 'monitor'
	if data.startswith(b'page_ready_'):
		return 'ready'
	if data.startswith((b'mute_remove_', b'page_muted_')) or data in (b'mute_clear_all', b'mute_dashboard'):
		return 'unmute'
	if data == b'list_save' or data.startswith(b'list_save_'):
		return state_feature(uid, ui.get_state(uid))
	return {
		b'lists_ready': 'ready', b'lists_custom_create': 'create_list',
		b'settings_keep_online': 'online', b'settings_block_transfer': 'transfer',
		b'settings_mute_reply': 'mute_reply', b'settings_repeat_list': 'repeat_list',
	}.get(data)
