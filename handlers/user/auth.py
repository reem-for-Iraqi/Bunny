import asyncio
import logging
import re
import sqlite3
from typing import Any

from telethon import errors, events

from database import db, models
from managers import linking, session_link, session_manager
from utils import localization as i18n
from utils.kinds import Client, Event
from utils.ui import discard, get_back_button, get_state, send_notification, send_or_edit, set_state

states = ('auth_phone', 'auth_code', 'auth_password')
ERASE_DELAYS = (1, 2, 4)
erasing: set[Any] = set()

async def screen(event: Event, client: Client, text: str, back: str = 'lists.cancel') -> None:
	await send_or_edit(
		event, client, text,
		buttons=[get_back_button(i18n.text(event.sender_id, back), b'main_menu')],
		parse_mode=None
	)

async def linked(user_id: int) -> sqlite3.Row | None:
	return await db.fetchone("SELECT 1 FROM sessions WHERE user_id = ?", (user_id,))

async def finish(event: Event, client: Client, text: str) -> None:
	set_state(event.sender_id, None)
	await linking.cancel(event.sender_id)
	await screen(event, client, text, 'settings.return')

async def auth_start(event: Event, client: Client) -> None:
	user_id = event.sender_id
	await event.answer()
	await linking.cancel(user_id)
	set_state(user_id, None)
	if await linked(user_id):
		return await screen(event, client, i18n.text(user_id, 'auth.already'), 'settings.return')
	set_state(user_id, 'auth_phone')
	await screen(event, client, i18n.text(user_id, 'auth.ask_phone'))
	return None

async def erase_later(event: Event) -> None:
	# البند 189: ثلاث إعادات صامتة، ثم تنبيه واحد لأن كلمة المرور ما زالت ظاهرة. الربط لا ينتظرها.
	for delay in ERASE_DELAYS:
		await asyncio.sleep(delay)
		if await discard(event, 'Link input'):
			return
	await send_notification(event.sender_id, i18n.text(event.sender_id, 'auth.erase_failed'), urgent=True)

async def auth_input(event: Event, client: Client) -> None:
	user_id = event.sender_id
	state = get_state(user_id)
	value = event.raw_text or ''
	if state not in states or re.match(r'/start(?:\s|$)', value):
		return
	if not await discard(event, 'Link input') and state == 'auth_password':
		task = asyncio.create_task(erase_later(event))
		erasing.add(task)
		task.add_done_callback(erasing.discard)
	try:
		if state == 'auth_phone':
			await send_phone(event, client, value)
		elif user_id not in linking.attempts:
			await finish(event, client, i18n.text(user_id, 'auth.timed_out'))
		elif state == 'auth_code':
			await send_code(event, client, value)
		else:
			await send_password(event, client, value)
	except errors.FloodWaitError as exc:
		await finish(event, client, i18n.text(user_id, 'auth.wait', seconds=exc.seconds))
	except Exception as exc:
		logging.warning("Link failed: %s", type(exc).__name__)
		await finish(event, client, i18n.text(user_id, 'errors.auth_generic', error=type(exc).__name__))
	raise events.StopPropagation

async def send_phone(event: Event, client: Client, value: str) -> None:
	user_id = event.sender_id
	phone = re.sub(r'[\s()-]', '', value)
	if not re.fullmatch(r'[+]\d{7,15}', phone):
		return await screen(event, client, i18n.text(user_id, 'errors.auth_phone_invalid'))
	phone = '+' + ''.join(str(int(digit)) for digit in phone[1:])
	await screen(event, client, i18n.text(user_id, 'auth.loading_phone'))
	attempt = await linking.begin(user_id)
	try:
		await linking.call(attempt['client'].connect())
		sent = await linking.call(attempt['client'].send_code_request(phone))
	except (errors.PhoneNumberInvalidError, errors.PhoneNumberBannedError):
		await linking.cancel(user_id)
		return await screen(event, client, i18n.text(user_id, 'errors.auth_phone_invalid'))
	attempt.update(phone=phone, hash=sent.phone_code_hash)
	set_state(user_id, 'auth_code')
	await screen(event, client, i18n.text(user_id, 'auth.ask_code'))
	return None

