import asyncio
import logging
from typing import Any

from telethon import Button, errors, types

from handlers.user.transfer_delete import enabled, search
from utils import links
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
	"""اسم المالك السابق وزر محادثته. الاسم فارغ إذا لم يُعرف، ولا زر لحساب محذوف أو بوت."""
	label = i18n.text(owner, 'block_transfer.contact')
	if not isinstance(user, types.User) or user.min or user.id != uid:
		try:
			user = await asyncio.wait_for(client.get_entity(types.PeerUser(uid)), 2)
		except Exception:
			pass
	name = ''
	if isinstance(user, types.User) and user.id == uid:
		if user.deleted or user.bot:
			return '', None
		name = links.person(user)
		username = links.public_name(user)
		if username:
			return name, Button.url(label, 'https://t.me/' + username)
	profile = types.InputInlineButtonTypeUserProfile(types.InputUser(uid, 0))
	return name, types.KeyboardInlineButton(label, profile)


def outcome(owner: int, match: Any, found: Any, deleted: bool) -> str:
	kind, name = match[0], match[1]
	# المحادثة المحذوفة لا رابط لها.
	shown = links.named(found[0], name) if found and not deleted else name
	return i18n.text(owner, 'block_transfer.removed' if deleted else 'block_transfer.rejected',
		kind=i18n.text(owner, 'block_transfer.kind_' + kind), name=shown)


async def notify(bot: Client, client: Client, owner: int, match: Any, found: Any, deleted: bool = False) -> Any:
	"""نتيجة الرفض أو الحذف. تصل حتى لو لم يُعرف المالك السابق."""
	try:
		name, button = await contact(client, found[1][0], found[1][1], owner) if found and found[1] else ('', None)
		if not await enabled(owner):
			return None
		text = outcome(owner, match, found, deleted)
		close = [[Button.inline(i18n.text(owner, 'delete.close_btn'), b'close_notif')]]
		if button:
			try:
				return await bot.send_message(owner, text, buttons=[[button], *close], silent=True, **links.options(text))
			except errors.BadRequestError:
				if name:
					text = links.join('\n', (text, i18n.text(owner, 'block_transfer.previous', name=name)))
		await bot.send_message(owner, text, buttons=close, silent=True, **links.options(text))
	except Exception as exc:
		logging.warning('Previous owner notification failed: %s', type(exc).__name__)
	return None
