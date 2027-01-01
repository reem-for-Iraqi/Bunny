from utils.setup_env import numeric_id
import logging
import secrets
import time
from telethon import events, Button, types
from utils import localization as i18n
from utils.ui import send_or_edit, set_state, get_state, get_data, get_back_button, styled_button
from database import models
from handlers.user import paging
import config

async def members_dashboard(event, client):
	user_id = event.sender_id
	if user_id != config.OWNER_ID:
		return
		
	set_state(user_id, None)
	users = [u for u in await models.get_all_users() if str(u['user_id']) != str(config.OWNER_ID)]
	
	buttons = []
	resettable = set()
	from managers import permissions
	for i, u in enumerate(users, 1):
		name = u['username'] if u['username'] else str(u['user_id'])
		data = f"member_show_{u['user_id']}".encode('utf-8')
		# البند 24 وR03: العضو الممنوع فردياً يظهر بلون، والزر الملوّن وحده هو الذي يصفّر القيود.
		if any(key[0] == u['user_id'] for key in permissions.member_restricted):
			resettable.add(u['user_id'])
			buttons.append([styled_button(f"{i} - {name}", f"member_reset_{u['user_id']}".encode('utf-8'), bg_danger=True)])
		else:
			buttons.append([Button.inline(f"{i} - {name}", data)])
		
	after = [[Button.inline(i18n.text(user_id, 'owner.add_member_btn'), b'member_add')], get_back_button(i18n.text(user_id, 'settings.back'), b'main_menu')]
	set_state(user_id, 'members_dashboard', dict(resettable=resettable))
	text, buttons = paging.layout(user_id, 'members', i18n.text(user_id, 'start.manage_members_btn'), buttons, after=after)
	await send_or_edit(event, client, text, buttons)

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

async def lookup_target(client, target_user):
	# البند 51: البحث يبدأ بحساب البوت، وإن فشل ينتقل تلقائياً إلى جلسة المالك، وإن فشل الاثنان تُعرض رسالة تعذّرت الإضافة.
	from managers import session_manager
	# R15: البوت أولاً، ثم جلسة المالك المصرّح لها عند الحاجة، بلا تكرار العميل نفسه.
	owner_session = await session_manager.get_client(config.OWNER_ID) if config.OWNER_ID else None
	tried = []
	for candidate in (session_manager.bot_client, owner_session, client):
		if candidate is None or any(candidate is seen for seen in tried):
			continue
		tried.append(candidate)
		try:
			return await candidate.get_entity(target_user)
		except Exception:
			continue
	return None


async def member_error(event, client, key):
	uid = event.sender_id
	set_state(uid, None)
	await send_or_edit(event, client, i18n.text(uid, key), buttons=[get_back_button(i18n.text(uid, 'settings.back'), b'member_add')])


async def add_member(event, client, text):
	entity = await lookup_target(client, numeric_id(text) if text.lstrip('-').isdigit() else text)
	if entity is None:
		return await member_error(event, client, 'owner.lookup_error')
	if not isinstance(entity, types.User) or entity.bot or entity.deleted:
		return await members_dashboard(event, client)
	existing = await models.get_user(entity.id)
	if existing and existing['is_approved']:
		return await member_error(event, client, 'owner.member_exists')
	await models.add_user(entity.id, getattr(entity, 'first_name', '') or getattr(entity, 'username', str(entity.id)))
	from managers import session_manager
	await session_manager.start_session(entity.id)
	await members_dashboard(event, client)


async def add_member_process(event, client):
	user_id = event.sender_id
	if user_id != config.OWNER_ID or get_state(user_id) != 'member_add':
		return
	text = event.message.text.strip()
	await event.delete()
	try:
		await add_member(event, client, text)
	except Exception as exc:
		logging.warning('Member addition failed: %s', type(exc).__name__)
		await member_error(event, client, 'owner.lookup_error')

async def purge_member(target):
	from database import db
	from managers import notices, ownership, process_manager, session_manager
	await db.execute("UPDATE users SET is_paused = 1 WHERE user_id = ?", (target,))
	# البند 57: إزالة العضو تُلغي عمله المعلّق (طوابير الكتم وردودها) لهذا الحساب وحده.
	from handlers.user import mute_incoming
	await mute_incoming.unmuted(target)
	try:
		await session_manager.logout_client(target)
		# No stored session is also a valid state for a member who never linked.
		if await db.fetchone('SELECT 1 FROM sessions WHERE user_id=?', (target,)):
			return False
		if not await ownership.forget(target):
			return False
		await models.remove_user(target, require_signed_out=True)
		notices.drop(target)
	except Exception as exc:
		logging.warning('Member removal incomplete: %s', type(exc).__name__)
		return False
	process_manager.blocked.discard(target)
	return True

async def confirm_purge(event, client, target, token):
	uid = event.sender_id
	data = get_data(uid)
	if (get_state(uid) != 'member_purge' or not token or token != data.get('token')
			or target != data.get('target') or time.monotonic() >= data['expires']):
		return await event.answer(i18n.text(uid, 'owner.purge_expired'))
	set_state(uid, None)
	from managers import permissions
	await permissions.clear_member(target)
	async with client.gate(target):
		removed = await purge_member(target)
	if not removed:
		return await send_or_edit(event, client, i18n.text(uid, 'owner.purge_pending'),
			[get_back_button(i18n.text(uid, 'settings.return'), b'owner_members')])
	await members_dashboard(event, client)


