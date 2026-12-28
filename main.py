import asyncio
import os
from pathlib import Path

if __name__ == '__main__':
	from utils.setup_env import configure
	first_install = configure(automatic=True)

from handlers.owner import advanced
from managers import health, recovery, backups, permissions
from utils import logger
from managers.access import register_access
from managers.keywords import conflicts
import logging
from telethon import TelegramClient

import config
from database import db, models
from utils import localization as i18n
from utils.logger import setup_logging
from managers import session_manager, startup, list_notices, profile, linking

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

async def main(*, local_only=False):
	os.umask(0o077)
	if Path(config.DB_PATH).exists() and not Path(config.DB_PATH).stat().st_size:
		raise SystemExit('Empty database. Check storage before starting.')
	recovery.rescue = not Path(config.DB_PATH).exists() and bool(os.getenv('BACKUP_PASSWORD'))
	if recovery.rescue:
		setup_logging()
		from database import vault
		vault.cipher()
		incident = None
	else:
		incident = await startup.initialize(setup_logging)
		if incident is None:
			raise SystemExit(1)
		await db.open_pool()
		await permissions.load()
		await i18n.load_preferences()
	await db.complete(recovery.clean_staging)
	bot = TelegramClient('bot_session', config.API_ID, config.API_HASH, sequential_updates=True)
	jobs = []
	try:
		await bot.start(bot_token=config.BOT_TOKEN)
		session_manager.bot_client = bot
		if not recovery.rescue:
			register_access(bot)
		advanced.register(bot)
		jobs.append(asyncio.create_task(recovery.janitor()))
		if not recovery.rescue:
			register(bot, local_only=local_only)
			if config.OWNER_ID and conflicts(await models.get_commands()):
				await bot.send_message(config.OWNER_ID, i18n.text(config.OWNER_ID, 'owner.conflict'))
			await recovery.resume()
			if not bot.is_connected():
				raise ConnectionError
			await incident.recovered()
			jobs.extend(asyncio.create_task(job) for job in (health.monitor(), health.network(bot), backups.scheduler(bot), profile.sync(bot)))
		logging.info("Bunny is running")
		await bot.run_until_disconnected()
	finally:
		for task in jobs:
			task.cancel()
		await asyncio.gather(*jobs, *list(advanced.jobs), return_exceptions=True)
		await asyncio.gather(*(session_manager.stop_session(uid) for uid in list(session_manager.workers)))
		await linking.close()
		await list_notices.close()
		recovery.discard()
		await bot.disconnect()
		await db.close_pool()

def register(bot, *, local_only=False):
	register_start_handler(bot)
	register_auth_handlers(bot, local_only=local_only)
	register_settings_handlers(bot)
	register_lists_handlers(bot)
	register_owner_handlers(bot)
	register_commands_handlers(bot)
	register_mute_handlers(bot)
	register_block_transfer_handlers(bot)
	register_report_handlers(bot)
	register_monitor_handlers(bot)

def run(first_install, *, local_only=False):
	try:
		if first_install:
			from prepare import prepare
			asyncio.run(prepare(True))
		asyncio.run(main(local_only=local_only))
	finally:
		logger.close()

if __name__ == '__main__':
	run(first_install)
