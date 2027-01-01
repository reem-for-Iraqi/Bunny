from typing import Any

from telethon import Button, events

from database import models
from handlers.user import paging
from handlers.user.sending_task import MAX_INTERVAL, MIN_INTERVAL
from managers import keep_online, permissions
from utils import localization as i18n
from utils.kinds import Client, Event, Settings
from utils.ui import get_back_button, get_state, send_or_edit, set_state


async def settings_dashboard(event: Event, client: Client) -> None:
	user_id = event.sender_id
	settings = await models.get_settings(user_id)
	set_state(user_id, None)
	paging.reset(user_id)

	random_text = i18n.text(user_id, 'settings.random_on') if settings['random_send'] else i18n.text(user_id, 'settings.random_off')
	status_text = i18n.text(user_id, 'settings.status_continuous') if settings['reply_status'] == 'continuous' else i18n.text(user_id, 'settings.status_interaction')
	repeat = permissions.allowed(user_id, 'repeat_list') and settings.get('repeat_list', 0)
	repeat_text = i18n.text(user_id, 'settings.enabled' if repeat else 'settings.disabled')
	mute_reply_val = settings['mute_reply'] if 'mute_reply' in settings.keys() else 0
	mute_reply_text = i18n.text(user_id, 'settings.mute_reply_on') if mute_reply_val else i18n.text(user_id, 'settings.mute_reply_off')

	from handlers.user.block_transfer import get_block_transfer_status
	block_transfer_status = get_block_transfer_status(settings, user_id)

	buttons = [
		[Button.inline(i18n.text(user_id, 'settings.language'), b'language_menu')],
		[Button.inline(f"{i18n.text(user_id, 'settings.interval').rstrip(':')}: {settings['interval_ms']}ms", b'settings_interval')],
		[Button.inline(f"{i18n.text(user_id, 'settings.random')}: {random_text}", b'settings_random')],
		[Button.inline(f"{i18n.text(user_id, 'permissions.repeat_list')}: {repeat_text}", b'settings_repeat_list')],
		[Button.inline(f"{i18n.text(user_id, 'settings.reply_status')}: {status_text}", b'settings_status')],
		[Button.inline(f"{i18n.text(user_id, 'settings.mute_reply')}: {mute_reply_text}", b'settings_mute_reply')],
	]

	if await models.get_session(user_id):
		buttons.append([Button.inline(i18n.text(user_id, 'monitor.title'), b'monitor_dashboard')])

	buttons.append([Button.inline(f"{i18n.text(user_id, 'block_transfer.title')}: {block_transfer_status}", b'settings_block_transfer')])
	buttons.append([Button.inline(i18n.text(user_id, 'settings.warnings'), b'settings_warnings')])

	keep_online_val = settings['keep_online'] if 'keep_online' in settings.keys() else 0
	keep_online_text = i18n.text(user_id, 'settings.keep_online_on') if keep_online_val else i18n.text(user_id, 'settings.keep_online_off')
	buttons.append([Button.inline(f"{i18n.text(user_id, 'settings.keep_online')}: {keep_online_text}", b'settings_keep_online')])

	buttons.append(get_back_button(i18n.text(user_id, 'settings.back'), b'main_menu'))

	text = f"{i18n.text(user_id, 'settings.title')}\n" + i18n.text(user_id, 'settings.risk')
	await send_or_edit(event, client, text, buttons)

async def warnings(event: Event, client: Client) -> None:
	uid = event.sender_id
	rows = [get_back_button(i18n.text(uid, 'settings.back'), b'user_settings')]
	text = i18n.text(uid, 'settings.warning') + '\n\n' + i18n.text(uid, 'settings.warning_note')
	await send_or_edit(event, client, text, rows)

async def toggle_list_repeat(event: Event, client: Client, settings: Settings) -> Any:
	uid = event.sender_id
	if not await permissions.require(uid, 'repeat_list'):
		return await event.answer()
	await models.update_settings(uid, repeat_list=not settings.get('repeat_list', 0))
	await settings_dashboard(event, client)
	return None


