"""القائمة النشطة كما تحتاجها أوامر الإرسال واللوحات."""
from typing import Any

from database import models
from handlers.user.list_items import stored_items
from managers import permissions
from utils.kinds import Row, Settings


async def chosen(uid: int, settings: Settings) -> Row:
	if not settings or not settings['active_list_id']:
		return None
	return await models.get_list(settings['active_list_id'], uid)


async def sendable(uid: int, settings: Settings) -> Any:
	"""صف القائمة وعناصرها، أو None إذا غابت أو مُنعت أو فرغت."""
	if not settings['active_list_id']:
		return None
	row = await chosen(uid, settings)
	if not await permissions.list_allowed(uid, row):
		return None
	items = stored_items(row['content'])
	return (row, items) if items else None
