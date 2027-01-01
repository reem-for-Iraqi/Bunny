import asyncio
import os
import signal
from pathlib import Path

if __name__ == '__main__':
	from utils.setup_env import configure
	first_install = configure(automatic=True)

from handlers.owner import advanced
from managers import health, recovery, backups, client_events
from utils import logger
from managers.access import register_access
from managers.keywords import conflicts
import logging
from managers.access import OrderedBot as TelegramClient

import config
from database import db, models
from utils import localization as i18n
from utils.logger import setup_logging
from managers import session_manager, startup, list_notices, profile, linking, ownership, watchdog

from handlers.common.start import register_start_handler
from handlers.common import guide, pages
from handlers.user.auth import register_auth_handlers
from handlers.user.settings import register_settings_handlers
from handlers.user.lists import register_lists_handlers
from handlers.owner.members import register_owner_handlers
from handlers.owner.commands import register_commands_handlers
from handlers.user.mute import register_mute_handlers
from handlers.user.block_transfer import register_block_transfer_handlers
from handlers.user import monitor
from handlers.user.report.handlers import register_report_handlers
from handlers.user.monitor import register_monitor_handlers
from handlers.user import confirmation, redo

def recovery_mode():
	path = Path(config.DB_PATH)
	if path.exists():
		if not path.is_file() or not path.stat().st_size:
			raise SystemExit('Empty database. Check storage before starting.')
		return False
	if os.getenv('BACKUP_PASSWORD'):
		return True
	raise SystemExit('Missing database. Restore the original database or explicitly initialize a new one with prepare.py.')

async def main():
	os.umask(0o077)
	recovery.rescue = recovery_mode()
	if recovery.rescue:
		setup_logging()
		from database import vault
		vault.cipher()
		incident = None
	else:
		incident = await startup.initialize(setup_logging)
		if incident is None:
			raise SystemExit(1)
		await recovery.load_state()
		await startup.sweep_media()
	await db.complete(recovery.clean_staging)
	bot = TelegramClient('bot_session', config.API_ID, config.API_HASH, sequential_updates=False)
	jobs = []
	guard = watchdog.Watchdog()
	try:
		await bot.start(bot_token=config.BOT_TOKEN)
		client_events.bot_id = (await bot.get_me()).id
		session_manager.bot_client = bot
		if not recovery.rescue:
			register_access(bot)
		advanced.register(bot)
		jobs.append(asyncio.create_task(recovery.janitor()))
		if not recovery.rescue:
			register(bot)
			if config.OWNER_ID and conflicts(await models.get_commands()):
				await bot.send_message(config.OWNER_ID, i18n.text(config.OWNER_ID, 'owner.conflict'))
			await recovery.resume()
			if not bot.is_connected():
				raise ConnectionError
			await incident.recovered()
			jobs.extend(asyncio.create_task(job) for job in (health.monitor(), health.network(bot), backups.scheduler(bot), profile.sync(bot), monitor.names(bot)))
			await watchdog.report()
		guard.start()
		logging.info("Bunny is running")
		await serve(bot)
	finally:
		guard.stop()
		await shutdown(bot, jobs)

async def serve(bot):
	loop = asyncio.get_running_loop()
	service = asyncio.current_task()
	if os.name != 'nt':
		loop.add_signal_handler(signal.SIGTERM, service.cancel)
	try:
		await asyncio.shield(bot.run_until_disconnected())
	except asyncio.CancelledError:
		logging.info('Shutdown requested')
	finally:
		if os.name != 'nt':
			loop.remove_signal_handler(signal.SIGTERM)

async def shutdown(bot, jobs, *, grace=15, budget=35):
	bot.closing = True
	clock = asyncio.get_running_loop().time
	started = clock()
	try:
		late = await drain(bot, jobs, min(grace, budget * .2), started + budget * .3)
		await phase('sessions', cleanup_sessions(), started + budget * .7)
		await phase('disconnect', bot.disconnect(), started + budget * .8)
		# A cancelled archive worker may still be completing a protected disk write.
		if late:
			_, unfinished = await asyncio.wait(late, timeout=max(0, started + budget * .9 - clock()))
			for task in unfinished:
				task.cancel()
			# البند 152: حد أعلى صريح لانتظار المهام المتأخرة، ويُسجَّل اسم ما لم ينته.
			_, stubborn = await asyncio.wait(late, timeout=max(0, min(2, started + budget - clock())))
			for task in stubborn:
				logging.error('Shutdown unfinished: %s', task.get_name())
			await asyncio.gather(*(late - stubborn), return_exceptions=True)
		recovery.discard()
	finally:
		session_manager.bot_client = None
		client_events.bot_id = None
		await phase('database', db.close_pool(), started + budget)

async def phase(name, work, deadline):
	try:
		async with asyncio.timeout_at(deadline):
			await work
	except Exception as exc:
		logging.error('Shutdown %s: %s', name, type(exc).__name__)

async def cleanup_sessions():
	from handlers.user import draft_downloads
	await draft_downloads.stop_all()
	await asyncio.gather(linking.close(), list_notices.close(),
		*(session_manager.stop_session(uid) for uid in session_manager.tracked_users()),
		return_exceptions=True)

async def drain(bot, jobs, grace, deadline):
	for task in jobs:
		task.cancel()
	pending = set(advanced.jobs) | set(bot.active.values())
	if pending:
		_, remaining = await asyncio.wait(pending, timeout=grace)
		for task in remaining:
			task.cancel()
	all_jobs = set(jobs) | pending
	if not all_jobs:
		return set()
	done, late = await asyncio.wait(all_jobs, timeout=max(0, deadline - asyncio.get_running_loop().time()))
	await asyncio.gather(*done, return_exceptions=True)
	if late:
		logging.warning('Shutdown waiting for %d protected jobs', len(late))
	return late

def register(bot):
	register_start_handler(bot)
	guide.register(bot)
	register_auth_handlers(bot)
	register_settings_handlers(bot)
	register_lists_handlers(bot)
	register_owner_handlers(bot)
	register_commands_handlers(bot)
	register_mute_handlers(bot)
	register_block_transfer_handlers(bot)
	ownership.register(bot)
	register_report_handlers(bot)
	register_monitor_handlers(bot)
	confirmation.register(bot)
	redo.register(bot)
	pages.register(bot)

def run(first_install):
	try:
		from utils.setup_env import prepare_storage
		from database import restore
		if restore.read_marker() is not None:
			asyncio.run(startup.restore_report())
		prepare_storage(first_install)
		asyncio.run(main())
	finally:
		logger.close()

if __name__ == '__main__':
	run(first_install)
