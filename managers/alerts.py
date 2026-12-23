import time
import config
from utils import localization as i18n
from utils.ui import send_notification

next_alert = {}

async def critical(key, affected):
	owner = config.OWNER_ID
	if not owner or owner == affected:
		return
	now = time.monotonic()
	if next_alert.get(key, 0) > now:
		return
	next_alert[key] = now + 900
	if not await send_notification(owner, i18n.text(owner, key), urgent=True):
		next_alert[key] = now + 30
