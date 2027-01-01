import logging
import secrets
import time
from typing import Any

from telethon import Button, events

import config
from database import archive
from handlers.owner import advanced_view, backup_job, restore_screen
from handlers.user import paging
from managers import backups, health, permissions, process_manager, recovery
from utils import localization as i18n
from utils import ui
from utils.kinds import Client, Event

confirmation: dict[Any, Any] = {}

class BackupSetupRequired(ValueError):
	pass


async def panel(event: Event, bot: Client) -> None:
	ui.set_state(config.OWNER_ID,None)
	paging.reset(config.OWNER_ID)
	if recovery.rescue:
		return await advanced_view.show(event,bot,advanced_view.label('rescue'),[advanced_view.button('restore')],None)
	guide = Button.inline(i18n.text(config.OWNER_ID, 'guide.manage'), b'guide:manage')
	rows = [advanced_view.button('permissions'), [guide], advanced_view.button('data'), advanced_view.button('health'), advanced_view.button('stop', bg_danger=True)]
	rows.append([Button.inline(advanced_view.label('back'),b'main_menu')])
	await advanced_view.show(event,bot,advanced_view.label('title'),rows,None)
	return None

async def data(event: Event, bot: Client) -> None:
	info = backups.state()
	entries = info.get('entries', [])
	last = advanced_view.stamp(entries[-1]) if entries else '-'
	name = info.get('title')
	if info.get('channel'):
		try:
			name = (await backups.target(bot, info)).title
		except Exception as exc:
			logging.warning('Backup channel lookup: %s', type(exc).__name__)
	text = advanced_view.label('data')
	bind = advanced_view.button('bind')
	if info.get('channel'):
		text = advanced_view.label('channel', channel=name or advanced_view.label('unavailable'), last=last)
		bind = advanced_view.button('change', 'bind')
	rows = [bind, advanced_view.button('save', bg_success=True), advanced_view.button('restore')]
	await ui.send_or_edit(event, bot, text, [*rows, advanced_view.button('back', 'menu')], parse_mode=None)


async def receive(event: Event, bot: Client) -> None:
	if not advanced_view.authorized(event) or event.raw_text == '/start':
		return
	state = ui.get_state(config.OWNER_ID)
	if state not in ('backup_bind','backup_upload'):
		return
	ui.set_state(config.OWNER_ID,None)
	try:
		if state == 'backup_bind':
			await backups.bind(bot,event)
			await ui.discard(event, 'Backup input')
			await data(event,bot)
		else:
			await restore_screen.preview(event,bot,message=event.message)
	except Exception as exc:
		logging.warning('Backup input: %s',type(exc).__name__)
		if state == 'backup_bind':
			await advanced_view.show(event, bot, advanced_view.label('bind_failed'), back='data')
		else:
			await advanced_view.show(event, bot, advanced_view.label('failure'), back='restore')
	raise events.StopPropagation

async def route(event: Event, bot: Client, action: str) -> Any:
	uid = config.OWNER_ID
	if recovery.rescue and not action.startswith(('restore','apply_','cancel','pick_','upload')):
		return await panel(event,bot)
	if action.startswith('cancel_restore'):
		token = action.removeprefix('cancel_restore_')
		if not token or token != recovery.pending.get('token'):
			return None
		recovery.discard()
		action = 'restore'
	ui.set_state(uid,None)
	if action == 'menu':
		return await panel(event,bot)
	if action == 'permissions' or action.startswith('restrict_'):
		return await policy_panel(event, bot, action)
	if action == 'health':
		return await advanced_view.show(event,bot,health.report(uid))
	if action == 'stop' or action.startswith('halt_'):
		return await stop_panel(event, bot, action)
	return await backup_panel(event, bot, action)


async def backup_panel(event: Event, bot: Client, action: str) -> Any:
	if action == 'cancel':
		confirmation.clear()
		return await panel(event,bot)
	if action in ('save','restore','upload'):
		try:
			archive.password()
		except ValueError as exc:
			raise BackupSetupRequired from exc
	if action in ('data', 'bind', 'save'):
		return await save_panel(event, bot, action)
	return await restore_screen.restore_panel(event, bot, action)

