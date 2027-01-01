import time
from typing import Any

import config
from utils import localization as i18n
from utils.ui import send_notification

next_alert: dict[Any, Any] = {}
affected_accounts: dict[Any, Any] = {}
messages: dict[Any, Any] = {}


def text_for(owner: int, key: str, count: int) -> str:
	# البند 154: التجميع يبقى 900 ثانية، والعدّاد يظهر في الرسالة نفسها عند تعدد الحسابات.
	base = i18n.text(owner, key)
	return base if count < 2 else base + chr(10) + i18n.text(owner, 'alerts.count', count=count)

async def critical(key: str, affected: int | None) -> None:
	owner = config.OWNER_ID
	if not owner or owner == affected:
		return
	now = time.monotonic()
	accounts = affected_accounts.setdefault(key, set())
	window_open = next_alert.get(key, 0) > now
	if not window_open:
		# R15: نافذة جديدة (900 ثانية) تبدأ بعدّاد ومرجع جديدين، ولا ترث عدّ الحسابات السابقة.
		accounts.clear()
		messages.pop(key, None)
	accounts.add(affected)
	count = len(accounts)
	if window_open:
		message = messages.get(key)
		if count > 1 and message is not None and hasattr(message, 'edit'):
			try:
				await message.edit(text_for(owner, key, count), parse_mode=None)
			except Exception:
				pass
		return
	next_alert[key] = now + 900
	sent = await send_notification(owner, text_for(owner, key, count), urgent=True)
	if not sent:
		next_alert[key] = now + 30
		return
	messages[key] = sent
