import asyncio
import logging
from utils.ui import send_notification

pending = set()

async def deliver(name, recipients):
	for user_id in recipients:
		try:
			await send_notification(user_id, f'تم حذف القائمة «{name}» من قبل المالك')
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
