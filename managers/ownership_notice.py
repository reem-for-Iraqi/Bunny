"""نص تذكير الملكية وأزراره وإرساله."""
import logging
from functools import partial
from typing import Any

from telethon import Button, errors, types

from managers import ownership_store
from utils import links
from utils import localization as i18n

# حد الرسالة الواحدة. البقية تبقى محفوظة وتظهر بعد تأكيد ما قبلها.
SHOWN = 10
no_profile: set[Any] = set()
# وقائع ما زال احتواؤها جاريًا، فلا يُعرض عنها وصف غير نهائي.
working: set[Any] = set()


def title(item: dict[str, Any]) -> str:
	return ' '.join(item['name'].split())[:128]


def chat_link(item: dict[str, Any], view: dict[str, Any] | None) -> str:
	# الاسم العام من فحص حديث فقط. رابط المعرّف ثابت الوجهة.
	name = view and view['link']
	return f'https://t.me/{name}' if name else f"https://t.me/c/{item['chat']}/1"


def former_button(item: dict[str, Any], view: dict[str, Any] | None, label: str, profile: bool) -> Any:
	name = view and view['former']
	if name:
		return Button.url(label, 'https://t.me/' + name)
	if profile and item['former']:
		return types.KeyboardInlineButton(label, types.InputInlineButtonTypeUserProfile(types.InputUser(item['former'], 0)))
	return None


def item_buttons(uid: int, token: str, item: dict[str, Any], prefix: str, buttons: bool, profile: bool) -> list[list[Any]]:
	view = ownership_store.views.get(uid, {}).get(token)
	rows = []
	if buttons:
		label = prefix + i18n.text(uid, 'block_transfer.contact')
		button = former_button(item, view, label, profile)
		if button:
			rows.append([button])
		kind = 'block_transfer.open_channel' if item['kind'] == 'channel' else 'block_transfer.open_group'
		rows.append([Button.url(prefix + i18n.text(uid, kind), chat_link(item, view))])
	rows.append([Button.inline(prefix + '\u2705 ' + i18n.text(uid, 'block_transfer.checked'), f'transfer_ok_{token}'.encode())])
	return rows


def previous(uid: int, token: str, item: dict[str, Any], buttons: bool, profile: bool) -> list[str]:
	"""الزر يكفي للوصول إلى المالك السابق، فيُكتب اسمه فقط إذا رفض تيليجرام الزر."""
	view = ownership_store.views.get(uid, {}).get(token)
	if buttons and former_button(item, view, '', profile):
		return []
	name = view and view['person']
	return [i18n.text(uid, 'block_transfer.previous', name=name)] if name else []


def linked(uid: int, token: str, item: dict[str, Any], buttons: bool) -> str:
	view = ownership_store.views.get(uid, {}).get(token)
	return links.marked(title(item), chat_link(item, view)) if buttons else title(item)


def wording(uid: int, key: str, **values: Any) -> str:
	return i18n.text(uid, 'block_transfer.' + key, **values)


def single(uid: int, token: str, item: dict[str, Any], buttons: bool, profile: bool) -> str:
	say = partial(wording, uid)
	lines = ['\u26a0\ufe0f ' + say('alert'), say('moved', name=linked(uid, token, item, buttons))]
	if item['acted']:
		lines.append(say('protected'))
	if not item['complete']:
		lines.append(say('incomplete'))
	lines.append(say('still_yours' if token in ownership_store.views.get(uid, {}) else 'unverified'))
	return links.join('\n\n', lines + previous(uid, token, item, buttons, profile) + [say('repeat')])


def several(uid: int, shown: list[tuple[str, dict[str, Any]]], hidden: int, buttons: bool, profile: bool) -> str:
	say = partial(wording, uid)
	blocks = ['\u26a0\ufe0f ' + say('alert'), say('moved_many')]
	for number, (token, item) in enumerate(shown, 1):
		lines: list[str] = [links.join('', (f'{number}. «', linked(uid, token, item, buttons), '»'))]
		if item['acted']:
			lines.append(say('protected_one'))
		if not item['complete']:
			lines.append(say('incomplete'))
		lines.append(say('yours_one' if token in ownership_store.views.get(uid, {}) else 'unverified_one'))
		blocks.append(links.join('\n', lines + previous(uid, token, item, buttons, profile)))
	if hidden:
		blocks.append(say('more', count=hidden))
	return links.join('\n\n', [*blocks, say('check_many'), say('repeat')])


def render(uid: int, *, buttons: bool = True, profile: bool = True) -> tuple[str, list[list[Any]]] | None:
	items = [(token, item) for token, item in ownership_store.users[uid]['items'].items() if not item['hold'] and token not in working]
	if not items:
		return None
	shown = items[:SHOWN]
	if len(items) == 1:
		text = single(uid, *shown[0], buttons, profile)
	else:
		text = several(uid, shown, len(items) - len(shown), buttons, profile)
	rows = []
	for number, (token, item) in enumerate(shown, 1):
		rows += item_buttons(uid, token, item, '' if len(items) == 1 else f'{number} · ', buttons, profile)
	return text, rows


async def post(uid: int, method: Any, *args: Any, **kwargs: Any) -> Any:
	"""إرسال أو تحديث. إذا رفض تيليجرام زرًا يُحذف ويبقى زر التأكيد."""
	for buttons, profile in ((True, True), (True, False), (False, False)):
		if profile and uid in no_profile:
			continue
		content = render(uid, buttons=buttons, profile=profile)
		if content is None:
			return None
		try:
			return await method(uid, *args, content[0], buttons=content[1], **{'link_preview': False, **links.options(content[0])}, **kwargs)
		except errors.MessageNotModifiedError:
			return None
		except errors.BadRequestError as exc:
			if profile:
				no_profile.add(uid)
			logging.warning('Ownership reminder buttons refused: %s', type(exc).__name__)
		except Exception as exc:
			logging.warning('Ownership reminder not sent: %s', type(exc).__name__)
			return None
	return None


async def erase(uid: int, message_id: int) -> None:
	from managers import session_manager
	bot = session_manager.bot_client
	if not bot or not message_id:
		return
	try:
		await bot.delete_messages(uid, message_id)
	except Exception as exc:
		logging.warning('Ownership reminder cleanup failed: %s', type(exc).__name__)


async def deliver(uid: int) -> bool:
	from managers import session_manager
	async with ownership_store.gate(uid):
		account = ownership_store.users.get(uid)
		if not account:
			return False
		if not account['items']:
			await drop(uid)
			return False
		bot = session_manager.bot_client
		sent = await post(uid, bot.send_message, silent=False) if bot else None
		if sent:
			old, account['notice'] = account['notice'], sent.id
			await ownership_store.save()
			await erase(uid, old)
	return True


async def drop(uid: int) -> None:
	account = ownership_store.users.pop(uid)
	ownership_store.views.pop(uid, None)
	await ownership_store.save()
	await erase(uid, account['notice'])