async def send_code(event: Event, client: Client, value: str) -> Any:
	user_id = event.sender_id
	code = ''.join(str(int(digit)) for digit in re.findall(r'\d', value))
	if not 4 <= len(code) <= 8:
		return await screen(event, client, i18n.text(user_id, 'errors.auth_code_invalid'))
	attempt = linking.attempts[user_id]
	await screen(event, client, i18n.text(user_id, 'auth.loading_code'))
	try:
		await linking.call(attempt['client'].sign_in(attempt['phone'], code, phone_code_hash=attempt['hash']))
	except errors.SessionPasswordNeededError:
		set_state(user_id, 'auth_password')
		return await screen(event, client, i18n.text(user_id, 'auth.ask_two_step'))
	except errors.PhoneCodeInvalidError:
		return await screen(event, client, i18n.text(user_id, 'errors.auth_code_invalid'))
	except errors.PhoneCodeExpiredError:
		return await finish(event, client, i18n.text(user_id, 'auth.code_expired'))
	await complete(event, client, attempt)
	return None

async def send_password(event: Event, client: Client, value: str) -> None:
	user_id = event.sender_id
	if not value:
		return await screen(event, client, i18n.text(user_id, 'auth.ask_two_step'))
	attempt = linking.attempts[user_id]
	await screen(event, client, i18n.text(user_id, 'auth.loading_two_step'))
	try:
		await linking.call(attempt['client'].sign_in(password=value))
	except errors.PasswordHashInvalidError:
		return await screen(event, client, i18n.text(user_id, 'errors.auth_two_step_invalid'))
	await complete(event, client, attempt)
	return None

async def complete(event: Event, client: Client, attempt: dict[str, Any]) -> None:
	user_id = event.sender_id
	user_client = attempt['client']
	saved = False
	try:
		me = await linking.call(user_client.get_me())
		if me.id != user_id or me.bot:
			rejection = 'auth.mismatch'
		elif not await models.allowed(user_id) or await linked(user_id):
			rejection = 'auth.already'
		else:
			await models.save_session(user_id, user_client.session.save())
			saved = True
	finally:
		if not saved:
			try:
				if not await linking.call(user_client.log_out()):
					rejection = 'start.unconfirmed'
			except Exception as exc:
				logging.warning("Link logout failed: %s", type(exc).__name__)
				rejection = 'start.unconfirmed'
	if not saved:
		return await finish(event, client, i18n.text(user_id, rejection))
	set_state(user_id, None)
	await linking.cancel(user_id)
	await models.update_settings(user_id, is_active=1)
	# البند 39: الربط ليس اتصالاً جاهزاً؛ نتحقق من نتيجة بدء العامل قبل رسالة النجاح.
	ready = False
	try:
		# R14: الربط ليس جهوزية؛ يُنتظر التفعيل الناجح بمدة محدودة بلا إلغاء لبدء الجلسة.
		ready = await session_manager.start_session(user_id) and await session_link.wait_ready(user_id)
	except Exception as exc:
		logging.warning('Session start failed: %s', type(exc).__name__)
	key = 'auth.success' if ready else 'auth.linked_not_ready'
	await screen(event, client, i18n.text(user_id, key), 'settings.return')
	return None

async def logout_handler(event: Event, client: Client) -> None:
	from handlers.common.start import start_handler
	try:
		done = await session_manager.logout_client(event.sender_id)
	except Exception:
		done = False
	text = i18n.text(event.sender_id, 'start.signed_out') if done else i18n.text(event.sender_id, 'start.unconfirmed')
	await send_notification(event.sender_id, text, urgent=not done, group='account')
	await start_handler(event, client)

async def pending(user_id: int) -> sqlite3.Row | None:
	return await db.fetchone("SELECT 1 FROM sessions WHERE user_id = ? AND logout_pending = 1", (user_id,))

def register_auth_handlers(bot: Client) -> None:
	bot.add_event_handler(lambda e: auth_start(e, bot), events.CallbackQuery(data=b'user_auth'))
	bot.add_event_handler(lambda e: logout_handler(e, bot), events.CallbackQuery(data=b'user_logout'))
	bot.add_event_handler(lambda e: auth_input(e, bot), events.NewMessage(func=lambda e: get_state(e.sender_id) in states))
