import logging
import time
from collections import OrderedDict
from typing import Any

from telethon import TelegramClient, errors, events

from utils.kinds import Client

recent: OrderedDict[Any, Any] = OrderedDict()
touched: dict[Any, Any] = {}

last_messages: dict[int, int] = {}
# R15: مالك كل معرّف شاشة، بمفتاح (الحساب، المعرّف)، فلا يتسرّب مالك قديم إلى معرّف جديد.
last_owners: dict[tuple, object] = {}


def remember_owner(user_id: int, message_id: int, client: Client) -> None:
	last_owners[(user_id, message_id)] = client
	if len(last_owners) > 4096:
		last_owners.pop(next(iter(last_owners)))
user_states: dict[int, str] = {}
user_data: dict[int, dict] = {}

def set_state(user_id: int, state: str | None, data: dict | None = None) -> None:
	old = user_data.get(user_id)
	if old and old is not data:
		for task in old.get('downloads', ()):
			task.cancel()
	if old and old is not data and old.get('drafts'):
		from pathlib import Path

		from database.media import cleanup
		cleanup({Path(path).resolve() for path in old['drafts']}, user_id)
	if state is None:
		user_states.pop(user_id, None)
		touched.pop(user_id, None)
	else:
		user_states[user_id] = state
		touched[user_id] = time.monotonic()
	if data is None:
		user_data.pop(user_id, None)
	else:
		user_data[user_id] = data

def get_state(user_id: int) -> str | None:
	return user_states.get(user_id)

def get_data(user_id: int) -> dict:
	return user_data.get(user_id, {})

async def send_or_edit(event: events.NewMessage.Event | events.CallbackQuery.Event, client: TelegramClient, text: str, buttons: list | None = None, force_new: bool = False, **kwargs: Any) -> Any:
	user_id = getattr(event, 'sender_id', None)
	if not user_id:
		user_id = event.chat_id

	# R15: معرّف الشاشة يخص العميل الذي أنشأها؛ لا يُحرَّر ولا يُحذف بمعرّف عميل آخر.
	owner = last_owners.get((user_id, last_messages.get(user_id)))
	if not force_new and user_id in last_messages:
		try:
			msg = await client.edit_message(user_id, last_messages[user_id], text, buttons=buttons, **kwargs)
			if msg:
				remember_owner(user_id, msg.id, client)
				return msg
		except errors.MessageNotModifiedError:
			return None
		except Exception:
			pass

	kwargs.setdefault("silent", True)
	msg = await client.send_message(user_id, text, buttons=buttons, **kwargs)
	if user_id in last_messages:
		# البند 153 مع R15: لا شاشتان؛ الحذف بالعميل المالك للمعرّف وحده.
		await remove_stale(owner or client, user_id, last_messages[user_id])
	last_messages[user_id] = msg.id
	remember_owner(user_id, msg.id, client)
	return msg


async def show_linked(event: Any, client: TelegramClient, text: str, buttons: list | None = None) -> Any:
	"""شاشة فيها اسم كرابط. إذا رفض تيليجرام الرابط تظهر الشاشة نفسها والاسم نص عادي."""
	from utils import links
	try:
		return await send_or_edit(event, client, text, buttons, **links.options(text))
	except errors.BadRequestError:
		if not getattr(text, 'marks', ()):
			raise
	return await send_or_edit(event, client, text, buttons, parse_mode=None)


async def remove_stale(client: Client, user_id: int, message_id: int) -> bool:
	if not client:
		return False
	try:
		await client.delete_messages(user_id, message_id)
		return True
	except Exception:
		return False


async def discard(message: Any, what: str = 'Message') -> bool:
	"""البند 201: حذف رسالة أمر أو إدخال. فشله تجميلي، فيُسجَّل ولا يوقف العمل."""
	try:
		await message.delete()
		return True
	except Exception as exc:
		logging.warning('%s cleanup failed: %s', what, type(exc).__name__)
		return False


def get_back_button(text: str, data: bytes) -> list[Any]:
	from telethon import Button
	return [Button.inline(text, data)]

def styled_button(text: str, data: bytes, **style: Any) -> Any:
	from telethon import Button, types
	button = Button.inline(text, data)
	button.style = types.KeyboardButtonStyle(**style)
	return button


def contact_button(user_id: int, key: str) -> list[list[Any]]:
	from telethon import Button

	import config
	from utils import localization as i18n
	from utils.setup_env import contact_username
	name = contact_username(config.ADMIN_USERNAME_TO_CONNECT)
	if not name:
		return []
	return [[Button.url(i18n.text(user_id, key), f'tg://resolve?domain={name}')]]

async def send_notification(user_id: int, text: str, *, urgent: bool = False, topic: str | None = None, contact: bool = False, rows: list[list[str]] | None = None, group: str | None = None, chat_id: int | None = None) -> Any:
	from telethon import Button

	from managers import session_manager
	from utils import links
	from utils import localization as i18n
	try:
		if session_manager.bot_client:
			buttons = [[Button.inline(i18n.text(user_id, 'delete.close_btn'), b'close_notif')]]
			buttons[:0] = rows or []
			if contact:
				buttons[:0] = contact_button(user_id, 'permissions.contact')
			key = user_id, topic, i18n.language(user_id)
			if topic and not urgent:
				now = time.monotonic()
				if now < recent.get(key, 0):
					return None
				recent[key] = now + 60
				recent.move_to_end(key)
				if len(recent) > 512:
					recent.popitem(last=False)
			try:
				# البند 179: أسماء الآخرين ونصوصهم تُعرض كما كُتبت دون تنسيق.
				bot = session_manager.bot_client
				message = await links.send(bot.send_message, user_id, text, buttons=buttons, silent=not urgent)
			except BaseException:
				if topic and not urgent:
					recent.pop(key, None)
				raise
			if group:
				from managers import notices
				await notices.replace(bot, user_id, group, message, text, chat_id, keep=bool(rows))
			return message
	except Exception as e:
		logging.error('Notification error for user %s: %s', user_id, type(e).__name__)
	return None

