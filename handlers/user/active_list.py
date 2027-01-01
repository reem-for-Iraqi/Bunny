"""القائمة النشطة كما تحتاجها أوامر الإرسال واللوحات."""
from database import models
from handlers.user.sending_task import stored_items
from managers import permissions


async def chosen(uid, settings):
	if not settings or not settings['active_list_id']:
		return None
	return await models.get_list(settings['active_list_id'], uid)


async def sendable(uid, settings):
	"""صف القائمة وعناصرها، أو None إذا غابت أو مُنعت أو فرغت."""
	if not settings['active_list_id']:
		return None
	row = await chosen(uid, settings)
	if not await permissions.list_allowed(uid, row):
		return None
	items = stored_items(row['content'])
	return (row, items) if items else None
