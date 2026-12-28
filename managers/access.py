from utils import localization as i18n
from telethon import events
from database import models
from utils.ui import set_state

async def check(event):
	from managers import recovery, permissions
	if recovery.maintenance or not event.is_private or getattr(event, 'out', False):
		raise events.StopPropagation
	user_id = event.sender_id
	user = await models.get_user(user_id)
	if user and user['is_approved'] and not user['is_paused']:
		feature = permissions.bot_feature(event)
		if feature and not await permissions.require(user_id, feature):
			if getattr(event, 'data', None) is None:
				set_state(user_id, None)
			else:
				await event.answer()
			raise events.StopPropagation
		return
	set_state(user_id, None)
	if user and user['is_paused']:
		await event.respond(i18n.text(event.sender_id, 'start.paused'))
	elif getattr(event, 'raw_text', '') == '/start':
		return
	else:
		await event.respond(i18n.text(event.sender_id, 'start.inactive'))
	raise events.StopPropagation

def register_access(bot):
	bot.add_event_handler(check, events.NewMessage())
	bot.add_event_handler(check, events.CallbackQuery())
