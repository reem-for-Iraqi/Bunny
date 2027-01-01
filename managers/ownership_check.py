"""التحقق من بقاء الملكية قبل تكرار التذكير."""
import asyncio
import logging
import re
import time
from typing import Any

from telethon import errors, functions, types

from managers import ownership_store
from utils.kinds import Client

REQUEST_TIMEOUT = 10
BATCH = 100
quiet: dict[Any, Any] = {}


def public_name(entity: Any) -> str | None:
	name = entity.username or next((item.username for item in entity.usernames or [] if item.active), None)
	return name if re.fullmatch('[a-zA-Z0-9_]{1,32}', name or '') else None


async def ask(uid: int, client: Client, request: Any) -> Any:
	"""نتيجة الطلب، أو None عند تعذّره. الرفض الصريح للوصول يصل كخطأ إلى المستدعي."""
	if time.monotonic() < quiet.get(uid, 0):
		return None
	try:
		return await asyncio.wait_for(client(request), REQUEST_TIMEOUT)
	except errors.FloodWaitError as exc:
		quiet[uid] = time.monotonic() + exc.seconds + 1
	except (errors.BadRequestError, errors.ForbiddenError):
		raise
	except Exception as exc:
		logging.warning('Ownership check failed: %s', type(exc).__name__)
	return None


async def fetch(uid: int, client: Client, items: list[dict[str, Any]]) -> dict[int, Any]:
	query = functions.channels.GetChannelsRequest([types.InputChannel(item['chat'], item['hash']) for item in items])
	try:
		found = await ask(uid, client, query)
	except (errors.BadRequestError, errors.ForbiddenError) as exc:
		if len(items) > 1:
			# محادثة واحدة مرفوضة لا تحجب نتيجة البقية.
			result = {}
			for item in items:
				result.update(await fetch(uid, client, [item]))
			return result
		return {items[0]['chat']: None} if isinstance(exc, errors.ChannelPrivateError) else {}
	return {chat.id: chat for chat in found.chats} if found else {}


async def excluded(uid: int, client: Client, item: dict[str, Any]) -> bool:
	# رد مستقل ثانٍ من تيليجرام. المالك لا يُمنع من محادثته، فاجتماع الرفضين يثبت زوالها.
	query = functions.channels.GetParticipantRequest(types.InputChannel(item['chat'], item['hash']), types.InputPeerSelf())
	try:
		await ask(uid, client, query)
	except (errors.ChannelPrivateError, errors.UserNotParticipantError):
		return True
	except (errors.BadRequestError, errors.ForbiddenError):
		pass
	return False


async def owned(uid: int, client: Client, item: dict[str, Any], chats: dict[int, Any]) -> bool | None:
	"""True عند ثبوت الملكية، وFalse عند ثبوت زوالها، وNone عند تعذّر الحسم."""
	if item['chat'] not in chats:
		return None
	chat = chats[item['chat']]
	if isinstance(chat, types.Channel):
		return None if chat.min else bool(chat.creator)
	return False if await excluded(uid, client, item) else None


def contact_name(user: Any) -> str | None:
	if not isinstance(user, types.User) or user.deleted or user.bot:
		return None
	return public_name(user)


async def former_names(uid: int, client: Client, items: list[dict[str, Any]]) -> dict[int, str | None]:
	people = {item['former']: item['former_hash'] for item in items if item['former_hash'] is not None}
	if not people:
		return {}
	try:
		found = await ask(uid, client, functions.users.GetUsersRequest([types.InputUser(*pair) for pair in people.items()]))
	except (errors.BadRequestError, errors.ForbiddenError):
		return {}
	return {user.id: contact_name(user) for user in found or () if isinstance(user, types.User)}


async def inspect(uid: int) -> None:
	"""فحص مجمّع واحد قبل التذكير المتكرر. لا يعيد أي إجراء حماية."""
	from managers import session_manager
	client = session_manager.clients.get(uid)
	items = dict(ownership_store.users.get(uid, {}).get('items', {}))
	ownership_store.views[uid] = {token: view for token, view in ownership_store.views.get(uid, {}).items() if token not in items}
	if client is None or not client.is_connected():
		return
	rows = list(items.values())
	chats = {}
	for offset in range(0, len(rows), BATCH):
		chats.update(await fetch(uid, client, rows[offset:offset + BATCH]))
	verdicts = {token: await owned(uid, client, item, chats) for token, item in items.items()}
	names = await former_names(uid, client, [items[token] for token, state in verdicts.items() if state])
	async with ownership_store.gate(uid):
		await apply_verdicts(uid, items, verdicts, chats, names)


async def apply_verdicts(uid: int, items: dict[str, dict[str, Any]], verdicts: dict[str, Any], chats: dict[int, Any], names: dict[int, str | None]) -> None:
	current = ownership_store.users.get(uid, {}).get('items', {})
	changed = False
	for token, state in verdicts.items():
		if state is None or token not in current:
			continue
		item = items[token]
		if state:
			chat = chats[item['chat']]
			ownership_store.views.setdefault(uid, {})[token] = dict(link=public_name(chat), former=names.get(item['former']))
			changed = changed or item['hold'] or item['name'] != chat.title
			item.update(name=chat.title, hold=False)
		else:
			del current[token]
			changed = True
	if changed:
		await ownership_store.save()
