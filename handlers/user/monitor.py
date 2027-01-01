import asyncio
import logging
from typing import Any

from telethon import Button, events, types

from database import models
from handlers.user import monitor_notices, paging
from utils import localization as i18n
from utils.kinds import Client, Event
from utils.setup_env import numeric_id
from utils.ui import get_back_button, get_state, send_or_edit, set_state


async def monitor_dashboard(event: Event, client: Client) -> None:
	user_id = event.sender_id
	set_state(user_id, None)

	monitored_users = await models.get_monitored_users(user_id)

	buttons = []
	for user in monitored_users:
		target_name = user['target_name']
		target_id = user['target_id']
		is_paused = user['is_paused']
		status = i18n.text(user_id, 'monitor.paused' if is_paused else 'monitor.active')
		buttons.append([Button.inline(f"{status} · {target_name}", f"monitor_manage_{target_id}".encode())])

	after = [[Button.inline(i18n.text(user_id, 'monitor.add_btn'), b'monitor_add')], get_back_button(i18n.text(user_id, 'settings.back'), b'user_settings')]
	text, buttons = paging.layout(user_id, 'monitor', i18n.text(user_id, 'monitor.title'), buttons, after=after)
	await send_or_edit(event, client, text, buttons)

async def manage_user_dashboard(event: Event, client: Client, override_target_id: int | None = None) -> None:
	user_id = event.sender_id
	if override_target_id is not None:
		target_id = override_target_id
	else:
		data = event.data.decode('utf-8')
		target_id = int(data.split('_')[2])

	monitored_user = await models.get_monitored_user(user_id, target_id)
	if not monitored_user:
		await monitor_dashboard(event, client)
		return

	is_paused = monitored_user['is_paused']
	toggle_btn_text = i18n.text(user_id, 'monitor.resume_btn') if is_paused else i18n.text(user_id, 'monitor.pause_btn')

	buttons = [
		[Button.inline(toggle_btn_text, f"monitor_toggle_{target_id}".encode())],
		[Button.inline(i18n.text(user_id, 'monitor.delete_btn'), f"monitor_delete_{target_id}".encode())],
		get_back_button(i18n.text(user_id, 'settings.back'), b'monitor_dashboard')
	]

	await send_or_edit(event, client, monitored_user['target_name'], buttons, parse_mode=None)

async def toggle_monitor_status(event: Event, client: Client) -> None:
	user_id = event.sender_id
	data = event.data.decode('utf-8')
	target_id = int(data.split('_')[2])

	monitored_user = await models.get_monitored_user(user_id, target_id)
	if monitored_user:
		new_status = not monitored_user['is_paused']
		await models.update_monitor_status(user_id, target_id, new_status)

	await manage_user_dashboard(event, client, override_target_id=target_id)

async def delete_monitored_user(event: Event, client: Client) -> None:
	user_id = event.sender_id
	data = event.data.decode('utf-8')
	target_id = int(data.split('_')[2])

	await models.remove_monitored_user(user_id, target_id)
	await monitor_dashboard(event, client)

async def add_monitor_start(event: Event, client: Client) -> None:
	user_id = event.sender_id
	set_state(user_id, 'monitor_add')
	await send_or_edit(
		event, client,
		i18n.text(user_id, 'monitor.ask_user'),
		buttons=[get_back_button(i18n.text(user_id, 'settings.back'), b'monitor_dashboard')]
	)

async def add_monitor_process(event: Event, client: Client) -> Any:
	user_id = event.sender_id
	if get_state(user_id) != "monitor_add":
		return None

	text = event.message.text.strip().replace("@", "")
	await event.delete()

	try:
		if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
			target_id = numeric_id(text, signed=True)
		else:
			target_id = text

		entity = await client.get_entity(target_id)
		if not isinstance(entity, types.User) or entity.deleted or entity.bot:
			raise ValueError("Expected a person")

		target_actual_id = entity.id
		target_name = getattr(entity, "first_name", getattr(entity, "title", str(target_actual_id)))

		await models.add_monitored_user(user_id, target_actual_id, target_name)
	except Exception:
		# البند 52: فشل البحث أو الحفظ وحده يُظهر «لم يتم العثور».
		return await send_or_edit(
			event, client,
			i18n.text(user_id, "monitor.not_found"),
			buttons=[get_back_button(i18n.text(user_id, "settings.back"), b"monitor_dashboard")]
		)
	set_state(user_id, None)
	try:
		await monitor_dashboard(event, client)
	except Exception:
		# البند 52: الحفظ تم؛ فشل اللوحة له رسالته ولا يُعاد الإدخال.
		await send_or_edit(
			event, client,
			i18n.text(user_id, "monitor.saved_no_panel"),
			buttons=[get_back_button(i18n.text(user_id, "settings.back"), b"monitor_dashboard")]
		)


NAME_PERIOD = 21600


async def names(bot: Client) -> None:
	# البند 58: فحص أسماء المراقَبين كل ست ساعات، صامت، ويُحدَّث الاسم المحفوظ عند تغيّره.
	while True:
		await asyncio.sleep(NAME_PERIOD)
		await check_names()


async def check_names() -> None:
	# R15: فشل صف واحد قراءةً أو كتابةً لا يوقف بقية الصفوف ولا يُسقط المهمة كلها.
	from managers import permissions, session_manager
	try:
		rows = await models.all_monitored_users()
	except Exception as exc:
		logging.warning("Monitor names read failed: %s", type(exc).__name__)
		return
	for row in rows:
		client = session_manager.clients.get(row["db_user_id"])
		if client is None or not permissions.allowed(row["db_user_id"], "monitor"):
			continue
		try:
			entity = await client.get_entity(row["target_id"])
			name = getattr(entity, "first_name", "") or getattr(entity, "title", "")
			if name and name != row["target_name"]:
				await models.update_monitor_name(row["db_user_id"], row["target_id"], name)
		except Exception as exc:
			logging.warning("Monitor name check failed: %s", type(exc).__name__)
			continue


def register_monitor_handlers(bot: Client) -> None:
	bot.add_event_handler(lambda e: monitor_dashboard(e, bot), events.CallbackQuery(data=b'monitor_dashboard'))
	bot.add_event_handler(lambda e: manage_user_dashboard(e, bot), events.CallbackQuery(pattern=b'monitor_manage_.*'))
	bot.add_event_handler(lambda e: toggle_monitor_status(e, bot), events.CallbackQuery(pattern=b'monitor_toggle_.*'))
	bot.add_event_handler(lambda e: delete_monitored_user(e, bot), events.CallbackQuery(pattern=b'monitor_delete_.*'))
	bot.add_event_handler(lambda e: add_monitor_start(e, bot), events.CallbackQuery(data=b'monitor_add'))
	bot.add_event_handler(lambda e: add_monitor_process(e, bot), events.NewMessage(func=lambda e: get_state(e.sender_id) == 'monitor_add'))
	bot.add_event_handler(lambda e: monitor_notices.delete_notification(e, bot), events.CallbackQuery(pattern=b'delnotif'))
