import asyncio
import logging
from typing import Any

from telethon import Button, errors, types, utils

from handlers.user.transfer_delete import enabled, search
from managers.ownership_check import public_name
from utils import localization as i18n
from utils.kinds import Client


async def lookup(client: Client, msg: Any, owner: int, match: Any) -> tuple[Any, tuple[int, Any]] | None:
	try:
		async with asyncio.timeout(4):
			return await search(client, msg, owner, match)
	except Exception as exc:
		logging.debug('Previous owner unavailable: %s', type(exc).__name__)
	return None

async def contact(client: Client, uid: int, user: Any, owner: int | None = None) -> tuple[str, Any]:
	label = i18n.text(owner, 'block_transfer.contact')
	text = i18n.text(owner, 'block_transfer.previous', uid=uid)
	if not isinstance(user, types.User) or user.min or user.id != uid:
		try:
			user = await asyncio.wait_for(client.get_entity(types.PeerUser(uid)), 2)
		except Exception:
			pass
	if isinstance(user, types.User) and user.id == uid:
		if user.deleted or user.bot:
			return text + ' · ' + i18n.text(owner, 'block_transfer.unavailable'), None
		name = ' '.join(utils.get_display_name(user).split())[:80]
		if name:
			text += ' · ' + name
		username = public_name(user)
		if username:
			return text + ' · @' + username, Button.url(label, 'https://t.me/' + username)
	profile = types.InputInlineButtonTypeUserProfile(types.InputUser(uid, 0))
	return text, types.KeyboardInlineButton(label, profile)

async def notify(bot: Client, client: Client, owner: int, name: int | str, result: Any) -> Any:
	if not result:
		return None
	try:
		info, button = await contact(client, result[0], result[1], owner=owner)
		if not await enabled(owner):
			return None
		text = i18n.text(owner, 'block_transfer.rejected', name=name) + '\n' + info
		close = [[Button.inline(i18n.text(owner, 'delete.close_btn'), b'close_notif')]]
		if button:
			try:
				return await bot.send_message(owner, text, buttons=[[button], *close], parse_mode=None, silent=True)
			except errors.BadRequestError:
				text += '\n' + i18n.text(owner, 'block_transfer.failed')
		await bot.send_message(owner, text, buttons=close, parse_mode=None, silent=True)
	except Exception as exc:
		logging.warning('Previous owner notification failed: %s', type(exc).__name__)
