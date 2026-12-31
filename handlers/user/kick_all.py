import asyncio
import logging
from telethon.tl.types import Channel, Chat
from telethon.errors import ChatAdminRequiredError, UserAdminInvalidError, FloodWaitError
from telethon import Button
from utils import localization as i18n
from utils.ui import send_notification

async def finish(user_id, status, text):
	if status:
		try:
			buttons = [[Button.inline(i18n.text(user_id, 'delete.close_btn'), b'close_notif')]]
			await status.edit(text, buttons=buttons)
			return
		except Exception:
			pass
	await send_notification(user_id, text)

async def permitted(client, chat, me):
	# البند 145: فحص واحد للصلاحية قبل البدء وقبل المحاولة الثانية.
	perms = await client.get_permissions(chat, me)
	return perms.is_creator or getattr(perms, 'ban_users', False)


async def member_count(client, chat, fallback):
	# البند 145: يُقرأ العدد قبل التنفيذ وبعد التقرير بالأرقام.
	try:
		entity = await client.get_entity(chat)
	except Exception:
		return fallback
	count = getattr(entity, 'participants_count', None)
	return count if isinstance(count, int) and count >= 0 else fallback


async def progress(status_msg, db_user_id, chat_name, kicked, total):
	# R17: تحديث الشاشة كل عشرة، وفشل التحديث لا يوقف الطرد.
	if not status_msg or kicked % 10:
		return
	try:
		await status_msg.edit(i18n.text(db_user_id, "kickall.progress", chat=chat_name, kicked=kicked, total=total))
	except Exception:
		pass


async def stopped(db_user_id, status_msg, chat_name, kicked, total):
	await finish(db_user_id, status_msg, i18n.text(db_user_id, "kickall.stopped_report", chat=chat_name, kicked=kicked, total=total))


async def allowed(client, chat, me):
	# R17: فشل قراءة الصلاحية أو سحبها يعني لا صلاحية.
	try:
		return await permitted(client, chat, me)
	except Exception:
		return False


async def permission_entry(db_user_id, client, chat):
	# R17: فحص واحد قبل البدء؛ الفشل يرسل رسالة المنع ولا يبدأ شيئاً.
	try:
		me = await client.get_me()
		has_perm = await permitted(client, chat, me)
	except Exception as exc:
		if not isinstance(exc, ChatAdminRequiredError):
			logging.error("Kickall permission check error: %s", type(exc).__name__)
		await send_notification(db_user_id, i18n.text(db_user_id, "kickall.no_permission"))
		return None
	if not has_perm:
		await send_notification(db_user_id, i18n.text(db_user_id, "kickall.no_permission"))
		return None
	return me


async def kick_one(client, chat, me, chat_id, user):
	# R17: محاولة واحدة، ثم انتظار FloodWait وإعادة فحص الصلاحية قبل المحاولة الثانية.
	try:
		await client.kick_participant(chat_id, user.id)
		return "kicked"
	except ChatAdminRequiredError:
		return "stopped"
	except UserAdminInvalidError:
		return "skipped"
	except FloodWaitError as exc:
		await asyncio.sleep(exc.seconds + 1)
	except Exception:
		return "skipped"
	if not await allowed(client, chat, me):
		return "stopped"
	try:
		await client.kick_participant(chat_id, user.id)
		return "retried"
	except ChatAdminRequiredError:
		return "stopped"
	except Exception:
		return "skipped"


async def handle_kickall(event, db_user_id):
	client = event.client
	chat = await event.get_chat()
	chat_id = event.chat_id

	if not isinstance(chat, (Channel, Chat)):
		return

	chat_name = getattr(chat, "title", str(chat_id))
	me = await permission_entry(db_user_id, client, chat)
	if me is None:
		return

	status_msg = await send_notification(db_user_id, i18n.text(db_user_id, "kickall.started", chat=chat_name))

	kicked = 0
	skipped = 0

	try:
		participants = client.iter_participants(chat)
		total = await member_count(client, chat, getattr(chat, "participants_count", None) or "?")
		me_id = me.id

		async for user in participants:
			if user.id == me_id or user.bot:
				skipped += 1
				continue
			result = await kick_one(client, chat, me, chat_id, user)
			if result == "stopped":
				await stopped(db_user_id, status_msg, chat_name, kicked, total)
				return
			if result == "skipped":
				skipped += 1
				continue
			kicked += 1
			await progress(status_msg, db_user_id, chat_name, kicked, total)
			if result == "kicked":
				await asyncio.sleep(0.5)

		after = await member_count(client, chat, "?")
		done_text = i18n.text(db_user_id, "kickall.done", chat=chat_name, kicked=kicked, skipped=skipped, before=total, after=after)
		await finish(db_user_id, status_msg, done_text)
	except asyncio.CancelledError:
		from managers.process_manager import silent
		if asyncio.current_task() in silent:
			if status_msg:
				try:
					await status_msg.delete()
				except Exception as exc:
					logging.debug("Cleanup failed: %s", type(exc).__name__)
			raise
		await finish(db_user_id, status_msg, i18n.text(db_user_id, "kickall.stopped", chat=chat_name, kicked=kicked, skipped=skipped, total=total))
		raise
	except Exception as e:
		logging.error("Removal failed: %s", type(e).__name__)
		await finish(db_user_id, status_msg, i18n.text(db_user_id, 'kickall.error', error=type(e).__name__))
