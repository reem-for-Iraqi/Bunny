import logging
import sqlite3
from collections import Counter
from typing import Any

from telethon import Button, events

import config
from database import models
from handlers.user import active_list, paging
from handlers.user.list_editor import create_list_process, create_list_start, list_back, save_list
from handlers.user.list_items import stored_items
from handlers.user.mute_incoming import clear_queues
from managers import list_notices, permissions, process_manager
from utils import localization as i18n
from utils.kinds import Client, Event, Row
from utils.ui import get_back_button, get_state, send_or_edit, set_state


def can_edit(row: sqlite3.Row | None, user_id: int) -> bool:
	return bool(row and row['user_id'] == user_id and (not row['is_ready'] or user_id == config.OWNER_ID))

def list_label(row: Row) -> str:
	return f"#{row['list_id']} · {row['name']}"


async def lists_dashboard(event: Event, client: Client) -> None:
	user_id = event.sender_id
	paging.reset(user_id)
	set_state(user_id, None)

	settings = await models.get_settings(user_id)
	row = await active_list.chosen(user_id, settings)
	title_text = i18n.text(user_id, 'lists.title')
	if row:
		title_text = i18n.text(user_id, 'lists.title_active').replace('{list_name}', list_label(row))
	elif settings and settings['active_list_id']:
		# البند 9: القائمة النشطة غير موجودة — يُفرَّغ الحقل وحده ويبقى الاختيار للعضو.
		await models.update_settings(user_id, active_list_id=None)
		logging.info('Active list cleared on screen: %s', settings['active_list_id'])

	buttons = [
		[Button.inline(i18n.text(user_id, 'lists.choose_ready'), b'lists_ready')],
		[Button.inline(i18n.text(user_id, 'lists.custom_lists'), b'lists_custom')],
		get_back_button(i18n.text(user_id, 'lists.back'), b'main_menu')
	]
	await send_or_edit(event, client, title_text, buttons, parse_mode=None)

def list_buttons(user_id: int, rows: list[Any], action: str) -> list[list[Any]]:
	names = Counter(row['name'] for row in rows)
	buttons = []
	for row in sorted(rows, key=lambda row: row['list_id'], reverse=True):
		name = row['name']
		if names[name] > 1:
			try:
				count: int | str = len(stored_items(row['content']))
			except (ValueError, TypeError):
				count = '?'
			total = i18n.text(user_id, 'lists.count', count=count)
			name = f"{list_label(row)} · {total}"
		buttons.append([Button.inline(name, f"{action}_{row['list_id']}".encode())])
	return buttons


async def view_ready_lists(event: Event, client: Client) -> None:
	user_id = event.sender_id
	set_state(user_id, None)
	rows = await models.get_lists(user_id, include_ready=True)
	owner = user_id == config.OWNER_ID
	before = [[Button.inline(i18n.text(user_id, 'lists.create_ready'), b'lists_create_ready')]] if owner else []
	text, buttons = paging.layout(user_id, 'ready', i18n.text(user_id, 'lists.choose_ready'),
		list_buttons(user_id, rows, 'list_manage' if owner else 'list_select'), before,
		[get_back_button(i18n.text(user_id, 'settings.back'), b'user_lists')])
	await send_or_edit(event, client, text, buttons)


async def view_custom_lists(event: Event, client: Client) -> None:
	user_id = event.sender_id
	set_state(user_id, None)
	rows = await models.get_lists(user_id, include_ready=False)
	text, buttons = paging.layout(user_id, 'custom', i18n.text(user_id, 'lists.custom_lists'), list_buttons(user_id, rows, 'list_manage'),
		[[Button.inline(i18n.text(user_id, 'lists.create'), b'lists_custom_create')]],
		[get_back_button(i18n.text(user_id, 'settings.back'), b'user_lists')])
	await send_or_edit(event, client, text, buttons)


async def pressed_list(event: Event) -> tuple[int, Row, bool]:
	list_id = int(event.data.decode('utf-8').split('_')[2])
	row = await models.get_list(list_id, event.sender_id)
	return list_id, row, can_edit(row, event.sender_id)


