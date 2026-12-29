import asyncio
import logging
import time
import secrets
from datetime import datetime, timezone
from telethon import events, Button
from database import archive
from managers import backups, recovery, health, process_manager, permissions
from utils import ui, localization as i18n
import config

jobs = set()
confirmation = {}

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
	return (label('partial') + ' ' if item.get('partial') else '') + datetime.fromtimestamp(item['stamp'],timezone.utc).strftime('%Y-%m-%d %H:%M UTC')

async def panel(event, bot):
	ui.set_state(config.OWNER_ID,None)
	if recovery.rescue:
		return await show(event,bot,label('rescue'),[button('restore')],None)
	guide = Button.inline(i18n.text(config.OWNER_ID, 'guide.manage'), b'guide:manage')
	rows = [button('permissions'), [guide], button('data'), button('health'), button('stop', bg_danger=True)]
	rows.append([Button.inline(label('back'),b'main_menu')])
	await show(event,bot,f"**{label('title')}**",rows,None)

async def data(event, bot):
	info = backups.state()
	entries = info.get('entries',[])
	text = label('channel', channel=info.get('channel','-'), last=stamp(entries[-1]) if entries else '-')
	rows = [button('bind'),button('save', bg_success=True),button('restore')]
	await show(event, bot, text, rows)

async def background(bot):
	try:
		await backups.save(bot)
	except Exception as exc:
		logging.error('Backup job failed: %s',type(exc).__name__)
		await ui.send_notification(config.OWNER_ID,label('failure'),urgent=True)

def launch(bot):
	if getattr(bot, "closing", False) is True:
		return False
	task = asyncio.create_task(background(bot))
	jobs.add(task)
	task.add_done_callback(jobs.discard)
	return True

async def preview(event, bot, item=None, message=None):
	members, files, token = await recovery.preview(bot,item,message)
	if message:
		try:
			await message.delete()
		except Exception as exc:
			logging.warning('Restore attachment cleanup: %s',type(exc).__name__)
	await show(event,bot,label('confirm_restore',members=members,files=files),
		[button('confirm','apply_'+token, bg_danger=True),button('cancel','cancel')],None)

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
			await data(event,bot)
		else:
			await preview(event,bot,message=event.message)
	except Exception as exc:
		logging.warning('Backup input: %s',type(exc).__name__)
		await show(event,bot,label('failure'))
	raise events.StopPropagation

async def route(event, bot, action):
	uid = config.OWNER_ID
	if recovery.rescue and not action.startswith(('restore','apply_','cancel','pick_','upload')):
		return await panel(event,bot)
	ui.set_state(uid,None)
	if action == 'menu':
		return await panel(event,bot)
	if action == 'permissions' or action.startswith('restrict_'):
		return await policy_panel(event, bot, action)
	if action == 'health':
		return await show(event,bot,health.report(uid))
	if action == 'stop' or action.startswith('halt_'):
		return await stop_panel(event, bot, action)
	if action == 'cancel':
		confirmation.clear()
		recovery.discard()
		return await panel(event,bot)
	if action in ('save','restore','upload'):
		archive.password()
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
		mode = 'owner' if feature in permissions.restricted else 'everyone'
		name = i18n.text(uid, 'permissions.' + feature)
		state = i18n.text(uid, 'permissions.' + mode)
		rows.append([Button.inline(f'{name} · {state}', ('advanced_restrict_' + feature).encode())])
	return await show(event, bot, f"**{label('permissions')}**", rows)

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
		if jobs or backups.lock.locked():
			return await show(event,bot,label('busy'))
		if not backups.state():
			return await route(event,bot,'bind')
		if not launch(bot):
			return await show(event,bot,label("closing"))
		return await show(event,bot,label('saving'),back='data')

async def restore_panel(event, bot, action):
	uid = config.OWNER_ID
	if action == 'restore':
		try:
			entries = backups.state().get('entries',[])
		except (OSError,ValueError,AttributeError):
			entries = []
		rows = [[Button.inline(stamp(item), f"advanced_pick_{item['id']}".encode())] for item in sorted(reversed(entries), key=lambda e: bool(e.get('partial')))]
		return await show(event,bot,label('choose'),rows+[button('upload', bg_primary=True)])
	if action.startswith('pick_'):
		item = next(x for x in backups.state()['entries'] if str(x['id']) == action[5:])
		return await preview(event,bot,item=item)
	if action == 'upload':
		ui.set_state(uid,'backup_upload')
		return await show(event,bot,label('upload_prompt'))
	if action.startswith('apply_'):
		return await apply_restore(event, bot, action[6:])

async def apply_restore(event, bot, token):
	restart = False
	try:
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
		await show(event, bot, text)
	finally:
		if restart:
			asyncio.create_task(disconnect(bot))


async def disconnect(bot):
	await bot.disconnect()

async def handle(event, bot):
	if not authorized(event):
		return
	await event.answer()
	try:
		await route(event,bot,event.data.decode()[9:])
	except Exception as exc:
		logging.error('Advanced settings: %s',type(exc).__name__)
		await show(event,bot,label('failure'))

def register(bot):
	bot.add_event_handler(lambda e: handle(e,bot), events.CallbackQuery(pattern=b'^advanced_'))
	bot.add_event_handler(lambda e: receive(e,bot), events.NewMessage(func=lambda e: ui.get_state(e.sender_id) in ('backup_upload','backup_bind')))
	if recovery.rescue:
		bot.add_event_handler(lambda e: panel(e,bot),events.NewMessage(pattern=r'^/start$',func=authorized))
