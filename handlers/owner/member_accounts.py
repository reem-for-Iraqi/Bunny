"""البحث عن حساب العضو وحذفه مع بياناته."""
import logging
from typing import Any

import config
from database import models
from utils.kinds import Client


async def lookup_target(client: Client, target_user: int | str) -> Any:
	# البند 51: البحث يبدأ بحساب البوت، وإن فشل ينتقل تلقائياً إلى جلسة المالك، وإن فشل الاثنان تُعرض رسالة تعذّرت الإضافة.
	from managers import session_manager
	# R15: البوت أولاً، ثم جلسة المالك المصرّح لها عند الحاجة، بلا تكرار العميل نفسه.
	owner_session = await session_manager.get_client(config.OWNER_ID) if config.OWNER_ID else None
	tried: list[Any] = []
	for candidate in (session_manager.bot_client, owner_session, client):
		if candidate is None or any(candidate is seen for seen in tried):
			continue
		tried.append(candidate)
		try:
			return await candidate.get_entity(target_user)
		except Exception:
			continue
	return None


async def purge_member(target: int) -> bool:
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
