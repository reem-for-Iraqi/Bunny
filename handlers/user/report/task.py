import asyncio
import logging
import random
from telethon import Button, errors, types
from telethon.tl.functions.messages import ReportRequest
from managers import session_manager
from utils import localization as i18n
from utils.ui import get_back_button
from handlers.user.report import clean
import config


def bar(done, total, width=10):
	filled = min(width, int(width * done / total)) if total else 0
	return '▓' * filled + '░' * (width - filled)


def progress_text(user_id, progress):
	return i18n.text(user_id, 'report.progress', msgs=progress['msgs'], done=progress['done'],
		total=progress['total'], bar=bar(progress['done'], progress['total']))


def summary(user_id, key, progress, **values):
	return i18n.text(user_id, key, msgs=progress['msgs'], done=progress['done'],
		total=progress['total'], **values)


async def edit(bot_client, user_id, message_id, text, buttons):
	try:
		await bot_client.edit_message(user_id, message_id, text, buttons=buttons, parse_mode=None)
	except Exception as e:
		logging.warning('Report screen edit failed for %s: %s', user_id, type(e).__name__)


async def report_once(user_client, peer, ids, path, final, comment):
	await user_client(ReportRequest(peer, ids, b'', ''))
	for option in path[:-1]:
		await user_client(ReportRequest(peer, ids, option, ''))
	return await user_client(ReportRequest(peer, ids, final, comment))


async def rounds(bot_client, user_id, data, message_id, progress):
	ids = data['ids']
	path = data.get('path') or []
	final = data.get('final') or (path[-1] if path else b'')
	comment = data.get('comment') or ''
	every = max(1, int(config.REPORT_UPDATE_EVERY))
	delay = max(1, int(config.REPORT_MAX_DELAY))
	stop = [[Button.inline(i18n.text(user_id, 'report.stop_btn'), b'report_stop')]]
	user_client = await session_manager.get_client(user_id)
	if not user_client:
		return i18n.text(user_id, 'report.no_session')
	while progress['done'] < progress['total']:
		if asyncio.current_task().cancelling():
			return None
		answer = await report_once(user_client, data['peer'], ids, path, final, comment)
		if not isinstance(answer, types.ReportResultReported):
			return i18n.text(user_id, 'report.unknown')
		progress['done'] += 1
		if progress['done'] % every == 0 or progress['done'] == progress['total']:
			await edit(bot_client, user_id, message_id, progress_text(user_id, progress), stop)
		if progress['done'] < progress['total']:
			await asyncio.sleep(random.randint(1, delay))
	return ''


async def run_report_task(bot_client, user_id, data, message_id):
	buttons = [get_back_button(i18n.text(user_id, 'report.cancel_btn'), b'main_menu')]
	progress = {'done': 0, 'total': max(1, int(config.REPORT_MAX_COUNT)), 'msgs': len(data['ids'])}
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
		logging.warning('Report task flood wait: %s seconds', e.seconds)
		reason = i18n.text(user_id, 'report.wait', seconds=e.seconds)
		await edit(bot_client, user_id, message_id, summary(user_id, 'report.stopped', progress, error=reason), buttons)
	except errors.RPCError as e:
		logging.warning('Report task rejected: %s: %s', type(e).__name__, clean(e))
		reason = i18n.text(user_id, 'report.rejected')
		await edit(bot_client, user_id, message_id, summary(user_id, 'report.stopped', progress, error=reason), buttons)
	except Exception as e:
		logging.error('Report task failed: %s: %s', type(e).__name__, clean(e))
		reason = i18n.text(user_id, 'report.unknown')
		await edit(bot_client, user_id, message_id, summary(user_id, 'report.stopped', progress, error=reason), buttons)
