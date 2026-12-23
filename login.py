import asyncio
import os
from getpass import getpass
from telethon import TelegramClient
from telethon.sessions import StringSession
from database import db, models
import config

async def main():
	os.umask(0o077)
	await db.init_db()
	user_id = int(input("Telegram user ID: "))
	if not await models.allowed(user_id):
		return
	if await db.fetchone("SELECT 1 FROM sessions WHERE user_id = ?", (user_id,)):
		print("Account already linked or logout pending.")
		return
	client = TelegramClient(StringSession(), config.API_ID, config.API_HASH, device_model="Bunny")
	try:
		await client.start(phone=lambda: getpass("Phone: "), code_callback=lambda: getpass("Code: "), password=lambda: getpass("Password: "))
		me = await client.get_me()
		if me.id != user_id or me.bot or not await models.allowed(user_id):
			await client.log_out()
			return
		await models.save_session(user_id, client.session.save())
		print("Linked. Restart Bunny.")
	finally:
		await client.disconnect()

if __name__ == '__main__':
	asyncio.run(main())
