from telethon import events, Button
from utils import localization as i18n
from utils.ui import send_or_edit, get_back_button
from database import models
from handlers.user.mute_incoming import unmuted

async def mute_dashboard(event, client):
	user_id = event.sender_id
	muted_list = await models.get_muted_users(user_id)
	
	buttons = []
	if muted_list:
		buttons.append([Button.inline(i18n.get_msg('mute.unmute_all'), b'mute_clear_all')])
		
	for m in muted_list:
		display_text = f"{m['target_user_name']} | {m['chat_name']}"
		buttons.append([Button.inline(display_text, f"mute_remove_{m['id']}".encode('utf-8'))])
		
	buttons.append(get_back_button(i18n.get_msg('settings.back'), b'main_menu'))
	
	text = i18n.get_msg('mute.title') if muted_list else i18n.get_msg('mute.no_muted')
	await send_or_edit(event, client, text, buttons)

async def remove_muted(event, client):
	user_id = event.sender_id
	mute_id = int(event.data.decode('utf-8').split('_')[2])
	peer = await models.remove_muted_user_by_id(user_id, mute_id)
	if peer:
		await unmuted(user_id, *peer)
	
	await send_or_edit(event, client, i18n.get_msg('mute.deleted'))
	import asyncio
	await asyncio.sleep(1)
	await mute_dashboard(event, client)

async def clear_all_muted(event, client):
	user_id = event.sender_id
	await models.clear_muted_users(user_id)
	await unmuted(user_id)
	
	await send_or_edit(event, client, i18n.get_msg('mute.deleted'))
	import asyncio
	await asyncio.sleep(1)
	await mute_dashboard(event, client)

def register_mute_handlers(bot):
	bot.add_event_handler(lambda e: mute_dashboard(e, bot), events.CallbackQuery(data=b'mute_dashboard'))
	bot.add_event_handler(lambda e: clear_all_muted(e, bot), events.CallbackQuery(data=b'mute_clear_all'))
	bot.add_event_handler(lambda e: remove_muted(e, bot), events.CallbackQuery(pattern=b'mute_remove_.*'))
