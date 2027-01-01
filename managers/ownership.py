"""تذكيرات الملكية (117–123 و125): مهمة واحدة لكل حساب، وحالة دائمة مستقلة عن القاعدة والنسخ الاحتياطية."""
import asyncio
import logging
import secrets
import sqlite3
from typing import Any

from telethon import events, types

import config
from database import db, models
from managers import ownership_check, ownership_notice, ownership_store, permissions, process_manager
from utils import localization as i18n
from utils.kinds import Client, Event

PERIOD = 30
CONFIRM_SECONDS = 2

tasks: dict[Any, Any] = {}
wakes: dict[Any, Any] = {}
confirmations: set[Any] = set()


async def add(uid: int, chat: Any, former: int, person: Any, date: Any) -> str:
	await ownership_store.ready()
	async with ownership_store.gate(uid):
		account = ownership_store.users.setdefault(uid, dict(notice=None, items={}))
		# نقل جديد لنفس المحادثة يعني أن الواقعة السابقة انتهت، فلا يتكرر تذكيرها.
		for token in [key for key, item in account['items'].items() if item['chat'] == chat.id]:
			del account['items'][token]
		token = secrets.token_hex(8)
		person = person if isinstance(person, types.User) and not person.min and person.id == former else None
		account['items'][token] = dict(chat=chat.id, hash=chat.access_hash, kind='channel' if chat.broadcast else 'group',
			name=chat.title, at=int(date.timestamp()), former=former, former_hash=person and person.access_hash,
			acted=False, complete=False, hold=False)
		ownership_notice.working.add(token)
		ownership_store.views.setdefault(uid, {})[token] = dict(link=ownership_check.public_name(chat), former=ownership_check.contact_name(person))
		await ownership_store.save()
	return token


async def settle(uid: int, token: str, acted: bool, complete: bool) -> None:
	ownership_notice.working.discard(token)
	async with ownership_store.gate(uid):
		item = ownership_store.users.get(uid, {}).get('items', {}).get(token)
		if item is None:
			return
		item.update(acted=acted, complete=complete)
		await ownership_store.save()
	start(uid, now=True)


def start(uid: int, *, now: bool = False) -> None:
	"""تشغيل مهمة الحساب إن كانت له وقائع، أو إيقاظ القائمة منها عند وصول واقعة."""
	if not ownership_store.users.get(uid, {}).get('items'):
		return
	task = tasks.get(uid)
	if task is None or task.done() or task.cancelling():
		wakes[uid] = asyncio.Event()
		task = tasks[uid] = asyncio.create_task(run(uid))
		# سحب صلاحية الحماية يوقف المهمة بالمسار المشترك نفسه.
		process_manager.features_by_task[task] = ('transfer',)
		process_manager.task_owners[task] = uid
		task.add_done_callback(lambda done: finished(uid, done))
	if now:
		wakes[uid].set()


def finished(uid: int, task: asyncio.Task[Any]) -> None:
	if tasks.get(uid) is task:
		tasks.pop(uid)
		wakes.pop(uid, None)


async def resume(uid: int) -> None:
	await ownership_store.ready()
	start(uid)


async def resume_members() -> None:
	await ownership_store.ready()
	for uid in list(ownership_store.users):
		if uid != config.OWNER_ID:
			start(uid)


async def halt(uid: int) -> None:
	task = tasks.pop(uid, None)
	wakes.pop(uid, None)
	if task and not task.done():
		task.cancel()
		await asyncio.gather(task, return_exceptions=True)
	ownership_store.views.pop(uid, None)
	ownership_notice.no_profile.discard(uid)


