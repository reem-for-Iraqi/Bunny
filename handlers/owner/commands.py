from typing import Any

from telethon import Button, events

import config
from database import models
from managers.keywords import conflicts, overlap
from utils import localization as i18n
from utils.kinds import Client, Event
from utils.ui import get_back_button, get_state, send_or_edit, set_state

COMMANDS = {
	'lists': ('start_keyword', 'stop_keyword'),
	'repeat': ('repeat_keyword',),
	'mute': ('mute_keyword', 'unmute_keyword'),
	'symbols': ('prefix_symbol', 'suffix_symbol'),
	'mention': ('mention_keyword',),
	'kickall': ('kickall_keyword', 'kick_stop_keyword'),
	'delete': ('delete_keyword',),
	'deluser': ('delete_user_keyword',),
	'delrange': ('delete_start_keyword', 'delete_end_keyword'),
	'delme': ('delete_me_keyword',),
	'delexclude': ('delete_exclude_keyword',),
}

# أوامر الحذف في واجهة مستقلة يفتحها زر واحد.
DELETES = ('delete', 'deluser', 'delrange', 'delme', 'delexclude')
HOME, DELETE_SCREEN = b'owner_commands', b'cmd_deletes'


def screen(action: str) -> bytes:
	return DELETE_SCREEN if action in DELETES else HOME


def back(user_id: int, key: str, action: str) -> list[list[Any]]:
	return [get_back_button(i18n.text(user_id, key), screen(action))]


def described(user_id: int, action: str, cmds: dict[str, Any]) -> str:
	"""كل أمر باسمه، فلا يلتبس البدء بالإيقاف."""
	fields = COMMANDS[action]
	if len(fields) == 1:
		return f"{i18n.text(user_id, 'owner.cmd_btn_' + action)}: {cmds.get(fields[0]) or ''}"
	return '\n'.join(f"{i18n.text(user_id, 'owner.field_' + field)}: {cmds.get(field) or ''}" for field in fields)


async def show(event: Event, client: Client, data: bytes, saved: str = '') -> None:
	user_id = event.sender_id
	if user_id != config.OWNER_ID:
		return
	set_state(user_id, None)
	inside = data == DELETE_SCREEN
	buttons = [[Button.inline(i18n.text(user_id, 'owner.cmd_btn_' + name), ('cmd_ask_' + name).encode())]
		for name in COMMANDS if (name in DELETES) == inside]
	if inside:
		buttons.append(get_back_button(i18n.text(user_id, 'settings.back'), HOME))
	else:
		buttons.append([Button.inline(i18n.text(user_id, 'owner.cmd_btn_deletes'), DELETE_SCREEN)])
		buttons.append(get_back_button(i18n.text(user_id, 'lists.cancel'), b'main_menu'))
	title = i18n.text(user_id, 'owner.deletes_title' if inside else 'owner.commands_title')
	await send_or_edit(event, client, saved + title, buttons, parse_mode=None)


async def commands_dashboard(event: Event, client: Client) -> None:
	await show(event, client, HOME)


async def deletes_dashboard(event: Event, client: Client) -> None:
	await show(event, client, DELETE_SCREEN)


async def commands_ask(event: Event, client: Client) -> None:
	user_id = event.sender_id
	if user_id != config.OWNER_ID:
		return

	action = event.data.decode().removeprefix('cmd_ask_')
	if action not in COMMANDS:
		return
	set_state(user_id, f'cmds_edit_{action}')
	cmds = await models.get_commands() or {}
	text = f"{i18n.text(user_id, f'owner.ask_cmd_{action}')}\n\n{i18n.text(user_id, 'owner.current')}:\n{described(user_id, action, cmds)}"
	await send_or_edit(event, client, text, buttons=back(user_id, 'lists.cancel', action), parse_mode=None)


async def commands_process(event: Event, client: Client) -> None:
	user_id = event.sender_id
	state = get_state(user_id)
	if user_id != config.OWNER_ID or not state or not state.startswith('cmds_edit_'):
		return

	action = state.removeprefix('cmds_edit_')
	if action not in COMMANDS or getattr(event.message, 'fwd_from', None):
		return
	lines = [line.strip() for line in (event.message.text or '').strip().splitlines()]
	await event.delete()
	fields = COMMANDS[action]
	if len(lines) == len(fields) and all(lines):
		await save(event, client, action, dict(zip(fields, lines, strict=True)))
	else:
		text = i18n.text(user_id, 'errors.invalid_input') + "\n" + i18n.text(user_id, f'owner.ask_cmd_{action}')
		await send_or_edit(event, client, text, buttons=back(user_id, 'settings.back', action))


async def save(event: Event, client: Client, action: str, values: dict[str, str]) -> None:
	user_id = event.sender_id
	cmds = {**await models.get_commands(), **values}
	if conflicts(cmds):
		await send_or_edit(event, client, i18n.text(user_id, 'owner.conflict'), buttons=back(user_id, 'settings.back', action))
		return
	await models.update_commands(**values)
	set_state(user_id, None)
	saved = f"{i18n.text(user_id, 'owner.saved')}\n{described(user_id, action, cmds)}\n\n"
	if overlap(cmds):
		await send_or_edit(event, client, saved + i18n.text(user_id, 'owner.overlap'), buttons=back(user_id, 'settings.back', action), parse_mode=None)
		return
	await show(event, client, screen(action), saved)


def register_commands_handlers(bot: Client) -> None:
	bot.add_event_handler(lambda e: commands_dashboard(e, bot), events.CallbackQuery(data=HOME))
	bot.add_event_handler(lambda e: deletes_dashboard(e, bot), events.CallbackQuery(data=DELETE_SCREEN))
	bot.add_event_handler(lambda e: commands_ask(e, bot), events.CallbackQuery(pattern=b'cmd_ask_.*'))
	bot.add_event_handler(lambda e: commands_process(e, bot), events.NewMessage(func=lambda e: get_state(e.sender_id) and get_state(e.sender_id).startswith('cmds_edit_')))
