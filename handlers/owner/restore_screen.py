"""اختيار نسخة احتياطية ومعاينتها واستعادتها."""
import asyncio
import logging
from typing import Any

from telethon import Button

import config
from handlers.owner import advanced_view
from handlers.user import paging
from managers import backups, recovery
from utils import ui
from utils.kinds import Client, Event

closing: set[Any] = set()


async def preview(event: Event, bot: Client, item: dict[str, Any] | None = None, message: Any = None) -> None:
	await advanced_view.show(event, bot, advanced_view.label('checking'), back=None)
	members, files, token = await recovery.preview(bot,item,message)
	if message:
		await ui.discard(message, 'Restore attachment')
	text = advanced_view.label('confirm_restore',members=members,files=files)
	if item:
		text = advanced_view.stamp(item) + '\n' + text
	await advanced_view.show(event,bot,text,
		[advanced_view.button('confirm','apply_'+token, bg_danger=True),advanced_view.button('cancel','cancel_restore_'+token)],None)


async def restore_panel(event: Event, bot: Client, action: str) -> Any:
	uid = config.OWNER_ID
	if action == 'restore':
		try:
			entries = backups.state().get('entries',[])
		except (OSError,ValueError,AttributeError):
			entries = []
		newest = entries[::-1]
		rows = [[Button.inline(advanced_view.stamp(item), f"advanced_pick_{item['id']}".encode())] for item in sorted(newest, key=lambda e: bool(e.get('partial')))]
		text, rows = paging.layout(uid, 'backups', advanced_view.label('choose'), rows, after=[advanced_view.button('upload', bg_primary=True)])
		return await advanced_view.show(event, bot, text, rows, back='menu' if recovery.rescue else 'data')
	if action.startswith('pick_'):
		item = next(x for x in backups.state()['entries'] if str(x['id']) == action[5:])
		return await preview(event,bot,item=item)
	if action == 'upload':
		ui.set_state(uid,'backup_upload')
		return await advanced_view.show(event,bot,advanced_view.label('upload_prompt'), back='restore')
	if action.startswith('apply_'):
		return await apply_restore(event, bot, action[6:])
	return None


async def apply_restore(event: Event, bot: Client, token: str) -> None:
	try:
		await advanced_view.show(event, bot, advanced_view.label('restoring'), back=None)
	except Exception as exc:
		logging.warning('Restore status: %s', type(exc).__name__)
	uid = config.OWNER_ID
	progress = ui.last_messages.get(uid)
	try:
		clean = await recovery.confirm(token)
		restart = recovery.rescue
	except recovery.RestartRequired:
		restart = True
		text = advanced_view.label('restart_warning')
	else:
		text = advanced_view.label('restored')
		if clean is False:
			text += '\n' + advanced_view.label('cleanup_warning')
	finally:
		# Stopping the owner's session clears the dashboard even on failure.
		if progress:
			ui.last_messages.setdefault(uid, progress)
	try:
		await advanced_view.show(event, bot, text, back=None if restart else 'data')
	except Exception as exc:
		logging.warning('Restore result delivery: %s', type(exc).__name__)
		await ui.send_notification(uid, text, urgent=True)
	finally:
		if restart:
			task = asyncio.create_task(disconnect(bot))
			closing.add(task)
			task.add_done_callback(closing.discard)


async def disconnect(bot: Client) -> None:
	await bot.disconnect()
