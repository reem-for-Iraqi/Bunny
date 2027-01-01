"""البند 197: تعارض قديم في الكلمات المحفوظة يصل المالك وحده، بعد الإقلاع وبعد الاستعادة."""
import config
from database import models
from managers.keywords import conflicts
from utils import localization as i18n
from utils.ui import send_notification


async def report() -> None:
	words = sorted(conflicts(await models.get_commands() or {}))
	if not config.OWNER_ID or not words:
		return
	names = '، '.join(f'«{word or "-"}»' for word in words)
	await send_notification(config.OWNER_ID, i18n.text(config.OWNER_ID, 'owner.command_conflict', commands=names), urgent=True, group='commands')
