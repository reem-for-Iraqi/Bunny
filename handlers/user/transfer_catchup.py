"""البند 187: قراءة واحدة بعد رجوع الاتصال لما فات من إشعارات النقل."""
import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from telethon import utils

from database import db
from handlers.user import block_transfer
from handlers.user.transfer_checks import SERVICE, classify, foreign_button
from handlers.user.transfer_delete import candidates, discover, enabled, owns, prove, recent
from managers import permissions, process_manager
from utils import links
from utils import localization as i18n
from utils.kinds import Client
from utils.ui import send_notification

MESSAGES = 20
OLDEST = 24 * 3600
active: set[Any] = set()


def start(client: Client, uid: int) -> asyncio.Task[Any] | None:
	if not permissions.allowed(uid, 'transfer'):
		return None
	task = asyncio.create_task(run(client, uid))
	process_manager.features_by_task[task] = ('transfer',)
	process_manager.task_owners[task] = uid
	active.add(task)
	task.add_done_callback(active.discard)
	return task


async def run(client: Client, uid: int) -> None:
	try:
		if not await enabled(uid):
			return
		for msg in reversed(await client.get_messages(SERVICE, limit=MESSAGES)):
			await review(client, uid, msg)
	except Exception as exc:
		logging.warning('Transfer catch-up incomplete: %s', type(exc).__name__)


async def review(client: Client, uid: int, msg: Any) -> None:
	if not block_transfer.original(msg):
		return
	match = classify_quietly(msg)
	if not match and not foreign_button(msg):
		return
	if await block_transfer.interrupted(uid, msg.id):
		await remind(client, uid, msg, match, resumed=True)
	elif recent(msg):
		event = SimpleNamespace(client=client, message=msg, get_input_chat=lambda: client.get_input_entity(SERVICE))
		await block_transfer.check_block_transfer(event, uid)
	elif 0 <= (datetime.now(UTC) - msg.date).total_seconds() <= OLDEST:
		await remind(client, uid, msg, match)


def classify_quietly(msg: Any) -> Any:
	# إشعار قديم غير مصنّف نُبّه عنه وقت وصوله، فلا يتكرر التنبيه عند كل اتصال.
	match = classify(msg, quiet=True)
	return match if match and match[2] else None


async def still_owned(client: Client, uid: int, msg: Any, match: tuple[str, str, bytes] | None) -> Any:
	if not match:
		found: Any = await discover(client, msg, uid)
	else:
		chats = await candidates(client, msg, *match[:2])
		found = await prove(client, chats, uid, msg.date) or ((chats[0], None) if len(chats) == 1 else None)
	if found and await owns(client, utils.get_input_channel(found[0]), uid):
		return found[0]
	return None


async def remind(client: Client, uid: int, msg: Any, match: tuple[str, str, bytes] | None, resumed: bool = False) -> None:
	"""لا إجراء على نقل قديم أو ضغطة لم تُعرف نتيجتها: إشعار واحد، والقرار لصاحب الحساب."""
	chat = await still_owned(client, uid, msg, match)
	if not chat or not (resumed or await db.run(block_transfer.reservation(uid, msg.id))):
		return
	sent = await send_notification(uid, i18n.text(uid, 'block_transfer.missed', name=links.named(chat, chat.title)), urgent=True)
	if sent:
		await db.run(block_transfer.marking(uid, msg.id, block_transfer.DONE))
