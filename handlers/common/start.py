from telethon import events, Button
from utils import localization as i18n, ui
from utils.ui import send_or_edit, set_state, contact_button, styled_button
from database import models
from handlers.user import paging
from handlers.user.auth import pending
from handlers.user.lists import list_label
from managers import process_manager
from managers import session_manager, linking, notices
import config

async def start_handler(event, client):
	user_id = event.sender_id
	set_state(user_id, None)
	paging.reset(user_id)
	await linking.cancel(user_id)
	user = await models.get_user(user_id)
	force_new = isinstance(event, events.NewMessage.Event)
	
	if not user or not user['is_approved']:
		buttons = contact_button(user_id, 'start.contact_owner_btn')
		await send_or_edit(event, client, i18n.text(user_id, 'start.no_membership'), buttons, force_new=force_new)
		return

	settings = await models.get_settings(user_id)
	active_list_name = None
	if settings and settings['active_list_id']:
		list_data = await models.get_list(settings['active_list_id'], user_id)
		if list_data:
			active_list_name = list_label(list_data)
			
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
		buttons.append([styled_button(i18n.text(user_id, 'start.logout_btn'), b'user_logout', bg_danger=True)])
		is_active = settings['is_active'] if settings and 'is_active' in settings.keys() else 1
		toggle_btn = i18n.text(user_id, 'start.toggle_off_btn') if is_active else i18n.text(user_id, 'start.toggle_on_btn')
		button = styled_button(toggle_btn, b'toggle_script', bg_danger=True) if is_active else Button.inline(toggle_btn, b'toggle_script')
		buttons.append([button])
	else:
		buttons.append([Button.inline(i18n.text(user_id, 'start.session_btn'), b'user_auth')])
		
	if user_id == config.OWNER_ID:
		buttons.append([Button.inline(i18n.text(user_id, 'start.manage_commands_btn'), b'owner_commands')])
		buttons.append([Button.inline(i18n.text(user_id, 'start.manage_members_btn'), b'owner_members')])
		buttons.append([Button.inline(i18n.text(user_id, 'advanced.title'), b'advanced_menu')])

	if process_manager.has_processes(user_id):
		stop_text = i18n.text(user_id, 'advanced.mine' if user_id == config.OWNER_ID else 'start.stop_all_btn')
		buttons.append([styled_button(stop_text, b'stop_all_processes', bg_danger=True)])
		
	buttons.append([Button.inline(i18n.text(user_id, 'mute.btn'), b'mute_dashboard')])
	if session_str:
		buttons.append([Button.inline(i18n.text(user_id, 'report.btn'), b'report_start')])
	buttons.append([styled_button(i18n.text(user_id, 'guide.title'), b'guide:open', bg_primary=True)])
	buttons.append([Button.inline(i18n.text(user_id, 'start.refresh_btn'), b'refresh_dashboard')])
		
	text = i18n.text(user_id, 'start.owner_dashboard' if user_id == config.OWNER_ID else 'start.user_dashboard')
	await send_or_edit(event, client, f'**{text}**', buttons, force_new=force_new)

async def stop_all_handler(event, client):
	user_id = event.sender_id
	await event.answer()
	await process_manager.stop(user_id)
	await start_handler(event, client)

async def toggle_script_handler(event, client):
	user_id = event.sender_id
	settings = await models.get_settings(user_id)
	session_str = await models.get_session(user_id)
	
	if not settings or not session_str or await pending(user_id): return
	
	is_active = not bool(settings['is_active'] if 'is_active' in settings.keys() else 1)
	await event.answer()
	await models.update_settings(user_id, is_active=1 if is_active else 0)
	
	if is_active:
		await session_manager.start_session(user_id)
	else:
		# Session teardown drops the cached panel. Keep this private dashboard editable.
		message_id = ui.last_messages.get(user_id) or getattr(event, 'message_id', None)
		await session_manager.stop_session(user_id)
		if message_id:
			ui.last_messages.setdefault(user_id, message_id)
		
	await start_handler(event, client)

async def refresh_handler(event, client):
	await event.answer()
	await start_handler(event, client)

async def close_notif_handler(event, client):
	notices.forget(event.sender_id, getattr(event, 'message_id', None))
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

