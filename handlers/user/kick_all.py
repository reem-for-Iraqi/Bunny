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


async def handle_kickall(event, db_user_id):
	client = event.client
	chat = await event.get_chat()
	chat_id = event.chat_id

	if not isinstance(chat, (Channel, Chat)):
		return

	chat_name = getattr(chat, 'title', str(chat_id))

	try:
		me = await client.get_me()
		has_perm = await permitted(client, chat, me)
		if not has_perm:
			await send_notification(db_user_id, i18n.text(db_user_id, 'kickall.no_permission'))
			return
	except ChatAdminRequiredError:
		await send_notification(db_user_id, i18n.text(db_user_id, 'kickall.no_permission'))
		return
	except Exception as e:
		logging.error(f"Kickall permission check error: {e}")
		await send_notification(db_user_id, i18n.text(db_user_id, 'kickall.no_permission'))
		return

	status_msg = await send_notification(
		db_user_id,
		i18n.text(db_user_id, 'kickall.started', chat=chat_name)
	)

	kicked = 0
	skipped = 0

	try:
		participants = client.iter_participants(chat)
		total = await member_count(client, chat, getattr(chat, 'participants_count', None) or '?')
		me_id = me.id

		async for user in participants:
			if user.id == me_id or user.bot:
				skipped += 1
				continue

			try:
				await client.kick_participant(chat_id, user.id)
				kicked += 1
				if kicked % 10 == 0 and status_msg:
					try:
						await status_msg.edit(
							i18n.text(db_user_id, 'kickall.progress', chat=chat_name, kicked=kicked, total=total)
						)
					except Exception: pass
				await asyncio.sleep(0.5)
			except ChatAdminRequiredError:
				await finish(db_user_id, status_msg, i18n.text(db_user_id, 'kickall.stopped_report', chat=chat_name, kicked=kicked, total=total))
				return
			except UserAdminInvalidError:
				skipped += 1
			except FloodWaitError as e:
				await asyncio.sleep(e.seconds + 1)
				# البند 145: إعادة فحص الصلاحية قبل المحاولة الثانية، وفقدانها يوقف العملية بسبب واضح.
				try:
					allowed = await permitted(client, chat, me)
				except ChatAdminRequiredError:
					allowed = False
				if not allowed:
					await finish(db_user_id, status_msg, i18n.text(db_user_id, 'kickall.stopped_report', chat=chat_name, kicked=kicked, total=total))
					return
				try:
					await client.kick_participant(chat_id, user.id)
					kicked += 1
				except ChatAdminRequiredError:
					await finish(db_user_id, status_msg, i18n.text(db_user_id, 'kickall.stopped_report', chat=chat_name, kicked=kicked, total=total))
					return
				except UserAdminInvalidError:
					skipped += 1
				except Exception:
					skipped += 1
			except Exception:
				skipped += 1

		# R16: تعذّر القياس بعد التنفيذ يُعرض كقيمة غير متاحة، لا كتكرار للعدد الأول.
		after = await member_count(client, chat, "?")
		done_text = i18n.text(db_user_id, 'kickall.done', chat=chat_name, kicked=kicked, skipped=skipped, before=total, after=after)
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
		await finish(db_user_id, status_msg, i18n.text(db_user_id, 'kickall.stopped', chat=chat_name, kicked=kicked, skipped=skipped, total=total))
		raise
	except Exception as e:
		logging.error("Removal failed: %s", type(e).__name__)
		await finish(db_user_id, status_msg, i18n.text(db_user_id, 'kickall.error', error=type(e).__name__))