async def suspend(uid: int) -> None:
	# الإيقاف يعلّق التذكير ويحفظه. بعد إزالة العضوية يلزم إثبات الملكية قبل الاستئناف.
	await halt(uid)
	await ownership_store.ready()
	if uid not in ownership_store.users:
		return
	try:
		user = await models.get_user(uid)
		if user and user['is_approved']:
			return
	except Exception as exc:
		# عند جهل حالة العضوية يُطلب إثبات الملكية احتياطًا، ولا يتعطل إيقاف الجلسة.
		logging.warning('Ownership membership unknown: %s', type(exc).__name__)
	async with ownership_store.gate(uid):
		for item in ownership_store.users[uid]['items'].values():
			item['hold'] = True
		await ownership_store.save()


async def forget(uid: int) -> bool:
	"""تسجيل الخروج أو حذف العضو مع بياناته. يعيد False إذا لم يثبت الحذف من القرص."""
	await halt(uid)
	await ownership_store.ready()
	async with ownership_store.gate(uid):
		account = ownership_store.users.pop(uid, None)
		if account:
			await ownership_notice.erase(uid, account['notice'])
			if not await ownership_store.save():
				# تُحفظ في الذاكرة حتى تحذفها المحاولة التالية.
				ownership_store.users[uid] = account
				return False
	return ownership_store.writable


async def eligible(uid: int) -> bool | sqlite3.Row | None:
	if uid in process_manager.blocked or not permissions.allowed(uid, 'transfer'):
		return False
	return await db.fetchone('''SELECT 1 FROM users JOIN settings USING(user_id) JOIN sessions USING(user_id)
		WHERE user_id=? AND is_approved=1 AND is_paused=0 AND is_active=1 AND logout_pending=0''', (uid,))


async def pause(uid: int) -> bool:
	event = wakes[uid]
	try:
		await asyncio.wait_for(event.wait(), PERIOD)
	except TimeoutError:
		return False
	event.clear()
	return True


async def run(uid: int) -> None:
	# طلب إيقاف تزامن مع خطأ من القاعدة يصل كخطأ فقط، فيُفحص الإيقاف نفسه قبل كل دورة.
	task = asyncio.current_task()
	while not task.cancelling():
		# الواقعة الجديدة أُثبتت ملكيتها قبل لحظات، فيُرسل تنبيهها دون فحص آخر.
		new = await pause(uid)
		try:
			if not await eligible(uid):
				return
			if not new:
				await ownership_check.inspect(uid)
			if not await ownership_notice.deliver(uid):
				return
		except Exception as exc:
			logging.warning('Ownership reminder delayed: %s', type(exc).__name__)


async def acknowledge(event: Event, bot: Client) -> None:
	uid = event.sender_id
	token = event.data.decode().removeprefix('transfer_ok_')
	try:
		await event.answer()
	except Exception as exc:
		logging.warning('Ownership button answer failed: %s', type(exc).__name__)
	await ownership_store.ready()
	async with ownership_store.gate(uid):
		account = ownership_store.users.get(uid, {})
		known = account.get('items', {}).pop(token, None)
		current = account.get('notice')
		if known and account['items']:
			await ownership_store.save()
			if current:
				await ownership_notice.post(uid, bot.edit_message, current)
		elif known:
			await ownership_notice.drop(uid)
	if event.message_id != current:
		# زر من إشعار أقدم لم يُحذف.
		await ownership_notice.erase(uid, event.message_id)
	if not known:
		return
	if uid not in ownership_store.users:
		await halt(uid)
	task = asyncio.create_task(confirm(uid, bot))
	confirmations.add(task)
	task.add_done_callback(confirmations.discard)


async def confirm(uid: int, bot: Client) -> None:
	try:
		message = await bot.send_message(uid, i18n.text(uid, 'block_transfer.stopped'), parse_mode=None, silent=True)
	except Exception as exc:
		logging.warning('Ownership confirmation not sent: %s', type(exc).__name__)
		return
	await asyncio.sleep(CONFIRM_SECONDS)
	await ownership_notice.erase(uid, message.id)


def register(bot: Client) -> None:
	bot.add_event_handler(lambda e: acknowledge(e, bot), events.CallbackQuery(pattern=rb'transfer_ok_[0-9a-f]{16}$'))
