import asyncio
import logging
from typing import Any

from utils import localization as i18n
from utils.ui import send_notification

pending: set[Any] = set()

async def deliver(name: str, recipients: list[int] | tuple[int, ...]) -> None:
	for user_id in recipients:
		try:
			await send_notification(user_id, i18n.text(user_id, 'lists.removed', name=name), group='list')
		except Exception as exc:
			logging.warning('List notification failed: %s', type(exc).__name__)

def start(name: Any, recipients: Any) -> None:
	if recipients:
		task = asyncio.create_task(deliver(name, recipients))
		pending.add(task)
		task.add_done_callback(pending.discard)

async def close() -> None:
	if pending:
		await asyncio.gather(*list(pending), return_exceptions=True)
