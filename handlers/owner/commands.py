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

async def commands_dashboard(event: Event, client: Client) -> None:
	user_id = event.sender_id
	if user_id != config.OWNER_ID:
		return

	set_state(user_id, None)
	text = i18n.text(user_id, 'owner.commands_title')
	buttons = [[Button.inline(i18n.text(user_id, 'owner.cmd_btn_' + name),
		('cmd_ask_' + name).encode())] for name in COMMANDS]
	buttons.append(get_back_button(i18n.text(user_id, 'lists.cancel'), b'main_menu'))
	await send_or_edit(event, client, text, buttons)

async def commands_ask(event: Event, client: Client) -> None:
	user_id = event.sender_id
	if user_id != config.OWNER_ID:
		return

	action = event.data.decode().removeprefix('cmd_ask_')
	if action not in COMMANDS:
		return
	set_state(user_id, f'cmds_edit_{action}')
	cmds = await models.get_commands() or {}
	fields = COMMANDS[action]
	separator = '\n' if len(fields) > 1 and action != 'kickall' else ' '
	current = "\n\n" + i18n.text(user_id, 'owner.current') + ':' + separator
	current += '\n'.join(cmds.get(field) or '' for field in fields)
	msg_key = f'owner.ask_cmd_{action}'

	await send_or_edit(
		event, client,
		i18n.text(user_id, msg_key) + current,
		buttons=[get_back_button(i18n.text(user_id, 'lists.cancel'), b'owner_commands')]
	)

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
		kwargs = dict(zip(fields, lines, strict=True))
		cmds = await models.get_commands()
		if conflicts({**cmds, **kwargs}):
			await send_or_edit(event, client, i18n.text(user_id, 'owner.conflict'), buttons=[get_back_button(i18n.text(user_id, 'settings.back'), b'owner_commands')])
			return
		await models.update_commands(**kwargs)
		set_state(user_id, None)
		if overlap({**cmds, **kwargs}):
			await send_or_edit(event, client, i18n.text(user_id, 'owner.overlap'), buttons=[get_back_button(i18n.text(user_id, 'settings.back'), b'owner_commands')])
			return

		await commands_dashboard(event, client)
	else:
		await send_or_edit(
			event, client,
			i18n.text(user_id, 'errors.invalid_input') + "\n" + i18n.text(user_id, f'owner.ask_cmd_{action}'),
			buttons=[get_back_button(i18n.text(user_id, 'settings.back'), b'owner_commands')]
		)

def register_commands_handlers(bot: Client) -> None:
	bot.add_event_handler(lambda e: commands_dashboard(e, bot), events.CallbackQuery(data=b'owner_commands'))
	bot.add_event_handler(lambda e: commands_ask(e, bot), events.CallbackQuery(pattern=b'cmd_ask_.*'))
	bot.add_event_handler(lambda e: commands_process(e, bot), events.NewMessage(func=lambda e: get_state(e.sender_id) and get_state(e.sender_id).startswith('cmds_edit_')))
