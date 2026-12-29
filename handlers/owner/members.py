from utils.setup_env import numeric_id
import logging
from telethon import events, Button, types
from utils import localization as i18n
from utils.ui import send_or_edit, set_state, get_state, get_back_button, styled_button
from database import models
import config

async def members_dashboard(event, client):
	user_id = event.sender_id
	if user_id != config.OWNER_ID:
		return
		
	set_state(user_id, None)
	users = [u for u in await models.get_all_users() if str(u['user_id']) != str(config.OWNER_ID)]
	
	buttons = []
	for i, u in enumerate(users, 1):
		name = u['username'] if u['username'] else str(u['user_id'])
		buttons.append([Button.inline(f"{i} - {name}", f"member_show_{u['user_id']}".encode('utf-8'))])
		
	buttons.append([Button.inline(i18n.text(user_id, 'owner.add_member_btn'), b'member_add')])
	buttons.append(get_back_button(i18n.text(user_id, 'settings.back'), b'main_menu'))
	
	await send_or_edit(event, client, f"**{i18n.text(user_id, 'start.manage_members_btn')}**", buttons)

async def add_member_start(event, client):
	user_id = event.sender_id
	if user_id != config.OWNER_ID:
		return
		
	set_state(user_id, 'member_add')
	await send_or_edit(
		event, client,
		i18n.text(user_id, 'owner.ask_member'),
		buttons=[get_back_button(i18n.text(user_id, 'lists.cancel'), b'owner_members')]
	)

async def add_member_process(event, client):
	user_id = event.sender_id
	if user_id != config.OWNER_ID or get_state(user_id) != 'member_add':
		return
		
	text = event.message.text.strip()
	await event.delete()
	
	try:
		if text.lstrip('-').isdigit():
			target_user = numeric_id(text)
		else:
			target_user = text
			
		entity = await client.get_entity(target_user)

		if not isinstance(entity, types.User) or entity.bot or entity.deleted:
			return await members_dashboard(event, client)
		existing_user = await models.get_user(entity.id)
		if existing_user and existing_user['is_approved']:
			await send_or_edit(
				event, client,
				i18n.text(user_id, 'owner.member_exists'),
				buttons=[
					get_back_button(i18n.text(user_id, 'start.manage_members_btn'), b'owner_members'),
					get_back_button(i18n.text(user_id, 'settings.back'), b'main_menu')
				]
			)
			set_state(user_id, None)
			return

		name_to_save = getattr(entity, 'first_name', '')
		if not name_to_save:
			name_to_save = getattr(entity, 'username', str(entity.id))
			
		await models.add_user(entity.id, name_to_save)
		from managers import session_manager
		await session_manager.start_session(entity.id)

		await members_dashboard(event, client)
	except Exception:
		await send_or_edit(
			event, client,
			i18n.text(user_id, 'owner.lookup_error'),
			buttons=[get_back_button(i18n.text(user_id, 'settings.back'), b'owner_members')]
		)

async def purge_member(target):
	from database import db
	from managers import process_manager, session_manager
	await db.execute("UPDATE users SET is_paused = 1 WHERE user_id = ?", (target,))
	try:
		await session_manager.logout_client(target)
		# No stored session is also a valid state for a member who never linked.
		if await db.fetchone('SELECT 1 FROM sessions WHERE user_id=?', (target,)):
			return False
		await models.remove_user(target, require_signed_out=True)
	except Exception as exc:
		logging.warning('Member removal incomplete: %s', type(exc).__name__)
		return False
	process_manager.blocked.discard(target)
	return True

async def member_manage(event, client):
	if event.sender_id != config.OWNER_ID:
		return
	_, action, number = event.data.decode().split('_')
	target = int(number)
	row = await models.get_user(target)
	if not row or not row['is_approved'] or target == config.OWNER_ID:
		return await members_dashboard(event, client)

	from database import db
	from managers import session_manager
	if action == 'show':
		toggle = (i18n.text(event.sender_id, 'owner.resume'), 'resume') if row['is_paused'] else (i18n.text(event.sender_id, 'owner.pause'), 'pause')
		buttons = [
			[styled_button(i18n.text(event.sender_id, 'owner.remove'), f'member_remove_{target}'.encode(), bg_danger=True)],
			[styled_button(i18n.text(event.sender_id, 'owner.purge'), f'member_purge_{target}'.encode(), bg_danger=True)],
			[Button.inline(toggle[0], f'member_{toggle[1]}_{target}'.encode())],
			get_back_button(i18n.text(event.sender_id, 'settings.return'), b'owner_members')
		]
		return await send_or_edit(event, client, f"{row['username'] or ''} · {target}", buttons)
	if action == 'purge':
		buttons = [[styled_button(i18n.text(event.sender_id, 'owner.confirm'), f'member_confirm_{target}'.encode(), bg_danger=True)], get_back_button(i18n.text(event.sender_id, 'settings.return'), b'owner_members')]
		return await send_or_edit(event, client, i18n.text(event.sender_id, 'owner.question', target=target), buttons)
	if action == 'resume':
		await db.execute("UPDATE users SET is_paused = 0 WHERE user_id = ?", (target,))
		await session_manager.start_session(target)
	elif action == 'confirm':
		async with client.gate(target):
			removed = await purge_member(target)
		if not removed:
			return await send_or_edit(event, client, i18n.text(event.sender_id, 'owner.purge_pending'),
				[get_back_button(i18n.text(event.sender_id, 'settings.return'), b'owner_members')])
	elif action in ('pause', 'remove'):
		paused = int(action == 'pause')
		await db.execute("UPDATE users SET is_paused = ?, is_approved = ? WHERE user_id = ?", (paused, paused, target))
		await session_manager.stop_session(target)
	await members_dashboard(event, client)

def register_owner_handlers(bot):
	bot.add_event_handler(lambda e: members_dashboard(e, bot), events.CallbackQuery(data=b'owner_members'))
	bot.add_event_handler(lambda e: add_member_start(e, bot), events.CallbackQuery(data=b'member_add'))
	bot.add_event_handler(lambda e: member_manage(e, bot), events.CallbackQuery(pattern=b'member_(show|remove|pause|resume|purge|confirm)_[0-9]+$'))
	bot.add_event_handler(lambda e: add_member_process(e, bot), events.NewMessage(func=lambda e: get_state(e.sender_id) == 'member_add'))

