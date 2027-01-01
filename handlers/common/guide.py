"""Guide reader and private owner editor. Never broadcast document changes."""
import logging
import secrets
from typing import Any

from telethon import Button, errors, events, functions, types

import config
from utils import guide, ui
from utils import localization as i18n
from utils.kinds import Client, Event


def row(text: str, action: str) -> list[Any]:
	return [Button.inline(text, ('guide:' + action).encode())]


def back(uid: int, action: bytes) -> list[Any]:
	return [Button.inline(i18n.text(uid, 'settings.back'), action)]


async def display(event: Event, bot: Client, lang: str, rows: list[list[Any]], *, draft: tuple[str, str | None] | None = None) -> None:
	uid = event.sender_id
	labels = i18n.messages[lang]['guide']
	html = await guide.render(lang, uid == config.OWNER_ID, labels, draft)
	message_id = ui.last_messages[uid] if draft else event.message_id
	request = functions.messages.EditMessageRequest(
		peer=await event.get_input_chat(), id=message_id,
		rich_message=types.InputRichMessageHTML(html, rtl=lang == 'ar', noautolink=True),
		reply_markup=bot.build_reply_markup(rows))
	try:
		await bot(request)
	except errors.MessageNotModifiedError:
		pass
	ui.last_messages[uid] = message_id


async def sections(event: Event, bot: Client, lang: str, group: str | None = None) -> None:
	uid = event.sender_id
	ui.set_state(uid, None)
	groups = guide.directory(lang, True)
	if group is None:
		title = i18n.text(uid, 'guide.manage')
		rows = [row(name, f'group:{lang}:{key}') for key, (name, _) in groups.items()]
		rows.append(back(uid, b'guide:manage'))
	else:
		title, slugs = groups[group]
		pages = guide.originals(lang)
		rows = [row(pages[slug][0], f'page:{lang}:{slug}') for slug in slugs]
		rows.append(back(uid, f'guide:sections:{lang}'.encode()))
	await ui.send_or_edit(event, bot, title, rows, parse_mode=None)


async def edit_page(event: Event, bot: Client, lang: str, slug: str, action: str) -> Any:
	uid = event.sender_id
	title, body = (await guide.pages(lang, True))[slug]
	cancel = back(uid, f'guide:group:{lang}:{guide.PARENT[slug]}'.encode())
	if action == 'page':
		ui.set_state(uid, None)
		rows = [row(i18n.text(uid, 'guide.' + key), f'{key}:{lang}:{slug}') for key in ('edit', 'restore')]
		return await ui.send_or_edit(event, bot, title + '\n\n' + body, [*rows, cancel], parse_mode=None)
	if action == 'restore':
		return await preview(event, bot, lang, slug, None)
	ui.set_state(uid, 'guide_edit', {'language': lang, 'slug': slug})
	text = i18n.text(uid, 'guide.prompt')
	if slug == 'transfer_warning':
		text += '\n' + i18n.text(uid, 'settings.warning_note')
	text += '\n\n' + body
	await ui.send_or_edit(event, bot, text, [back(uid, f'guide:page:{lang}:{slug}'.encode())], parse_mode=None)
	return None


async def preview(event: Event, bot: Client, lang: str, slug: str, body: str | None) -> Any:
	uid = event.sender_id
	token = secrets.token_hex(8)
	rows = [[ui.styled_button(i18n.text(uid, 'lists.save'), ('guide:save:' + token).encode(), bg_success=True)],
		row(i18n.text(uid, 'lists.cancel'), f'page:{lang}:{slug}')]
	try:
		await display(event, bot, lang, rows, draft=(slug, body))
	except (ValueError, errors.RPCError) as exc:
		key = 'guide.long' if isinstance(exc, ValueError) else 'guide.failure'
		cancel = back(uid, f'guide:page:{lang}:{slug}'.encode())
		return await ui.send_or_edit(event, bot, i18n.text(uid, key), [cancel])
	ui.set_state(uid, 'guide_preview', {'language': lang, 'slug': slug, 'body': body, 'token': token})
	return None


async def receive(event: Event, bot: Client) -> None:
	uid = event.sender_id
	if not event.is_private or uid != config.OWNER_ID or ui.get_state(uid) != 'guide_edit':
		return
	body = (event.raw_text or '').strip()
	if body.split(maxsplit=1)[:1] == ['/start']:
		return
	data = ui.get_data(uid)
	lang, slug = data['language'], data['slug']
	if not body or len(body.encode('utf-16-le')) > 6400 or len(body.splitlines()) > 60:
		key = 'guide.long' if body else 'errors.invalid_input'
		await ui.send_or_edit(event, bot, i18n.text(uid, key), [back(uid, f'guide:page:{lang}:{slug}'.encode())])
	else:
		await preview(event, bot, lang, slug, body)
	raise events.StopPropagation


async def manage(event: Event, bot: Client, parts: list[str]) -> Any:
	uid = event.sender_id
	action = parts[0]
	if parts == ['manage']:
		ui.set_state(uid, None)
		rows = [row(i18n.text(uid, 'settings.' + name), 'sections:' + lang)
			for name, lang in [('arabic', 'ar'), ('english', 'en')]]
		return await ui.send_or_edit(event, bot, i18n.text(uid, 'settings.choose'), [*rows, back(uid, b'advanced_menu')])
	if action == 'save':
		return await commit(event, bot, parts)
	if len(parts) < 2 or parts[1] not in ('ar', 'en'):
		return None
	lang = parts[1]
	if action == 'group' and len(parts) == 3 and parts[2] in guide.GROUPS:
		return await sections(event, bot, lang, parts[2])
	if action == 'sections':
		return await sections(event, bot, lang)
	if action in ('page', 'edit', 'restore') and len(parts) == 3 and parts[2] in guide.originals(lang):
		await edit_page(event, bot, lang, parts[2], action)
	return None


async def commit(event: Event, bot: Client, parts: list[str]) -> None:
	uid = event.sender_id
	data = ui.get_data(uid)
	if ui.get_state(uid) != 'guide_preview' or parts != ['save', data.get('token')]:
		return
	await guide.save(data['language'], data['slug'], data['body'])
	await sections(event, bot, data['language'], guide.PARENT[data['slug']])


async def handle(event: Event, bot: Client) -> None:
	uid = event.sender_id
	if not event.is_private:
		return
	await event.answer()
	if event.data == b'guide:open':
		ui.set_state(uid, None)
		try:
			await display(event, bot, i18n.language(uid), [back(uid, b'main_menu')])
		except errors.RPCError as exc:
			logging.warning('Guide unavailable: %s', type(exc).__name__)
			await ui.send_or_edit(event, bot, i18n.text(uid, 'guide.failure'), [back(uid, b'main_menu')])
	elif uid == config.OWNER_ID:
		await manage(event, bot, event.data.decode().split(':')[1:])


def register(bot: Client) -> None:
	bot.add_event_handler(lambda e: handle(e, bot), events.CallbackQuery(pattern=b'^guide:'))
	bot.add_event_handler(lambda e: receive(e, bot), events.NewMessage(func=lambda e: ui.get_state(e.sender_id) == 'guide_edit'))
