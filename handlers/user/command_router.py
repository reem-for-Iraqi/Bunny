"""توجيه أوامر الجلسة إلى ميزاتها."""
import asyncio
from typing import Any

from database import models
from managers import permissions, process_manager
from managers.keywords import accepts, ambiguous, conflicts, normalize
from utils.kinds import Event
from utils.ui import discard


async def outgoing(event: Event, db_user_id: int) -> None:
	cmds = {k: normalize(v) for k, v in (await models.get_commands() or {}).items() if k != 'id'}
	stop_kw = cmds.get('stop_keyword', 'stop')
	text = event.message.message or ""
	clean_text = text.strip().lower()

	from handlers.user.stop_cmd import process_stop_command
	if await process_stop_command(event, db_user_id, clean_text, stop_kw):
		return
	if await process_stop_command(event, db_user_id, clean_text, cmds.get('kick_stop_keyword', 'stopkick'), 'kick'):
		return
	if not clean_text:
		return
	bad = conflicts(cmds)
	if any(accepts(cmds, key, clean_text) for key, word in cmds.items() if word in bad and key.endswith('_keyword')):
		# البندان 10 و197: يتجاوز الأمر المتعارض وحده. المالك نُبّه عند الإقلاع، والعضو لا يستطيع إصلاحه.
		return
	if ambiguous(cmds, clean_text):
		return
	from handlers.user.delete import process_delete_command
	if await process_delete_command(event, db_user_id, cmds, True):
		return

	await run_command(event, db_user_id, cmds, text, clean_text)


async def run_command(event: Event, db_user_id: int, cmds: dict[str, str], text: str, clean_text: str) -> None:
	chat_id = event.chat_id
	mute_kw = cmds.get('mute_keyword', 'mute').lower() if cmds else 'mute'
	unmute_kw = cmds.get('unmute_keyword', 'unmute').lower() if cmds else 'unmute'
	kickall_kw = cmds.get('kickall_keyword', 'kickall').lower() if cmds else 'kickall'

	from handlers.user.kick_all import handle_kickall
	if clean_text == kickall_kw:
		async def kick() -> None:
			await discard(event, 'Command message')
			await handle_kickall(event, db_user_id)
		from handlers.user import confirmation
		await confirmation.supersede(db_user_id, chat_id)
		await process_manager.start(db_user_id, chat_id, 'kick', kick())
		return

	from handlers.user.mute_cmd import process_mute_command
	if clean_text in (mute_kw, unmute_kw):
		feature = 'mute' if clean_text == mute_kw else 'unmute'
		if not permissions.allowed(db_user_id, feature):
			# البند 185: الأمر يُحذف في كل الحالات، ومنها الميزة الممنوعة.
			await discard(event, 'Mute command')
			await permissions.require(db_user_id, feature)
		else:
			await process_manager.dispatch(db_user_id, feature, process_mute_command, event, db_user_id, clean_text, mute_kw, unmute_kw)
		return

	for key in ('mention_keyword', 'repeat_keyword', 'start_keyword'):
		if accepts(cmds, key, clean_text):
			work = prepare_send(event, db_user_id, key, cmds, clean_text, text)
			kind = {'mention_keyword': 'mention', 'repeat_keyword': 'repeat'}.get(key)
			await process_manager.start(db_user_id, chat_id, 'prepare', work, feature=kind)
			return


async def prepare_send(event: Event, user_id: int, key: str, cmds: dict[str, Any], clean: str, text: str) -> None:
	from handlers.user.mention_cmd import process_mention_command
	from handlers.user.repeat_cmd import process_repeat_command
	from handlers.user.start_cmd import process_start_command
	settings = await models.get_settings(user_id)
	if not settings:
		return
	# R04: قد يُسحب الإذن أثناء انتظار قراءة الإعدادات، فلا يُرسل عمل قديم بعدها.
	feature = {'mention_keyword': 'mention', 'repeat_keyword': 'repeat'}.get(key)
	if feature and not permissions.allowed(user_id, feature):
		return
	if key == 'start_keyword':
		feature = 'send' if settings['reply_status'] == 'continuous' else 'interaction'
		if not await permissions.require(user_id, feature):
			return
		process_manager.tag(feature, replace=True)
	args = event, user_id, clean, text.lstrip(), cmds[key]
	if key == 'repeat_keyword':
		await process_repeat_command(*args, settings)
	else:
		asyncio.current_task().list_id = settings['active_list_id']
		if key == 'mention_keyword':
			await process_mention_command(*args, settings)
		else:
			await process_start_command(*args, cmds['prefix_symbol'], cmds['suffix_symbol'], settings)