async def manage_list(event: Event, client: Client) -> None:
	user_id = event.sender_id
	list_id, list_data, editable = await pressed_list(event)
	if not editable:
		return
	set_state(user_id, None)
	is_ready = list_data['is_ready']
	back_action = b'lists_ready' if is_ready else b'lists_custom'

	buttons = [
		[Button.inline(i18n.text(user_id, 'lists.set_active'), f"list_select_{list_id}".encode())],
		[Button.inline(i18n.text(user_id, 'lists.add_items'), f"list_append_{list_id}".encode())],
		[Button.inline(i18n.text(user_id, 'lists.items'), f"list_items_{list_id}".encode())],
		[Button.inline(i18n.text(user_id, 'lists.delete'), f"list_delete_{list_id}".encode())],
		get_back_button(i18n.text(user_id, 'settings.back'), back_action)
	]
	title = i18n.text(user_id, 'lists.title') + '\n' + list_label(list_data)
	await send_or_edit(event, client, title, buttons, parse_mode=None)

async def append_to_list_start(event: Event, client: Client) -> None:
	user_id = event.sender_id
	list_id, list_data, editable = await pressed_list(event)
	if not editable:
		return

	try:
		items = stored_items(list_data['content']) if list_data['content'] else []
	except ValueError:
		return

	is_ready = list_data['is_ready']

	data = {
		'name': list_data['name'],
		'items': items,
		'is_ready': is_ready,
		'is_append': True,
		'list_id': list_id
	}
	set_state(user_id, 'list_ask_content', data)

	back_action = list_back(data)
	msg = f"{i18n.text(user_id, 'lists.ask_content')}\n\n{i18n.text(user_id, 'lists.count', count=len(items))}"

	await send_or_edit(
		event, client,
		msg,
		buttons=[get_back_button(i18n.text(user_id, 'lists.cancel'), back_action)]
	)

async def select_list(event: Event, client: Client) -> Any:
	user_id = event.sender_id
	list_id = int(event.data.decode().split('_')[2])
	row = await models.get_list(list_id, user_id)
	if not row:
		return await lists_dashboard(event, client)
	if row['is_ready'] and not await permissions.require(user_id, 'ready'):
		return await event.answer()
	settings = await models.get_settings(user_id)
	if settings['active_list_id'] != list_id:
		await models.update_settings(user_id, active_list_id=list_id)
		if settings['active_list_id']:
			await clear_queues(user_id, settings['active_list_id'])
	await lists_dashboard(event, client)
	return None

async def delete_list(event: Event, client: Client) -> None:
	user_id = event.sender_id
	list_id = int(event.data.decode().split('_')[2])
	row = await models.get_list(list_id, user_id)
	if not can_edit(row, user_id):
		return
	from handlers.user.list_contents import clear_preview
	await clear_preview(client, user_id)
	name, notify = await models.remove_list(list_id, user_id, with_name=True)
	list_notices.start(name, notify)
	await clear_queues(list_id=list_id)
	for uid, tasks in list(process_manager.active_processes.items()):
		for chat_id, task in list(tasks.items()):
			if getattr(task, 'list_id', None) == list_id:
				await process_manager.stop(uid, chat_id)
	if row['is_ready']:
		await view_ready_lists(event, client)
	else:
		await view_custom_lists(event, client)

def register_lists_handlers(bot: Client) -> None:
	bot.add_event_handler(lambda e: lists_dashboard(e, bot), events.CallbackQuery(data=b'user_lists'))
	bot.add_event_handler(lambda e: view_ready_lists(e, bot), events.CallbackQuery(data=b'lists_ready'))
	bot.add_event_handler(lambda e: view_custom_lists(e, bot), events.CallbackQuery(data=b'lists_custom'))
	bot.add_event_handler(lambda e: create_list_start(e, bot), events.CallbackQuery(pattern=b'lists_create_ready|lists_custom_create'))
	bot.add_event_handler(lambda e: save_list(e, bot), events.CallbackQuery(pattern=b'^list_save(?:_|$)'))
	bot.add_event_handler(lambda e: manage_list(e, bot), events.CallbackQuery(pattern=b'list_manage_.*'))
	bot.add_event_handler(lambda e: append_to_list_start(e, bot), events.CallbackQuery(pattern=b'list_append_.*'))
	bot.add_event_handler(lambda e: select_list(e, bot), events.CallbackQuery(pattern=b'list_select_.*'))
	bot.add_event_handler(lambda e: delete_list(e, bot), events.CallbackQuery(pattern=b'list_delete_.*'))
	bot.add_event_handler(lambda e: create_list_process(e, bot), events.NewMessage(func=lambda e: get_state(e.sender_id) and get_state(e.sender_id).startswith('list_ask_')))

