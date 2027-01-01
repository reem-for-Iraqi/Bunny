from utils import localization as i18n
import asyncio
import logging
from utils.ui import send_notification

pending = set()

async def deliver(name, recipients):
	for user_id in recipients:
		try:
			await send_notification(user_id, i18n.text(user_id, 'lists.removed', name=name), group='list')
		except Exception as exc:
			logging.warning('List notification failed: %s', type(exc).__name__)

def start(name, recipients):
	if recipients:
		task = asyncio.create_task(deliver(name, recipients))
		pending.add(task)
		task.add_done_callback(pending.discard)

async def close():
	if pending:
		await asyncio.gather(*list(pending), return_exceptions=True)
