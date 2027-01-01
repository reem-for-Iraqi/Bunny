import logging

from telethon import Button, events

from database import models
from handlers.user import paging
from handlers.user.mute_incoming import unmuted
from utils import localization as i18n
from utils.kinds import Client, Event
from utils.ui import discard, get_back_button, send_or_edit


async def mute_dashboard(event: Event, client: Client) -> None:
	user_id = event.sender_id
	muted_list = await models.get_muted_users(user_id)

	buttons = []
	before = [[Button.inline(i18n.text(user_id, 'mute.unmute_all'), b'mute_clear_all')]] if muted_list else []

	for m in muted_list:
		chat = m['chat_name']
		if m['chat_id'] > 0 and chat in ('Private', ''):
			chat = i18n.text(user_id, 'mute.private')
		display_text = f"{m['target_user_name']} | {chat}"
		buttons.append([Button.inline(display_text, f"mute_remove_{m['id']}".encode())])

	text = i18n.text(user_id, 'mute.title') if muted_list else i18n.text(user_id, 'mute.no_muted')
	text, buttons = paging.layout(user_id, 'muted', text, buttons, before, [get_back_button(i18n.text(user_id, 'settings.back'), b'main_menu')])
	await send_or_edit(event, client, text, buttons)

def upgraded_chat_id(channel_id: int) -> int:
	# R05: معرّف القناة الموسوم يأتي من تحويل تيليجرام نفسه، لا بدم بادئة نصية.
	from telethon import types, utils
	return utils.get_peer_id(types.PeerChannel(channel_id))


async def migrate_muted_chat(user_id: int, old_chat_id: int, new_chat_id: int) -> bool:
	# البند 87: نقل سجلات الكتم عند الترقية الرسمية، في نطاق الحساب نفسه، وإعادة وصول الحدث لا تكرّر النقل.
	from database import models
	from handlers.user import mute_order
	if old_chat_id == new_chat_id:
		return False
	await models.move_muted_chat(user_id, old_chat_id, new_chat_id)
	mute_order.drop_since(user_id, old_chat_id)
	return True


async def recheck_muted_chats(user_id: int, client: Client) -> int:
	# البند 87: فحص دوري (كل 24 ساعة) على المحادثات التي لها سجل كتم فقط، لالتقاط ترقية فاتت أثناء توقّف البوت.
	from database import models
	moved = 0
	from telethon import utils
	# R05: الصفوف المشتبه بها تُبلَّغ محلياً بلا محتوى، وتنتظر قرار استرداد من المالك؛ لا تُصلَّح تلقائياً.
	suspected = await models.suspected_muted_chats(user_id)
	if suspected:
		logging.warning('Mute rows suspected of migration corruption: %s', len(suspected))
	for chat_id in await models.muted_chat_ids(user_id):
		try:
			entity = await client.get_entity(chat_id)
		except Exception as exc:
			logging.warning('Mute recheck skipped: %s', type(exc).__name__)
			continue
		# R05: لا ترحيل لأن entity.id الخام يخالف المعرّف الموسوم؛ الدليل هو migrated_to وحده.
		migrated = getattr(entity, 'migrated_to', None)
		if migrated is None:
			continue
		try:
			target = utils.get_peer_id(await client.get_entity(migrated))
		except Exception as exc:
			logging.warning('Mute recheck target skipped: %s', type(exc).__name__)
			continue
		if target != chat_id and await migrate_muted_chat(user_id, chat_id, target):
			moved += 1
	return moved


async def remove_muted(event: Event, client: Client) -> None:
	user_id = event.sender_id
	mute_id = int(event.data.decode('utf-8').split('_')[2])
	peer = await models.remove_muted_user_by_id(user_id, mute_id)
	if peer:
		await unmuted(user_id, *peer)

	await send_or_edit(event, client, i18n.text(user_id, 'mute.deleted'))
	import asyncio
	await asyncio.sleep(1)
	await mute_dashboard(event, client)

async def clear_all_muted(event: Event, client: Client) -> None:
	user_id = event.sender_id
	await models.clear_muted_users(user_id)
	await unmuted(user_id)

	await send_or_edit(event, client, i18n.text(user_id, 'mute.deleted'))
	import asyncio
	await asyncio.sleep(1)
	await mute_dashboard(event, client)

async def group_confirm(event: Event, client: Client, yes: bool) -> None:
	from handlers.user import mute_confirm, mute_incoming, mute_order
	data = event.data.decode() if isinstance(event.data, bytes) else str(event.data)
	token = data.rsplit('_', 1)[-1]
	if mute_confirm.confirm.get(token, {}).get('user_id') != event.sender_id:
		return
	record = mute_confirm.take_confirm(token)
	await discard(event, 'Question')
	# R06: الرمز يخص حالته؛ رمز حساب آخر أو قديم لا ينفّذ شيئاً.
	if record and record['user_id'] != event.sender_id:
		return
	if record and yes:
		if not record.get('command'):
			# البند 216: الموافقة تسري حتى الإقلاع التالي، فلا يتكرر السؤال لكل رسالة.
			mute_order.mark_muted(record['user_id'], record['chat_id'], record['target_id'], None, record['message_id'])
		await mute_incoming.confirm_group(record)
	elif record and not record.get('command'):
		# البند 216: رفض متابعة كتم محفوظ يلغيه، فلا يرجع السؤال.
		await models.remove_muted_user_by_target(record['user_id'], record['chat_id'], record['target_id'])
		await mute_incoming.unmuted(record['user_id'], record['chat_id'], record['target_id'])


def register_mute_handlers(bot: Client) -> None:
	bot.add_event_handler(lambda e: mute_dashboard(e, bot), events.CallbackQuery(data=b'mute_dashboard'))
	bot.add_event_handler(lambda e: clear_all_muted(e, bot), events.CallbackQuery(data=b'mute_clear_all'))
	bot.add_event_handler(lambda e: remove_muted(e, bot), events.CallbackQuery(pattern=b'mute_remove_.*'))
	bot.add_event_handler(lambda e: group_confirm(e, bot, True), events.CallbackQuery(pattern=b'mute_group_yes_.*'))
	bot.add_event_handler(lambda e: group_confirm(e, bot, False), events.CallbackQuery(pattern=b'mute_group_no_.*'))
