import asyncio
import logging
from telethon.tl.types import Channel, Chat
from telethon.errors import ChatAdminRequiredError, UserAdminInvalidError, FloodWaitError
from telethon import Button
from utils import localization as i18n
from utils.ui import send_notification

async def handle_kickall(event, db_user_id):
	client = event.client
	chat = await event.get_chat()
	chat_id = event.chat_id

	if not isinstance(chat, (Channel, Chat)):
		return

	chat_name = getattr(chat, 'title', str(chat_id))

	try:
		me = await client.get_me()
		perms = await client.get_permissions(chat, me)
		
		has_perm = perms.is_creator or getattr(perms, 'ban_users', False)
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
		total = getattr(chat, 'participants_count', None) or '?'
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
				await send_notification(db_user_id, i18n.text(db_user_id, "kickall.no_permission"))
				return
			except UserAdminInvalidError:
				skipped += 1
			except FloodWaitError as e:
				await asyncio.sleep(e.seconds + 1)
				try:
					await client.kick_participant(chat_id, user.id)
					kicked += 1
				except Exception:
					skipped += 1
			except Exception:
				skipped += 1

		done_text = i18n.text(db_user_id, 'kickall.done', chat=chat_name, kicked=kicked, skipped=skipped)
		if status_msg:
			try:
				buttons = [[Button.inline(i18n.text(db_user_id, 'delete.close_btn'), b'close_notif')]]
				await status_msg.edit(done_text, buttons=buttons)
			except Exception:
				await send_notification(db_user_id, done_text)
		else:
			await send_notification(db_user_id, done_text)

	except asyncio.CancelledError:
		await send_notification(db_user_id, i18n.text(db_user_id, 'kickall.stopped', chat=chat_name, kicked=kicked, skipped=skipped))
		raise
	except Exception as e:
		logging.error(f"Kickall error for user {db_user_id}: {e}")
		error_text = i18n.text(db_user_id, 'kickall.error', error=str(e))
		try:
			if status_msg:
				buttons = [[Button.inline(i18n.text(db_user_id, 'delete.close_btn'), b'close_notif')]]
				await status_msg.edit(error_text, buttons=buttons)
			else:
				await send_notification(db_user_id, error_text)
		except Exception: pass