async def settings_toggle(event: Event, client: Client) -> Any:
	user_id = event.sender_id
	data = event.data
	settings = await models.get_settings(user_id)

	if data == b'settings_repeat_list':
		return await toggle_list_repeat(event, client, settings)
	if data == b'settings_random':
		await models.update_settings(user_id, random_send=not settings['random_send'])
		await settings_dashboard(event, client)
	elif data == b'settings_status':
		new_status = 'interaction' if settings['reply_status'] == 'continuous' else 'continuous'
		mode = 'interaction' if new_status == 'interaction' else 'send'
		if not await permissions.require(user_id, mode):
			return await event.answer()
		await models.update_settings(user_id, reply_status=new_status)
		await settings_dashboard(event, client)
	elif data == b'settings_mute_reply':
		mute_reply_val = settings['mute_reply'] if 'mute_reply' in settings.keys() else 0
		from handlers.user.mute_incoming import clear_queues
		await models.update_settings(user_id, mute_reply=not mute_reply_val)
		await clear_queues(user_id)
		await settings_dashboard(event, client)
	elif data == b'settings_keep_online':
		keep_online_val = settings['keep_online'] if 'keep_online' in settings.keys() else 0
		new_val = not keep_online_val
		await models.update_settings(user_id, keep_online=1 if new_val else 0)
		if new_val:
			from managers import session_manager
			if await session_manager.get_client(user_id):
				keep_online.start(user_id)
			elif settings['is_active']:
				await session_manager.start_session(user_id)
		else:
			await keep_online.stop(user_id)
		await settings_dashboard(event, client)
	return None

async def ask_interval(event: Event, client: Client) -> None:
	user_id = event.sender_id
	set_state(user_id, 'settings_interval')
	await send_or_edit(
		event, client,
		i18n.text(user_id, 'settings.interval_prompt'),
		buttons=[get_back_button(i18n.text(user_id, 'settings.back'), b'user_settings')]
	)

async def set_interval(event: Event, client: Client) -> None:
	user_id = event.sender_id
	if get_state(user_id) != 'settings_interval':
		return

	text = event.message.text.strip()
	await event.delete()

	if text.isdecimal() and len(text) <= 19 and MIN_INTERVAL <= int(text) <= MAX_INTERVAL:
		await models.update_settings(user_id, interval_ms=int(text))
		await settings_dashboard(event, client)
	else:
		await send_or_edit(
			event, client,
			i18n.text(user_id, 'settings.interval_range' if text.lstrip('+-').isdecimal() else 'errors.invalid_input'),
			buttons=[get_back_button(i18n.text(user_id, 'settings.back'), b'user_settings')]
		)

async def select_language(event: Event, client: Client) -> Any:
	user_id = event.sender_id
	set_state(user_id, None)
	if event.data == b'language_menu':
		buttons = [
			[Button.inline(i18n.text(user_id, 'settings.arabic'), b'language_ar'), Button.inline(i18n.text(user_id, 'settings.english'), b'language_en')],
			get_back_button(i18n.text(user_id, 'settings.back'), b'user_settings')
		]
		return await send_or_edit(event, client, i18n.text(user_id, 'settings.choose'), buttons)
	if event.data not in (b'language_ar', b'language_en'):
		return None
	value = event.data[-2:].decode()
	await models.update_settings(user_id, language=value)
	i18n.remember(user_id, value)
	await settings_dashboard(event, client)
	return None

def register_settings_handlers(bot: Client) -> None:
	bot.add_event_handler(lambda e: warnings(e, bot), events.CallbackQuery(data=b'settings_warnings'))
	bot.add_event_handler(lambda e: select_language(e, bot), events.CallbackQuery(pattern=br'language_(menu|ar|en)$'))
	bot.add_event_handler(lambda e: settings_dashboard(e, bot), events.CallbackQuery(data=b'user_settings'))
	bot.add_event_handler(lambda e: settings_toggle(e, bot), events.CallbackQuery(pattern=b'settings_(random|status|repeat_list|mute_reply|keep_online)$'))
	bot.add_event_handler(lambda e: ask_interval(e, bot), events.CallbackQuery(data=b'settings_interval'))
	bot.add_event_handler(lambda e: set_interval(e, bot), events.NewMessage(func=lambda e: get_state(e.sender_id) == 'settings_interval'))

