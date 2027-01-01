from typing import Any

from telethon import Button, events

import config
from database import models
from handlers.user import active_list, paging
from handlers.user.auth import pending
from handlers.user.lists import list_label
from managers import linking, notices, process_manager, session_manager
from utils import localization as i18n
from utils import ui
from utils.kinds import Client, Event, Settings
from utils.ui import contact_button, send_or_edit, set_state, styled_button


def inline(user_id: int, key: str, data: bytes, **style: Any) -> list[Any]:
	text = i18n.text(user_id, key)
	return [styled_button(text, data, **style) if style else Button.inline(text, data)]


async def list_row(user_id: int, settings: Settings) -> list[Any]:
	row = await active_list.chosen(user_id, settings)
	if not row:
		return inline(user_id, 'start.lists_btn', b'user_lists')
	text = i18n.text(user_id, 'start.lists_btn_active').replace('{list_name}', list_label(row))
	return [Button.inline(text, b'user_lists')]


async def session_rows(user_id: int, settings: Settings, linked: str | None) -> list[list[Any]]:
	if await pending(user_id):
		return [inline(user_id, 'start.recheck', b'user_logout')]
	if not linked:
		return [inline(user_id, 'start.session_btn', b'user_auth')]
	rows = [inline(user_id, 'start.logout_btn', b'user_logout', bg_danger=True)]
	if settings is None or settings['is_active']:
		rows.append(inline(user_id, 'start.toggle_off_btn', b'toggle_script', bg_danger=True))
	else:
		rows.append(inline(user_id, 'start.toggle_on_btn', b'toggle_script'))
	return rows


def owner_rows(user_id: int) -> list[list[Any]]:
	return [inline(user_id, 'start.manage_commands_btn', b'owner_commands'), inline(user_id, 'start.manage_members_btn', b'owner_members'),
		inline(user_id, 'advanced.title', b'advanced_menu')]


async def dashboard(user_id: int) -> list[list[Any]]:
	settings = await models.get_settings(user_id)
	owner = user_id == config.OWNER_ID
	linked = await models.get_session(user_id)
	rows = [inline(user_id, 'start.settings_btn', b'user_settings'), await list_row(user_id, settings)]
	rows += await session_rows(user_id, settings, linked)
	if owner:
		rows += owner_rows(user_id)
	if process_manager.has_processes(user_id):
		rows.append(inline(user_id, 'advanced.mine' if owner else 'start.stop_all_btn', b'stop_all_processes', bg_danger=True))
	rows.append(inline(user_id, 'mute.btn', b'mute_dashboard'))
	if linked:
		rows.append(inline(user_id, 'report.btn', b'report_start'))
	rows.append(inline(user_id, 'guide.title', b'guide:open', bg_primary=True))
	rows.append(inline(user_id, 'start.refresh_btn', b'refresh_dashboard'))
	return rows


async def start_handler(event: Event, client: Client) -> None:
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
	text = i18n.text(user_id, 'start.owner_dashboard' if user_id == config.OWNER_ID else 'start.user_dashboard')
	await send_or_edit(event, client, f'**{text}**', await dashboard(user_id), force_new=force_new)

async def stop_all_handler(event: Event, client: Client) -> None:
	user_id = event.sender_id
	await event.answer()
	await process_manager.stop(user_id)
	await start_handler(event, client)

async def toggle_script_handler(event: Event, client: Client) -> None:
	user_id = event.sender_id
	settings = await models.get_settings(user_id)
	session_str = await models.get_session(user_id)

	if not settings or not session_str or await pending(user_id):
		return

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

async def refresh_handler(event: Event, client: Client) -> None:
	await event.answer()
	await start_handler(event, client)

async def close_notif_handler(event: Event, client: Client) -> None:
	notices.forget(event.sender_id, getattr(event, 'message_id', None))
	await ui.discard(event, 'Notice')

def register_start_handler(bot: Client) -> None:
	bot.add_event_handler(lambda e: start_handler(e, bot), events.NewMessage(pattern=r'^/start(?:\s|$)'))
	bot.add_event_handler(lambda e: start_handler(e, bot), events.CallbackQuery(data=b'main_menu'))
	bot.add_event_handler(lambda e: stop_all_handler(e, bot), events.CallbackQuery(data=b'stop_all_processes'))
	bot.add_event_handler(lambda e: toggle_script_handler(e, bot), events.CallbackQuery(data=b'toggle_script'))
	bot.add_event_handler(lambda e: refresh_handler(e, bot), events.CallbackQuery(data=b'refresh_dashboard'))
	bot.add_event_handler(lambda e: close_notif_handler(e, bot), events.CallbackQuery(data=b'close_notif'))

