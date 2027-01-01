import asyncio
import logging
import random
from typing import Any

from telethon import Button, errors, types
from telethon.tl.functions.messages import ReportRequest

import config
from managers import session_manager
from utils import localization as i18n
from utils.kinds import Client
from utils.ui import get_back_button


def bar(done: Any, total: int, width: int = 10) -> str:
	filled = min(width, int(width * done / total)) if total else 0
	return '▓' * filled + '░' * (width - filled)


def progress_text(user_id: int, progress: dict[str, int]) -> str:
	return i18n.text(user_id, 'report.progress', msgs=progress['msgs'], done=progress['done'],
		total=progress['total'], bar=bar(progress['done'], progress['total']))


def summary(user_id: int, key: str, progress: dict[str, int], **values: Any) -> str:
	# البند 42: التقرير يفرّق بين المُرسل والمؤكد وغير المعروف.
	return i18n.text(user_id, key, msgs=progress['msgs'], done=progress['done'],
		total=progress['total'], sent=progress.get('sent', 0), unknown=progress.get('unknown', 0), **values)


async def edit(bot_client: Any, user_id: int, message_id: int, text: str, buttons: list[list[Any]]) -> None:
	try:
		await bot_client.edit_message(user_id, message_id, text, buttons=buttons, parse_mode=None)
	except Exception as e:
		logging.warning('Report screen edit failed: %s', type(e).__name__)


async def report_once(user_client: Client, peer: Any, ids: list[int], path: list[bytes], final: bytes, comment: str) -> Any:
	await user_client(ReportRequest(peer, ids, b'', ''))
	for option in path[:-1]:
		await user_client(ReportRequest(peer, ids, option, ''))
	return await user_client(ReportRequest(peer, ids, final, comment))


async def rounds(bot_client: Any, user_id: int, data: dict[str, Any], message_id: int, progress: dict[str, int]) -> str | None:
	ids = data['ids']
	path = data.get('path') or []
	final = data.get('final') or (path[-1] if path else b'')
	comment = data.get('comment') or ''
	every = max(1, int(config.REPORT_UPDATE_EVERY))
	low, high = config.REPORT_DELAY_MS
	stop = [[Button.inline(i18n.text(user_id, 'report.stop_btn'), b'report_stop')]]
	user_client = await session_manager.get_client(user_id)
	if not user_client:
		return i18n.text(user_id, 'report.no_session')
	while progress['done'] < progress['total']:
		if asyncio.current_task().cancelling():
			return None
		answer = await report_once(user_client, data['peer'], ids, path, final, comment)
		progress['sent'] = progress.get('sent', 0) + 1
		if not isinstance(answer, types.ReportResultReported):
			progress['unknown'] = progress.get('unknown', 0) + 1
			return i18n.text(user_id, 'report.unknown')
		progress['done'] += 1
		if progress['done'] % every == 0 or progress['done'] == progress['total']:
			await edit(bot_client, user_id, message_id, progress_text(user_id, progress), stop)
		if progress['done'] < progress['total']:
			await asyncio.sleep(random.randrange(low, high + 1, config.REPORT_DELAY_STEP_MS) / 1000)
	return ''


def initial_progress(data: dict[str, Any]) -> dict[str, int]:
	confirmed = set(data.get('confirmed_ids', ()))
	prior = int(bool(confirmed))
	return dict(done=prior, total=max(1, int(config.REPORT_MAX_COUNT)) + prior,
		msgs=len(confirmed.union(data['ids'])), sent=prior, unknown=0)


async def run_report_task(bot_client: Any, user_id: int, data: dict[str, Any], message_id: int) -> None:
	buttons = [get_back_button(i18n.text(user_id, 'report.cancel_btn'), b'main_menu')]
	progress = initial_progress(data)
	try:
		error = await rounds(bot_client, user_id, data, message_id, progress)
		if error is None:
			return
		text = summary(user_id, 'report.stopped', progress, error=error) if error \
			else summary(user_id, 'report.done', progress)
		await edit(bot_client, user_id, message_id, text, buttons)
	except asyncio.CancelledError:
		await edit(bot_client, user_id, message_id, i18n.text(user_id, 'report.cancelled'), buttons)
	except errors.FloodWaitError as e:
		logging.warning('Report task failed: %s: %s seconds', type(e).__name__, e.seconds)
		reason = i18n.text(user_id, 'report.wait', seconds=e.seconds)
		await edit(bot_client, user_id, message_id, summary(user_id, 'report.stopped', progress, error=reason), buttons)
	except errors.RPCError as e:
		logging.warning('Report task failed: %s', type(e).__name__)
		reason = i18n.text(user_id, 'report.rejected')
		await edit(bot_client, user_id, message_id, summary(user_id, 'report.stopped', progress, error=reason), buttons)
	except Exception as e:
		logging.error('Report task failed: %s', type(e).__name__)
		if isinstance(e, TimeoutError):
			progress['unknown'] += 1
		reason = i18n.text(user_id, 'report.unknown')
		await edit(bot_client, user_id, message_id, summary(user_id, 'report.stopped', progress, error=reason), buttons)
