from utils.setup_env import numeric_id
from telethon import events, Button, types
from utils import localization as i18n
from utils.ui import send_or_edit, set_state, get_state, get_back_button
from database import models

async def monitor_dashboard(event, client):
	user_id = event.sender_id
	set_state(user_id, None)
	
	monitored_users = await models.get_monitored_users(user_id)
	
	buttons = []
	for user in monitored_users:
		target_name = user['target_name']
		target_id = user['target_id']
		is_paused = user['is_paused']
		status = i18n.text(user_id, 'monitor.paused' if is_paused else 'monitor.active')
		buttons.append([Button.inline(f"{status} · {target_name}", f"monitor_manage_{target_id}".encode('utf-8'))])
		
	buttons.append([Button.inline(i18n.text(user_id, 'monitor.add_btn'), b'monitor_add')])
	buttons.append(get_back_button(i18n.text(user_id, 'settings.back'), b'user_settings'))
	
	await send_or_edit(event, client, i18n.text(user_id, 'monitor.title'), buttons)

async def manage_user_dashboard(event, client, override_target_id=None):
	user_id = event.sender_id
	if override_target_id is not None:
		target_id = override_target_id
	else:
		data = event.data.decode('utf-8')
		target_id = int(data.split('_')[2])
	
	monitored_user = await models.get_monitored_user(user_id, target_id)
	if not monitored_user:
		await monitor_dashboard(event, client)
		return
		
	is_paused = monitored_user['is_paused']
	toggle_btn_text = i18n.text(user_id, 'monitor.resume_btn') if is_paused else i18n.text(user_id, 'monitor.pause_btn')
	
	buttons = [
		[Button.inline(toggle_btn_text, f"monitor_toggle_{target_id}".encode('utf-8'))],
		[Button.inline(i18n.text(user_id, 'monitor.delete_btn'), f"monitor_delete_{target_id}".encode('utf-8'))],
		get_back_button(i18n.text(user_id, 'settings.back'), b'monitor_dashboard')
	]
	
	await send_or_edit(event, client, monitored_user['target_name'], buttons)

async def toggle_monitor_status(event, client):
	user_id = event.sender_id
	data = event.data.decode('utf-8')
	target_id = int(data.split('_')[2])
	
	monitored_user = await models.get_monitored_user(user_id, target_id)
	if monitored_user:
		new_status = not monitored_user['is_paused']
		await models.update_monitor_status(user_id, target_id, new_status)
		
	await manage_user_dashboard(event, client, override_target_id=target_id)

async def delete_monitored_user(event, client):
	user_id = event.sender_id
	data = event.data.decode('utf-8')
	target_id = int(data.split('_')[2])
	
	await models.remove_monitored_user(user_id, target_id)
	await monitor_dashboard(event, client)

async def add_monitor_start(event, client):
	user_id = event.sender_id
	set_state(user_id, 'monitor_add')
	await send_or_edit(
		event, client,
		i18n.text(user_id, 'monitor.ask_user'),
		buttons=[get_back_button(i18n.text(user_id, 'settings.back'), b'monitor_dashboard')]
	)

async def add_monitor_process(event, client):
	user_id = event.sender_id
	if get_state(user_id) != 'monitor_add':
		return
		
	text = event.message.text.strip().replace('@', '')
	await event.delete()
	
	try:
		if text.isdigit() or (text.startswith('-') and text[1:].isdigit()):
			target_id = numeric_id(text, signed=True)
		else:
			target_id = text
			
		entity = await client.get_entity(target_id)
		if not isinstance(entity, types.User) or entity.deleted or entity.bot:
			raise ValueError('Expected a person')
		
		target_actual_id = entity.id
		target_name = getattr(entity, 'first_name', getattr(entity, 'title', str(target_actual_id)))
		
		await models.add_monitored_user(user_id, target_actual_id, target_name)
		set_state(user_id, None)
		
		await monitor_dashboard(event, client)
	except Exception:
		await send_or_edit(
			event, client,
			i18n.text(user_id, 'monitor.not_found'),
			buttons=[get_back_button(i18n.text(user_id, 'settings.back'), b'monitor_dashboard')]
		)

async def delete_notification(event, client):
	try:
		await event.delete()
	except Exception:
		pass

async def check_and_notify_monitored_message(event, db_user_id):
	if getattr(event.message, 'fwd_from', None):
		return
	if not event.is_group or not event.sender_id or event.out:
		return
		
	try:
		monitored = await models.get_monitored_user(db_user_id, event.sender_id)
		if monitored and not monitored['is_paused']:
			from managers import session_manager
			import logging
			
			sender = await event.get_sender()
			user_name = getattr(sender, 'first_name', '') or getattr(sender, 'title', str(event.sender_id))
			
			chat = await event.get_chat()
			chat_name = getattr(chat, 'title', str(event.chat_id)) if chat else str(event.chat_id)
			message_text = event.message.message or ""
			
			notification_text = i18n.text(db_user_id, 'monitor.notification', user_name=user_name, chat_name=chat_name, message=message_text)
			
			chat_username = getattr(chat, 'username', None)
			if chat_username:
				msg_link = f"https://t.me/{chat_username}/{event.message.id}"
			else:
				c_id = str(event.chat_id).replace("-100", "")
				msg_link = f"https://t.me/c/{c_id}/{event.message.id}"
			
			buttons = [
				[
					Button.url(i18n.text(db_user_id, 'monitor.read_btn'), msg_link),
					Button.inline(i18n.text(db_user_id, 'monitor.delete_notif_btn'), b'delnotif')
				]
			]
			
			from managers import process_manager
			if session_manager.bot_client and db_user_id not in process_manager.blocked and session_manager.clients.get(db_user_id) is event.client:
				await session_manager.bot_client.send_message(db_user_id, notification_text, buttons=buttons)
	except Exception as e:
		import logging
		logging.error(f"Error in monitor message handling for {db_user_id}: {e}")

def register_monitor_handlers(bot):
	bot.add_event_handler(lambda e: monitor_dashboard(e, bot), events.CallbackQuery(data=b'monitor_dashboard'))
	bot.add_event_handler(lambda e: manage_user_dashboard(e, bot), events.CallbackQuery(pattern=b'monitor_manage_.*'))
	bot.add_event_handler(lambda e: toggle_monitor_status(e, bot), events.CallbackQuery(pattern=b'monitor_toggle_.*'))
	bot.add_event_handler(lambda e: delete_monitored_user(e, bot), events.CallbackQuery(pattern=b'monitor_delete_.*'))
	bot.add_event_handler(lambda e: add_monitor_start(e, bot), events.CallbackQuery(data=b'monitor_add'))
	bot.add_event_handler(lambda e: add_monitor_process(e, bot), events.NewMessage(func=lambda e: get_state(e.sender_id) == 'monitor_add'))
	bot.add_event_handler(lambda e: delete_notification(e, bot), events.CallbackQuery(pattern=b'delnotif'))
