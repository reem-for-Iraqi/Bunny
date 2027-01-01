import asyncio
import logging
import time
import secrets
from datetime import datetime, timezone
from telethon import events, Button
from database import archive
from handlers.user import paging
from managers import backups, recovery, health, process_manager, permissions
from utils import ui, localization as i18n
import config

jobs = set()
closing = set()
confirmation = {}

class BackupSetupRequired(ValueError):
	pass


def label(key, **values):
	return i18n.text(config.OWNER_ID, 'advanced.'+key, **values)

def button(key, action=None, **style):
	text = label(key)
	data = ('advanced_'+(action or key)).encode()
	return [ui.styled_button(text, data, **style) if style else Button.inline(text, data)]

def authorized(event):
	return bool(config.OWNER_ID and event.sender_id == config.OWNER_ID and event.is_private)

async def show(event, bot, text, rows=None, back='menu'):
	buttons = list(rows or [])
	if back:
		buttons.append(button('back', back))
	await ui.send_or_edit(event, bot, text, buttons)

def stamp(item):
	return (label('partial') + ' ' if item.get('partial') else '') + datetime.fromtimestamp(item['stamp'],timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC') + f" · #{item['id']}"

async def panel(event, bot):
	ui.set_state(config.OWNER_ID,None)
	paging.reset(config.OWNER_ID)
	if recovery.rescue:
		return await show(event,bot,label('rescue'),[button('restore')],None)
	guide = Button.inline(i18n.text(config.OWNER_ID, 'guide.manage'), b'guide:manage')
	rows = [button('permissions'), [guide], button('data'), button('health'), button('stop', bg_danger=True)]
	rows.append([Button.inline(label('back'),b'main_menu')])
	await show(event,bot,label('title'),rows,None)

async def data(event, bot):
	info = backups.state()
	entries = info.get('entries', [])
	last = stamp(entries[-1]) if entries else '-'
	name = info.get('title')
	if info.get('channel'):
		try:
			name = (await backups.target(bot, info)).title
		except Exception as exc:
			logging.warning('Backup channel lookup: %s', type(exc).__name__)
	text = label('data')
	bind = button('bind')
	if info.get('channel'):
		text = label('channel', channel=name or label('unavailable'), last=last)
		bind = button('change', 'bind')
	rows = [bind, button('save', bg_success=True), button('restore')]
	await ui.send_or_edit(event, bot, text, rows + [button('back', 'menu')], parse_mode=None)


async def backup_status(bot, text, finished=False):
	uid = config.OWNER_ID
	async with bot.gate(uid):
		if ui.get_state(uid) != 'backup_progress':
			return False
		if finished:
			ui.set_state(uid, None)
		message_id = ui.last_messages.get(uid)
		if message_id:
			await bot.edit_message(uid, message_id, text, buttons=[button('back', 'data')])
			return True
		return False


async def background(bot):
	async def verifying():
		try:
			async with asyncio.timeout(3):
				await backup_status(bot, label('verifying'))
		except Exception as exc:
			logging.warning('Backup progress: %s', type(exc).__name__)

	try:
		partial = await backups.save(bot, verifying=verifying)
	except backups.RetentionFailed as exc:
		failed = True
		logging.warning('Backup retention: %s', type(exc.__cause__).__name__)
		text = label('saved_partial' if exc.partial else 'saved') + '\n' + label('retention_warning')
	except Exception as exc:
		failed = True
		logging.error('Backup job failed: %s', type(exc).__name__)
		text = label('failure')
	else:
		failed = False
		text = label('saved_partial' if partial else 'saved')
	try:
		shown = await backup_status(bot, text, finished=True)
	except Exception as exc:
		logging.warning('Backup status: %s', type(exc).__name__)
		shown = False
	if not shown and failed:
		await ui.send_notification(config.OWNER_ID, text, urgent=True)


def launch(bot):
	if getattr(bot, "closing", False) is True:
		return False
	task = asyncio.create_task(background(bot))
	jobs.add(task)
	task.add_done_callback(jobs.discard)
	return True

async def preview(event, bot, item=None, message=None):
	await show(event, bot, label('checking'), back=None)
	members, files, token = await recovery.preview(bot,item,message)
	if message:
		try:
			await message.delete()
		except Exception as exc:
			logging.warning('Restore attachment cleanup: %s',type(exc).__name__)
	text = label('confirm_restore',members=members,files=files)
	if item:
		text = stamp(item) + '\n' + text
	await show(event,bot,text,
		[button('confirm','apply_'+token, bg_danger=True),button('cancel','cancel_restore_'+token)],None)

async def receive(event, bot):
	if not authorized(event) or event.raw_text == '/start':
		return
	state = ui.get_state(config.OWNER_ID)
	if state not in ('backup_bind','backup_upload'):
		return
	ui.set_state(config.OWNER_ID,None)
	try:
		if state == 'backup_bind':
			await backups.bind(bot,event)
			try:
				await event.delete()
			except Exception as exc:
				logging.warning('Backup input cleanup: %s', type(exc).__name__)
			await data(event,bot)
		else:
			await preview(event,bot,message=event.message)
	except Exception as exc:
		logging.warning('Backup input: %s',type(exc).__name__)
		if state == 'backup_bind':
			await show(event, bot, label('bind_failed'), back='data')
		else:
			await show(event, bot, label('failure'), back='restore')
	raise events.StopPropagation

async def route(event, bot, action):
	uid = config.OWNER_ID
	if recovery.rescue and not action.startswith(('restore','apply_','cancel','pick_','upload')):
		return await panel(event,bot)
	if action.startswith('cancel_restore'):
		token = action.removeprefix('cancel_restore_')
		if not token or token != recovery.pending.get('token'):
			return
		recovery.discard()
		action = 'restore'
	ui.set_state(uid,None)
	if action == 'menu':
		return await panel(event,bot)
	if action == 'permissions' or action.startswith('restrict_'):
		return await policy_panel(event, bot, action)
	if action == 'health':
		return await show(event,bot,health.report(uid))
	if action == 'stop' or action.startswith('halt_'):
		return await stop_panel(event, bot, action)
	return await backup_panel(event, bot, action)


async def backup_panel(event, bot, action):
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
	return await restore_panel(event, bot, action)

async def policy_panel(event, bot, action):
	uid = config.OWNER_ID
	if not authorized(event):
		return
	if action.startswith('restrict_'):
		feature = action.removeprefix('restrict_')
		if feature not in permissions.FEATURES:
			return
		await permissions.toggle(feature)
	rows = []
	for feature in permissions.FEATURES:
		mode = 'short_owner' if feature in permissions.restricted else 'short_all'
		name = i18n.text(uid, 'permissions.' + feature)
		state = i18n.text(uid, 'permissions.' + mode)
		# البند 24: توحيد التلوين — أحمر للممنوع وأخضر للمسموح.
		style = dict(bg_danger=True) if feature in permissions.restricted else dict(bg_success=True)
		rows.append([ui.styled_button(f'{name} · {state}', ('advanced_restrict_' + feature).encode(), **style)])
	text, rows = paging.layout(uid, 'policy', label('permissions'), rows)
	return await show(event, bot, text, rows)

async def stop_panel(event, bot, action):
	if action == 'stop':
		count, users = process_manager.member_counts()
		if not count:
			return await show(event,bot,label('none'))
		token = secrets.token_hex(8)
		confirmation.update(token=token, expires=time.monotonic()+60)
		return await show(event,bot,label('confirm_stop',count=count,users=users),[button('confirm','halt_'+token, bg_danger=True),button('cancel','cancel')],None)
	if action.startswith('halt_'):
		if confirmation.get('token') != action[5:] or confirmation['expires'] <= time.monotonic():
			return await panel(event,bot)
		confirmation.clear()
		count = await process_manager.stop_members()
		return await show(event,bot,label('stopped',count=count))

async def save_panel(event, bot, action):
	uid = config.OWNER_ID
	if action == 'data':
		return await data(event,bot)
	if action == 'bind':
		ui.set_state(uid,'backup_bind')
		return await show(event,bot,label('bind_prompt'),back='data')
	if action == 'save':
		if jobs:
			ui.set_state(uid, 'backup_progress')
			return await show(event, bot, label('busy'), back='data')
		if backups.lock.locked():
			return await show(event,bot,label('busy'),back='data')
		if not backups.state():
			return await route(event,bot,'bind')
		await show(event, bot, label('saving'), back='data')
		if not launch(bot):
			return await show(event, bot, label('closing'), back='data')
		ui.set_state(uid, 'backup_progress')

async def restore_panel(event, bot, action):
	uid = config.OWNER_ID
	if action == 'restore':
		try:
			entries = backups.state().get('entries',[])
		except (OSError,ValueError,AttributeError):
			entries = []
		rows = [[Button.inline(stamp(item), f"advanced_pick_{item['id']}".encode())] for item in sorted(reversed(entries), key=lambda e: bool(e.get('partial')))]
		text, rows = paging.layout(uid, 'backups', label('choose'), rows, after=[button('upload', bg_primary=True)])
		return await show(event, bot, text, rows, back='menu' if recovery.rescue else 'data')
	if action.startswith('pick_'):
		item = next(x for x in backups.state()['entries'] if str(x['id']) == action[5:])
		return await preview(event,bot,item=item)
	if action == 'upload':
		ui.set_state(uid,'backup_upload')
		return await show(event,bot,label('upload_prompt'), back='restore')
	if action.startswith('apply_'):
		return await apply_restore(event, bot, action[6:])

async def apply_restore(event, bot, token):
	try:
		await show(event, bot, label('restoring'), back=None)
	except Exception as exc:
		logging.warning('Restore status: %s', type(exc).__name__)
	uid = config.OWNER_ID
	progress = ui.last_messages.get(uid)
	try:
		clean = await recovery.confirm(token)
		restart = recovery.rescue
	except recovery.RestartRequired:
		restart = True
		text = label('restart_warning')
	else:
		text = label('restored')
		if clean is False:
			text += '\n' + label('cleanup_warning')
	finally:
		# Stopping the owner's session clears the dashboard even on failure.
		if progress:
			ui.last_messages.setdefault(uid, progress)
	try:
		await show(event, bot, text, back=None if restart else 'data')
	except Exception as exc:
		logging.warning('Restore result delivery: %s', type(exc).__name__)
		await ui.send_notification(uid, text, urgent=True)
	finally:
		if restart:
			task = asyncio.create_task(disconnect(bot))
			closing.add(task)
			task.add_done_callback(closing.discard)


async def disconnect(bot):
	await bot.disconnect()

async def handle(event, bot):
	if not authorized(event):
		return
	await event.answer()
	action = event.data.decode(errors='replace')[9:]
	try:
		await route(event,bot,action)
	except BackupSetupRequired:
		await show(event, bot, label('setup_required'), back='menu' if recovery.rescue else 'data')
	except Exception as exc:
		logging.error('Advanced settings: %s',type(exc).__name__)
		back = 'restore' if action.startswith(('pick_', 'apply_', 'upload')) else 'data'
		await show(event, bot, label('failure'), back='menu' if recovery.rescue else back)

def register(bot):
	bot.add_event_handler(lambda e: handle(e,bot), events.CallbackQuery(pattern=b'^advanced_'))
	bot.add_event_handler(lambda e: receive(e,bot), events.NewMessage(func=lambda e: ui.get_state(e.sender_id) in ('backup_upload','backup_bind')))
	if recovery.rescue:
		bot.add_event_handler(lambda e: panel(e,bot),events.NewMessage(pattern=r'^/start$',func=authorized))
