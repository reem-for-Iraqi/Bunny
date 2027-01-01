"""مهمة حفظ النسخة الاحتياطية في الخلفية وعرض نتيجتها."""
import asyncio
import logging
from typing import Any

import config
from handlers.owner import advanced_view
from managers import backups
from utils import ui
from utils.kinds import Client

jobs: set[Any] = set()


async def backup_status(bot: Client, text: str, finished: bool = False) -> bool:
	uid = config.OWNER_ID
	async with bot.gate(uid):
		if ui.get_state(uid) != 'backup_progress':
			return False
		if finished:
			ui.set_state(uid, None)
		message_id = ui.last_messages.get(uid)
		if message_id:
			await bot.edit_message(uid, message_id, text, buttons=[advanced_view.button('back', 'data')])
			return True
		return False


async def background(bot: Client) -> None:
	async def verifying() -> None:
		try:
			async with asyncio.timeout(3):
				await backup_status(bot, advanced_view.label('verifying'))
		except Exception as exc:
			logging.warning('Backup progress: %s', type(exc).__name__)

	try:
		partial = await backups.save(bot, verifying=verifying)
	except backups.RetentionFailed as exc:
		failed = True
		logging.warning('Backup retention: %s', type(exc.__cause__).__name__)
		text = advanced_view.label('saved_partial' if exc.partial else 'saved') + '\n' + advanced_view.label('retention_warning')
	except Exception as exc:
		failed = True
		logging.error('Backup job failed: %s', type(exc).__name__)
		text = advanced_view.label('failure')
	else:
		failed = False
		text = advanced_view.label('saved_partial' if partial else 'saved')
	try:
		shown = await backup_status(bot, text, finished=True)
	except Exception as exc:
		logging.warning('Backup status: %s', type(exc).__name__)
		shown = False
	if not shown and failed:
		await ui.send_notification(config.OWNER_ID, text, urgent=True)


def launch(bot: Client) -> bool:
	if getattr(bot, "closing", False) is True:
		return False
	task = asyncio.create_task(background(bot))
	jobs.add(task)
	task.add_done_callback(jobs.discard)
	return True
