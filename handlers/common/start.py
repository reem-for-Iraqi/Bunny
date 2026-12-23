from telethon import events, Button
from utils import localization as i18n
from utils.ui import send_or_edit, set_state
from database import models
from handlers.user.auth import pending
from managers import process_manager
from managers import session_manager
import config

async def start_handler(event, client):
	user_id = event.sender_id
	set_state(user_id, None)
	user = await models.get_user(user_id)
	force_new = isinstance(event, events.NewMessage.Event)
	
	if not user or not user['is_approved']:
		buttons = [
			[Button.url(i18n.text(user_id, 'start.contact_owner_btn'), f"tg://resolve?domain={config.ADMIN_USERNAME_TO_CONNECT}")],
			[Button.url(i18n.text(user_id, 'start.dev_contact_btn'), "tg://resolve?domain=Developer3030")]
		]
		await send_or_edit(event, client, i18n.text(user_id, 'start.no_membership'), buttons, force_new=force_new)
		return

	settings = await models.get_settings(user_id)
	active_list_name = None
	if settings and settings['active_list_id']:
		list_data = await models.get_list(settings['active_list_id'], user_id)
		if list_data:
			active_list_name = list_data['name']
			
	lists_btn_text = i18n.text(user_id, 'start.lists_btn')
	if active_list_name:
		lists_btn_text = i18n.text(user_id, 'start.lists_btn_active').replace('{list_name}', active_list_name)

	buttons = [
		[Button.inline(i18n.text(user_id, 'start.settings_btn'), b'user_settings')],
		[Button.inline(lists_btn_text, b'user_lists')]
	]
	
	session_str = await models.get_session(user_id)
	if await pending(user_id):
		buttons.append([Button.inline(i18n.text(user_id, 'start.recheck'), b'user_logout')])
	elif session_str:
		buttons.append([Button.inline(i18n.text(user_id, 'start.logout_btn'), b'user_logout')])
		is_active = settings['is_active'] if settings and 'is_active' in settings.keys() else 1
		toggle_btn = i18n.text(user_id, 'start.toggle_off_btn') if is_active else i18n.text(user_id, 'start.toggle_on_btn')
		buttons.append([Button.inline(toggle_btn, b'toggle_script')])
	else:
		buttons.append([Button.inline(i18n.text(user_id, 'start.session_btn'), b'user_auth')])
		
	if user_id == config.OWNER_ID:
		buttons.append([Button.inline(i18n.text(user_id, 'start.manage_commands_btn'), b'owner_commands')])
		buttons.append([Button.inline(i18n.text(user_id, 'start.manage_members_btn'), b'owner_members')])

	if process_manager.active_processes.get(user_id):
		buttons.append([Button.inline(i18n.text(user_id, 'start.stop_all_btn'), b'stop_all_processes')])
		
	buttons.append([Button.inline(i18n.text(user_id, 'mute.btn'), b'mute_dashboard')])
	if session_str:
		buttons.append([Button.inline(i18n.text(user_id, 'report.btn'), b'report_start')])
	buttons.append([Button.inline(i18n.text(user_id, 'start.refresh_btn'), b'refresh_dashboard')])
		
	text = i18n.text(user_id, 'start.owner_dashboard' if user_id == config.OWNER_ID else 'start.user_dashboard')
	await send_or_edit(event, client, text, buttons, force_new=force_new)

async def stop_all_handler(event, client):
	user_id = event.sender_id
	deleting = any(uid == user_id and kind == 'delete' for (uid, _), kind in process_manager.kinds.items())
	await process_manager.stop(user_id)
	if deleting:
		await event.answer()
	else:
		await event.answer(i18n.text(user_id, 'start.stopped'), alert=True)
	await start_handler(event, client)

async def toggle_script_handler(event, client):
	user_id = event.sender_id
	settings = await models.get_settings(user_id)
	session_str = await models.get_session(user_id)
	
	if not settings or not session_str or await pending(user_id): return
	
	is_active = not bool(settings['is_active'] if 'is_active' in settings.keys() else 1)
	loading_msg = i18n.text(user_id, 'start.loading_turn_on') if is_active else i18n.text(user_id, 'start.loading_turn_off')
	
	await send_or_edit(event, client, loading_msg)
	await models.update_settings(user_id, is_active=1 if is_active else 0)
	
	if is_active:
		await session_manager.start_session(user_id)
	else:
		await session_manager.stop_session(user_id)
		
	await start_handler(event, client)

async def refresh_handler(event, client):
	await send_or_edit(event, client, i18n.text(event.sender_id, 'start.loading_refresh'))
	
	import asyncio
	await asyncio.sleep(0.5)
	await start_handler(event, client)

async def close_notif_handler(event, client):
	try:
		await event.delete()
	except Exception:
		pass

def register_start_handler(bot):
	bot.add_event_handler(lambda e: start_handler(e, bot), events.NewMessage(pattern=r'^/start(?:\s|$)'))
	bot.add_event_handler(lambda e: start_handler(e, bot), events.CallbackQuery(data=b'main_menu'))
	bot.add_event_handler(lambda e: stop_all_handler(e, bot), events.CallbackQuery(data=b'stop_all_processes'))
	bot.add_event_handler(lambda e: toggle_script_handler(e, bot), events.CallbackQuery(data=b'toggle_script'))
	bot.add_event_handler(lambda e: refresh_handler(e, bot), events.CallbackQuery(data=b'refresh_dashboard'))
	bot.add_event_handler(lambda e: close_notif_handler(e, bot), events.CallbackQuery(data=b'close_notif'))

