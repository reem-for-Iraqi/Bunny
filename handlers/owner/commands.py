from telethon import events, Button
from utils import localization as i18n
from utils.ui import send_or_edit, set_state, get_state, get_back_button
from database import models
import config
from managers.keywords import conflicts

async def commands_dashboard(event, client):
	user_id = event.sender_id
	if user_id != config.OWNER_ID:
		return
		
	set_state(user_id, None)
	cmds = await models.get_commands()
	
	try:
		text = i18n.text(user_id, 'owner.commands_title').format(
			start=cmds.get('start_keyword', 'start') if cmds else 'start',
			stop=cmds.get('stop_keyword', 'stop') if cmds else 'stop',
			repeat=cmds.get('repeat_keyword', 'repeat') if cmds else 'repeat',
			mute=cmds.get('mute_keyword', 'mute') if cmds else 'mute',
			unmute=cmds.get('unmute_keyword', 'unmute') if cmds else 'unmute',
			prefix=cmds.get('prefix_symbol', '_') if cmds else '_',
			suffix=cmds.get('suffix_symbol', '/') if cmds else '/'
		)
	except Exception:
		text = i18n.text(user_id, 'owner.commands_title')
	
	buttons = [
		[Button.inline(i18n.text(user_id, 'owner.cmd_btn_lists'), b'cmd_ask_lists')],
		[Button.inline(i18n.text(user_id, 'owner.cmd_btn_repeat'), b'cmd_ask_repeat')],
		[Button.inline(i18n.text(user_id, 'owner.cmd_btn_mute'), b'cmd_ask_mute')],
		[Button.inline(i18n.text(user_id, 'owner.cmd_btn_symbols'), b'cmd_ask_symbols')],
		[Button.inline(i18n.text(user_id, 'owner.cmd_btn_mention'), b'cmd_ask_mention')],
		[Button.inline(i18n.text(user_id, 'owner.cmd_btn_kickall'), b'cmd_ask_kickall')],
		[Button.inline(i18n.text(user_id, 'owner.cmd_btn_delete'), b'cmd_ask_delete')],
		[Button.inline(i18n.text(user_id, 'owner.cmd_btn_delrange'), b'cmd_ask_delrange')],
		[Button.inline(i18n.text(user_id, 'owner.cmd_btn_delme'), b'cmd_ask_delme')],
		[Button.inline(i18n.text(user_id, 'owner.cmd_btn_delexclude'), b'cmd_ask_delexclude')],
		get_back_button(i18n.text(user_id, 'lists.cancel'), b'main_menu')
	]
	
	await send_or_edit(event, client, text, buttons)

async def commands_ask(event, client):
	user_id = event.sender_id
	if user_id != config.OWNER_ID:
		return
		
	action = event.data.decode('utf-8').replace('cmd_ask_', '')
	set_state(user_id, f'cmds_edit_{action}')
	
	cmds = await models.get_commands()
	current = ""
	try:
		if action == 'lists':
			current = f"\n\n{i18n.text(user_id, 'owner.current')}:\n{cmds.get('start_keyword', 'start')}\n{cmds.get('stop_keyword', 'stop')}"
		elif action == 'repeat':
			current = f"\n\n{i18n.text(user_id, 'owner.current')}: {cmds.get('repeat_keyword', 'repeat')}"
		elif action == 'mute':
			current = f"\n\n{i18n.text(user_id, 'owner.current')}:\n{cmds.get('mute_keyword', 'mute')}\n{cmds.get('unmute_keyword', 'unmute')}"
		elif action == 'symbols':
			current = f"\n\n{i18n.text(user_id, 'owner.current')}:\n{cmds.get('prefix_symbol', '_')}\n{cmds.get('suffix_symbol', '/')}"
		elif action == 'mention':
			current = f"\n\n{i18n.text(user_id, 'owner.current')}: {cmds.get('mention_keyword', 'منشن')}"
		elif action == 'kickall':
			current = f"\n\n{i18n.text(user_id, 'owner.current')}: {cmds.get('kickall_keyword', 'kickall')}\n{cmds.get('kick_stop_keyword', 'stopkick')}"
		elif action == 'delete':
			current = f"\n\n{i18n.text(user_id, 'owner.current')}: {cmds.get('delete_keyword', 'delete')}"
		elif action == 'delrange':
			current = f"\n\n{i18n.text(user_id, 'owner.current')}:\n{cmds.get('delete_start_keyword') or 'delstart'}\n{cmds.get('delete_end_keyword') or 'delend'}"
		elif action == 'delme':
			current = f"\n\n{i18n.text(user_id, 'owner.current')}: {cmds.get('delete_me_keyword') or 'delme'}"
		elif action == 'delexclude':
			current = f"\n\n{i18n.text(user_id, 'owner.current')}: {cmds.get('delete_exclude_keyword') or 'delexclude'}"
	except Exception:
		current = ""
	
	msg_key = f'owner.ask_cmd_{action}'
	
	await send_or_edit(
		event, client,
		i18n.text(user_id, msg_key) + current,
		buttons=[get_back_button(i18n.text(user_id, 'lists.cancel'), b'owner_commands')]
	)

