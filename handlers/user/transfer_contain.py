"""البنود 117–123 و125: احتواء وقائي بديل عن الحذف، يبقي المحادثة ومحتواها وأعضاءها."""
import asyncio
import logging
from collections.abc import Callable
from typing import Any

from telethon import errors, functions, types, utils

from managers import ownership
from utils.kinds import Client

REQUEST_TIMEOUT = 15
STEP_TIMEOUT = 60
FLOOD_LIMIT = 20
SCHEDULED_BATCH = 100
# view_messages مستثنى حتى يبقى السجل ظاهرًا للأعضاء.
LOCKED = (
	'send_messages', 'send_media', 'send_stickers', 'send_gifs', 'send_games', 'send_inline', 'embed_links',
	'send_polls', 'change_info', 'invite_users', 'pin_messages', 'manage_topics', 'send_photos', 'send_videos',
	'send_roundvideos', 'send_audios', 'send_voices', 'send_docs', 'send_plain', 'edit_rank', 'send_reactions',
	'manage_linked_peers',
)
# منع الإرسال العام يشمل أنواعه، فيكفي التحقق منه ومن صلاحيات الإدارة.
REQUIRED = ('send_messages', 'change_info', 'invite_users', 'pin_messages')


async def patient(call: Any) -> Any:
	# انتظار تيليجرام يعني أن الطلب لم يُنفّذ، فإعادته آمنة. المهلة ملتبسة فلا تُعاد.
	try:
		return await asyncio.wait_for(call(), REQUEST_TIMEOUT)
	except errors.FloodWaitError as exc:
		if exc.seconds > FLOOD_LIMIT:
			raise
		await asyncio.sleep(exc.seconds + 1)
	return await asyncio.wait_for(call(), REQUEST_TIMEOUT)


async def administrators(client: Client, channel: Any, owner: int) -> list[Any]:
	people = await patient(lambda: client.get_participants(channel, filter=types.ChannelParticipantsAdmins()))
	return [person for person in people if person.id != owner]


def demotion(channel: Any, person: Any) -> Any:
	return functions.channels.EditAdminRequest(channel, utils.get_input_user(person), types.ChatAdminRights(), rank='')


async def demote(client: Client, chat: Any, owner: int, former: int, progress: list[Any]) -> bool:
	channel = utils.get_input_channel(chat)
	people = await administrators(client, channel, owner)
	for person in sorted(people, key=lambda item: item.id != former):
		try:
			await patient(lambda person=person: client(demotion(channel, person)))
			progress.append('demote')
		except Exception as exc:
			logging.warning('Transfer containment demotion failed: %s', type(exc).__name__)
	return not people or not await administrators(client, channel, owner)


async def scheduled(client: Client, peer: Any) -> list[int]:
	found = await patient(lambda: client(functions.messages.GetScheduledHistoryRequest(peer, 0)))
	return [message.id for message in found.messages]


async def cancel_scheduled(client: Client, chat: Any, owner: int, former: int, progress: list[Any]) -> bool:
	peer = utils.get_input_peer(chat)
	ids = await scheduled(client, peer)
	for start in range(0, len(ids), SCHEDULED_BATCH):
		query = functions.messages.DeleteScheduledMessagesRequest(peer, ids[start:start + SCHEDULED_BATCH])
		try:
			await patient(lambda query=query: client(query))
			progress.append('scheduled')
		except Exception as exc:
			logging.warning('Transfer containment scheduled cleanup failed: %s', type(exc).__name__)
	return not ids or not await scheduled(client, peer)


async def lock_members(client: Client, chat: Any, owner: int, former: int, progress: list[Any]) -> bool:
	rights = types.ChatBannedRights(until_date=None, **dict.fromkeys(LOCKED, True))
	query = functions.messages.EditChatDefaultBannedRightsRequest(utils.get_input_peer(chat), rights)
	try:
		await patient(lambda: client(query))
		progress.append('lock')
	except Exception as exc:
		# مقفلة أصلًا أو تعذّر الطلب. القراءة التالية هي التي تحسم.
		logging.warning('Transfer containment lock failed: %s', type(exc).__name__)
	full = await patient(lambda: client(functions.channels.GetFullChannelRequest(utils.get_input_channel(chat))))
	current = next((item for item in full.chats if item.id == chat.id), None)
	active = getattr(current, 'default_banned_rights', None)
	required = REQUIRED + (('manage_topics',) if chat.forum else ())
	# التعزيز قد يعفي بعض الأعضاء من القيود، فلا يُعد القفل كاملًا مع وجوده.
	return all(getattr(active, name, False) for name in required) and not full.full_chat.boosts_unrestrict


async def step(work: Callable[..., Any], client: Client, chat: Any, owner: int, former: int | None) -> tuple[bool, bool]:
	progress: list[Any] = []
	complete = False
	try:
		async with asyncio.timeout(STEP_TIMEOUT):
			complete = await work(client, chat, owner, former, progress)
	except Exception as exc:
		logging.warning('Transfer containment %s incomplete: %s', work.__name__, type(exc).__name__)
	return bool(progress), complete


async def contain(client: Client, chat: Any, owner: int, former: int | None = None) -> tuple[bool, bool]:
	"""يعيد هل نُفّذ شيء، وهل ثبت اكتمال كل الإجراءات."""
	work = [demote, cancel_scheduled]
	if chat.megagroup:
		work.append(lock_members)
	results = await asyncio.gather(*(step(item, client, chat, owner, former) for item in work))
	return any(acted for acted, _ in results), all(complete for _, complete in results)


async def protect(client: Client, chat: Any, owner: int, proof: tuple[int, Any], date: Any) -> None:
	# تُحفظ الواقعة قبل الإجراءات، فإعادة التشغيل تستأنف التذكير وحده ولا تكرر الاحتواء.
	former, person = proof
	token = await ownership.add(owner, chat, former, person, date)
	acted = complete = False
	try:
		acted, complete = await contain(client, chat, owner, former)
	finally:
		await ownership.settle(owner, token, acted, complete)