async def member_permissions(event, client, target):
	# البند 22: تعديل صلاحيات العضو من صفحته، بأسماء البوت وترتيبها وترجماتها.
	uid = event.sender_id
	if uid != config.OWNER_ID:
		return
	from managers import permissions
	rows = []
	for feature in permissions.FEATURES:
		mark = '\u2717' if (target, feature) in permissions.member_restricted else '\u2713'
		label = f"{i18n.text(uid, 'permissions.' + feature)} {mark}"
		if feature in permissions.restricted:
			label += ' \u00b7 ' + i18n.text(uid, 'owner.perms_central')
		rows.append(Button.inline(label, f'member_perm_{target}_{feature}'.encode()))
	text, buttons = paging.layout(uid, f'perms-{target}', i18n.text(uid, 'owner.perms_title', target=target), rows,
		after=[get_back_button(i18n.text(uid, 'settings.back'), f'member_show_{target}'.encode())], width=2)
	await send_or_edit(event, client, text, buttons, parse_mode=None)


async def perm_action(event, client, target, tokens):
	# R17: تبديل صلاحية واحدة ثم إعادة عرض الصلاحيات.
	from managers import permissions
	feature = '_'.join(tokens)
	if feature in permissions.FEATURES:
		await permissions.set_member(target, feature)
	return await member_permissions(event, client, target)


async def reset_action(event, client, target):
	# البند 24 وR03: التصفير إجراء مقصود وحده، ويُعاد فيه فحص الهدف وحالة القيود الحالية.
	from managers import permissions
	from utils import ui
	uid = event.sender_id
	if get_state(uid) != 'members_dashboard' or target not in get_data(uid)['resettable']:
		return
	if getattr(event, 'message_id', None) != ui.last_messages.get(uid):
		return
	set_state(uid, None)
	if any(key[0] == target for key in permissions.member_restricted):
		await permissions.clear_member(target)
	return await members_dashboard(event, client)


def manageable(row, target):
	# R17: شرط واحد مقروء للهدف الصالح، بدل ثلاث شروط في مكان واحد.
	return bool(row and row['is_approved'] and target != config.OWNER_ID)


async def member_card(event, client, target, row):
	# R17: بطاقة العضو في دالة واحدة، فهي عرض لا يمسّ القيود.
	# R03: الرجوع والصفحة تصفّح فقط، ولا يمسّان القيود إطلاقاً.
	toggle = (i18n.text(event.sender_id, 'owner.resume'), 'resume') if row['is_paused'] else (i18n.text(event.sender_id, 'owner.pause'), 'pause')
	buttons = [
		[styled_button(i18n.text(event.sender_id, 'owner.remove'), f'member_remove_{target}'.encode(), bg_danger=True)],
		[styled_button(i18n.text(event.sender_id, 'owner.purge'), f'member_purge_{target}'.encode(), bg_danger=True)],
		[Button.inline(toggle[0], f'member_{toggle[1]}_{target}'.encode())],
		[Button.inline(i18n.text(event.sender_id, 'owner.perms_btn'), f'member_perms_{target}'.encode())],
		get_back_button(i18n.text(event.sender_id, 'settings.return'), b'owner_members')
	]
	return await send_or_edit(event, client, f"{row['username'] or ''} · {target}", buttons, parse_mode=None)


async def ask_purge(event, client, target):
	uid = event.sender_id
	token = secrets.token_hex(12)
	set_state(uid, 'member_purge', dict(target=target, token=token, expires=time.monotonic()+60))
	buttons = [[styled_button(i18n.text(uid, 'owner.confirm'), f'member_confirm_{target}_{token}'.encode(), bg_danger=True)],
		get_back_button(i18n.text(uid, 'settings.back'), f'member_show_{target}'.encode())]
	return await send_or_edit(event, client, i18n.text(uid, 'owner.question', target=target), buttons)


async def change_access(event, client, target, action):
	from database import db
	from managers import session_manager
	if action == 'resume':
		await db.execute("UPDATE users SET is_paused = 0 WHERE user_id = ?", (target,))
		await session_manager.start_session(target)
	elif action in ('pause', 'remove'):
		paused = int(action == 'pause')
		await db.execute("UPDATE users SET is_paused = ?, is_approved = ? WHERE user_id = ?", (paused, paused, target))
		await session_manager.stop_session(target)
	await members_dashboard(event, client)


async def member_action(event, client, target, action, tokens, row):
	set_state(event.sender_id, None)
	if action == 'perms':
		return await member_permissions(event, client, target)
	if action == 'perm':
		return await perm_action(event, client, target, tokens)
	if action == 'show':
		return await member_card(event, client, target, row)
	if action == 'purge':
		return await ask_purge(event, client, target)
	return await change_access(event, client, target, action)


async def member_manage(event, client):
	if event.sender_id != config.OWNER_ID:
		return
	_, action, number, *tokens = event.data.decode().split('_')
	target = int(number)
	row = await models.get_user(target)
	if not manageable(row, target):
		return await members_dashboard(event, client)
	# التأكيد والتصفير يقرآن حالة الشاشة، فلا تُمسح قبلهما.
	if action == 'confirm':
		return await confirm_purge(event, client, target, tokens[0] if tokens else None)
	if action == 'reset':
		return await reset_action(event, client, target)
	return await member_action(event, client, target, action, tokens, row)

def register_owner_handlers(bot):
	bot.add_event_handler(lambda e: members_dashboard(e, bot), events.CallbackQuery(data=b'owner_members'))
	bot.add_event_handler(lambda e: add_member_start(e, bot), events.CallbackQuery(data=b'member_add'))
	bot.add_event_handler(lambda e: member_manage(e, bot), events.CallbackQuery(pattern=b'^member_(?:(?:show|reset|perms|remove|pause|resume|purge)_[0-9]+|perm_[0-9]+_[a-z_]+|confirm_[0-9]+(?:_[0-9a-f]{24})?)$'))
	bot.add_event_handler(lambda e: add_member_process(e, bot), events.NewMessage(func=lambda e: get_state(e.sender_id) == 'member_add'))