async def commands_process(event, client):
	user_id = event.sender_id
	state = get_state(user_id)
	if user_id != config.OWNER_ID or not state or not state.startswith('cmds_edit_'):
		return
		
	action = state.replace('cmds_edit_', '')
	text = event.message.text.strip().split('\n')
	await event.delete()
	
	kwargs = {}
	is_valid = False
	
	if action == 'lists' and len(text) >= 2:
		kwargs['start_keyword'] = text[0].strip()
		kwargs['stop_keyword'] = text[1].strip()
		is_valid = True
	elif action == 'repeat' and len(text) >= 1:
		kwargs['repeat_keyword'] = text[0].strip()
		is_valid = True
	elif action == 'mute' and len(text) >= 2:
		kwargs['mute_keyword'] = text[0].strip()
		kwargs['unmute_keyword'] = text[1].strip()
		is_valid = True
	elif action == 'symbols' and len(text) >= 2:
		kwargs['prefix_symbol'] = text[0].strip()
		kwargs['suffix_symbol'] = text[1].strip()
		is_valid = True
	elif action == 'mention' and len(text) >= 1:
		kwargs['mention_keyword'] = text[0].strip()
		is_valid = True
	elif action == 'kickall' and len(text) == 2:
		kwargs['kick_stop_keyword'] = text[1].strip()
		kwargs['kickall_keyword'] = text[0].strip()
		is_valid = True
	elif action == 'delete' and len(text) >= 1:
		kwargs['delete_keyword'] = text[0].strip()
		is_valid = True
	elif action == 'delrange' and len(text) >= 2:
		kwargs['delete_start_keyword'] = text[0].strip()
		kwargs['delete_end_keyword'] = text[1].strip()
		is_valid = True
	elif action == 'delme' and len(text) >= 1 and text[0].strip():
		kwargs['delete_me_keyword'] = text[0].strip()
		is_valid = True
	elif action == 'delexclude' and len(text) >= 1 and text[0].strip():
		kwargs['delete_exclude_keyword'] = text[0].strip()
		is_valid = True
		
	if is_valid and all(kwargs.values()):
		cmds = await models.get_commands()
		if conflicts({**cmds, **kwargs}):
			await send_or_edit(event, client, i18n.text(user_id, 'owner.conflict'), buttons=[get_back_button(i18n.text(user_id, 'settings.back'), b'owner_commands')])
			return
		await models.update_commands(**kwargs)
		set_state(user_id, None)
		
		msg = await event.client.send_message(user_id, i18n.text(user_id, 'owner.saved_success'))
		import asyncio
		await asyncio.sleep(1)
		await msg.delete()
		
		await commands_dashboard(event, client)
	else:
		await send_or_edit(
			event, client,
			i18n.text(user_id, 'errors.invalid_input') + "\n" + i18n.text(user_id, f'owner.ask_cmd_{action}'),
			buttons=[get_back_button(i18n.text(user_id, 'settings.back'), b'owner_commands')]
		)

def register_commands_handlers(bot):
	bot.add_event_handler(lambda e: commands_dashboard(e, bot), events.CallbackQuery(data=b'owner_commands'))
	bot.add_event_handler(lambda e: commands_ask(e, bot), events.CallbackQuery(pattern=b'cmd_ask_.*'))
	bot.add_event_handler(lambda e: commands_process(e, bot), events.NewMessage(func=lambda e: get_state(e.sender_id) and get_state(e.sender_id).startswith('cmds_edit_')))