async def policy_panel(event: Event, bot: Client, action: str) -> Any:
	uid = config.OWNER_ID
	if not advanced_view.authorized(event):
		return None
	if action.startswith('restrict_'):
		feature = action.removeprefix('restrict_')
		if feature not in permissions.FEATURES:
			return None
		await permissions.toggle(feature)
	rows = []
	for feature in permissions.FEATURES:
		mode = 'short_owner' if feature in permissions.restricted else 'short_all'
		name = i18n.text(uid, 'permissions.' + feature)
		state = i18n.text(uid, 'permissions.' + mode)
		# البند 24: توحيد التلوين — أحمر للممنوع وأخضر للمسموح.
		style = dict(bg_danger=True) if feature in permissions.restricted else dict(bg_success=True)
		rows.append([ui.styled_button(f'{name} · {state}', ('advanced_restrict_' + feature).encode(), **style)])
	text, rows = paging.layout(uid, 'policy', advanced_view.label('permissions'), rows)
	return await advanced_view.show(event, bot, text, rows)

async def stop_panel(event: Event, bot: Client, action: str) -> Any:
	if action == 'stop':
		count, users = process_manager.member_counts()
		if not count:
			return await advanced_view.show(event,bot,advanced_view.label('none'))
		token = secrets.token_hex(8)
		confirmation.update(token=token, expires=time.monotonic()+60)
		return await advanced_view.show(event,bot,advanced_view.label('confirm_stop',count=count,users=users),[advanced_view.button('confirm','halt_'+token, bg_danger=True),advanced_view.button('cancel','cancel')],None)
	if action.startswith('halt_'):
		if confirmation.get('token') != action[5:] or confirmation['expires'] <= time.monotonic():
			return await panel(event,bot)
		confirmation.clear()
		count = await process_manager.stop_members()
		return await advanced_view.show(event,bot,advanced_view.label('stopped',count=count))
	return None

async def save_panel(event: Event, bot: Client, action: str) -> Any:
	uid = config.OWNER_ID
	if action == 'data':
		return await data(event,bot)
	if action == 'bind':
		ui.set_state(uid,'backup_bind')
		return await advanced_view.show(event,bot,advanced_view.label('bind_prompt'),back='data')
	if action == 'save':
		if backup_job.jobs:
			ui.set_state(uid, 'backup_progress')
			return await advanced_view.show(event, bot, advanced_view.label('busy'), back='data')
		if backups.lock.locked():
			return await advanced_view.show(event,bot,advanced_view.label('busy'),back='data')
		if not backups.state():
			return await route(event,bot,'bind')
		await advanced_view.show(event, bot, advanced_view.label('saving'), back='data')
		if not backup_job.launch(bot):
			return await advanced_view.show(event, bot, advanced_view.label('closing'), back='data')
		ui.set_state(uid, 'backup_progress')
	return None


async def handle(event: Event, bot: Client) -> None:
	if not advanced_view.authorized(event):
		return
	await event.answer()
	action = event.data.decode(errors='replace')[9:]
	try:
		await route(event,bot,action)
	except BackupSetupRequired:
		await advanced_view.show(event, bot, advanced_view.label('setup_required'), back='menu' if recovery.rescue else 'data')
	except Exception as exc:
		logging.error('Advanced settings: %s',type(exc).__name__)
		back = 'restore' if action.startswith(('pick_', 'apply_', 'upload')) else 'data'
		await advanced_view.show(event, bot, advanced_view.label('failure'), back='menu' if recovery.rescue else back)

def register(bot: Client) -> None:
	bot.add_event_handler(lambda e: handle(e,bot), events.CallbackQuery(pattern=b'^advanced_'))
	bot.add_event_handler(lambda e: receive(e,bot), events.NewMessage(func=lambda e: ui.get_state(e.sender_id) in ('backup_upload','backup_bind')))
	if recovery.rescue:
		bot.add_event_handler(lambda e: panel(e,bot),events.NewMessage(pattern=r'^/start$',func=advanced_view.authorized))
