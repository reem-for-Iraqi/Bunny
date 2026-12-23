import asyncio
import logging
import re
from telethon import Button, errors, types, utils
from handlers.user.transfer_delete import target, recent, enabled, identify

async def lookup(client, msg, owner, match):
	try:
		if not recent(msg):
			return None
		async with asyncio.timeout(4):
			chat = await target(client, msg, match[0], match[1])
			if chat:
				return await identify(client, chat, owner, msg.date)
	except Exception as exc:
		logging.debug('Previous owner unavailable: %s', type(exc).__name__)
	return None

async def contact(client, uid, user):
	label = 'فتح المحادثة مع المالك السابق'
	text = f'المالك السابق · ID {uid}'
	if not isinstance(user, types.User) or user.min or user.id != uid:
		try:
			user = await asyncio.wait_for(client.get_entity(types.PeerUser(uid)), 2)
		except Exception:
			pass
	if isinstance(user, types.User) and user.id == uid:
		if user.deleted or user.bot:
			return text + ' · الحساب غير متاح', None
		name = ' '.join(utils.get_display_name(user).split())[:80]
		if name:
			text += ' · ' + name
		username = user.username or next((x.username for x in user.usernames or [] if x.active), None)
		if re.fullmatch('[a-zA-Z0-9_]{1,32}', username or ''):
			return text + ' · @' + username, Button.url(label, 'https://t.me/' + username)
	profile = types.InputInlineButtonTypeUserProfile(types.InputUser(uid, 0))
	return text, types.KeyboardInlineButton(label, profile)

async def notify(bot, client, owner, mid, result):
	if not result:
		return
	try:
		info, button = await contact(client, *result)
		if not await enabled(owner):
			return
		text = f'إشعار نقل {mid}\n{info}'
		close = [[Button.inline('إغلاق', b'close_notif')]]
		if button:
			try:
				return await bot.send_message(owner, text, buttons=[[button]] + close, parse_mode=None)
			except errors.BadRequestError:
				text += '\nتعذّر إرفاق زر الحساب.'
		await bot.send_message(owner, text, buttons=close, parse_mode=None)
	except Exception as exc:
		logging.warning('Previous owner notification failed: %s', type(exc).__name__)
