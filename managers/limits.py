"""البندان 172 و182: قاعدة واحدة لانتظار تيليجرام، صامتة حتى الحد ثم توقف بسبب واضح."""
import asyncio
from collections.abc import Callable
from typing import Any

from telethon import errors

from utils import links
from utils import localization as i18n
from utils.kinds import Client

WAIT_LIMIT = 900
WAITS = (errors.FloodWaitError, errors.FloodPremiumWaitError, errors.SlowModeWaitError)
RIGHTS = (
	errors.ForbiddenError, errors.ChatAdminRequiredError, errors.UserBannedInChannelError, errors.ChannelPrivateError,
	errors.ChatRestrictedError, errors.UserIsBlockedError, errors.YouBlockedUserError,
)


class Stopped(Exception):
	"""A reason the member must see. Waits keep the requested seconds."""
	def __init__(self, reason: str, seconds: int = 0) -> None:
		super().__init__(reason)
		self.reason = reason
		self.seconds = seconds

	def text(self, uid: int) -> str:
		return i18n.text(uid, 'tasks.reason_' + self.reason, **({'time': duration(uid, self.seconds)} if self.seconds else {}))


async def pause(exc: Any) -> None:
	# الطلب المرفوض بالانتظار لم يُنفّذ، فإعادته بعد المدة آمنة.
	seconds = exc.seconds or 0
	if seconds > WAIT_LIMIT:
		raise Stopped('wait', seconds) from exc
	await asyncio.sleep(seconds + 1)


def duration(uid: int, seconds: float) -> str:
	minutes = max(1, -(-int(seconds) // 60))
	hours, minutes = divmod(minutes, 60)
	if not hours:
		return i18n.text(uid, 'tasks.minutes', minutes=minutes)
	key = 'tasks.hours_minutes' if minutes else 'tasks.hours'
	return i18n.text(uid, key, hours=hours, minutes=minutes)


def online(client: Client) -> bool:
	check = getattr(client, 'is_connected', None)
	return check is None or bool(check())


async def chat_title(client: Client, chat_id: int) -> str:
	try:
		entity = await client.get_entity(chat_id)
	except Exception:
		return str(chat_id)
	name = getattr(entity, 'title', None) or getattr(entity, 'first_name', None)
	return links.named(entity, name) if isinstance(name, str) and name else str(chat_id)


async def patient(call: Callable[..., Any]) -> Any:
	while True:
		try:
			return await call()
		except WAITS as exc:
			await pause(exc)
