from utils import localization as i18n
from telethon import events
from database import db
from managers import session_manager
from utils.ui import send_or_edit, get_back_button, send_notification

async def auth_start(event, client):
	await send_or_edit(
		event, client, i18n.text(event.sender_id, 'start.link'),
		buttons=[get_back_button(i18n.text(event.sender_id, 'settings.return'), b'main_menu')]
	)

async def logout_handler(event, client):
	from handlers.common.start import start_handler
	try:
		done = await session_manager.logout_client(event.sender_id)
	except Exception:
		done = False
	text = i18n.text(event.sender_id, 'start.signed_out') if done else i18n.text(event.sender_id, 'start.unconfirmed')
	await send_notification(event.sender_id, text, urgent=not done)
	await start_handler(event, client)

async def pending(user_id):
	return await db.fetchone("SELECT 1 FROM sessions WHERE user_id = ? AND logout_pending = 1", (user_id,))

def register_auth_handlers(bot):
	bot.add_event_handler(lambda e: auth_start(e, bot), events.CallbackQuery(data=b'user_auth'))
	bot.add_event_handler(lambda e: logout_handler(e, bot), events.CallbackQuery(data=b'user_logout'))
