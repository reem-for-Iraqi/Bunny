import asyncio
import os
from managers.access import register_access
from managers.keywords import conflicts
import logging
from telethon import TelegramClient

import config
from database import db, models
from utils import localization as i18n
from utils.logger import setup_logging
from managers import session_manager, startup, list_notices, profile

from handlers.common.start import register_start_handler
from handlers.user.auth import register_auth_handlers
from handlers.user.settings import register_settings_handlers
from handlers.user.lists import register_lists_handlers
from handlers.owner.members import register_owner_handlers
from handlers.owner.commands import register_commands_handlers
from handlers.user.mute import register_mute_handlers
from handlers.user.block_transfer import register_block_transfer_handlers
from handlers.user.report.handlers import register_report_handlers
from handlers.user.monitor import register_monitor_handlers

async def main():
	os.umask(0o077)
	incident = await startup.initialize(setup_logging)
	if incident is None:
		raise SystemExit(1)
	await i18n.load_preferences()
	
	bot = TelegramClient('bot_session', config.API_ID, config.API_HASH, sequential_updates=True)
	
	await bot.start(bot_token=config.BOT_TOKEN)
	session_manager.bot_client = bot

	register_access(bot)
	register_start_handler(bot)
	register_auth_handlers(bot)
	register_settings_handlers(bot)
	register_lists_handlers(bot)
	register_owner_handlers(bot)
	register_commands_handlers(bot)
	register_mute_handlers(bot)
	register_block_transfer_handlers(bot)
	register_report_handlers(bot)
	register_monitor_handlers(bot)

	try:
		if config.OWNER_ID and conflicts(await models.get_commands()):
			await bot.send_message(config.OWNER_ID, i18n.text(config.OWNER_ID, 'owner.conflict'))
		users = await db.fetchall("SELECT user_id FROM users WHERE is_approved = 1 AND is_paused = 0")
		for user in users:
			await session_manager.start_session(user[0])
		if not bot.is_connected():
			raise ConnectionError
		await incident.recovered()
		await profile.sync(bot)
		logging.info("Bunny is running...")
		await bot.run_until_disconnected()
	finally:
		for user_id in list(session_manager.workers):
			await session_manager.stop_session(user_id)
		await list_notices.close()
		await bot.disconnect()

if __name__ == '__main__':
	asyncio.run(main())
