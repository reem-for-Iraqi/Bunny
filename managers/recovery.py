import asyncio
import logging
import secrets
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from database import archive, db, exclusions, restore
from managers import backups, command_check, linking, list_notices, permissions, session_manager
from utils import localization as i18n
from utils import ui
from utils.kinds import Client

pending: dict[Any, Any] = {}
restarting: set[Any] = set()
maintenance = False
rescue = False

def discard() -> None:
	if pending:
		try:
			pending['folder'].cleanup()
		finally:
			pending.clear()

def expire() -> None:
	if pending and pending['expires'] <= time.monotonic() and not backups.lock.locked():
		discard()

async def preview(bot: Client, item: dict[str, Any] | None = None, message: Any = None) -> Any:
	if backups.lock.locked():
		raise RuntimeError('Busy')
	async with backups.lock:
		discard()
		backups.directory().mkdir(mode=0o700, parents=True, exist_ok=True)
		folder = tempfile.TemporaryDirectory(prefix='bunny-restore-', dir=backups.directory())
		path = Path(folder.name) / 'restore.bunny'
		try:
			if item:
				channel = await backups.target(bot, backups.state())
				await backups.get_file(bot, channel, item, path)
			elif not message or not message.document or not await bot.download_media(message, file=str(path)):
				raise ValueError('Missing document')
			_, files, members = await db.archive_job(archive.verify, path)
			pending.update(folder=folder, path=path, digest=await db.archive_job(archive.digest, path),
				token=secrets.token_hex(12), expires=time.monotonic()+900)
			return members, len(files), pending['token']
		except BaseException:
			folder.cleanup()
			raise

async def load_state() -> None:
	await db.open_pool()
	await permissions.load()
	await i18n.load_preferences()

async def resume() -> None:
	users = await db.fetchall('SELECT user_id FROM users WHERE is_approved=1 AND is_paused=0')
	for user in users:
		await session_manager.start_session(user[0])

async def confirm(token: str) -> bool | None:
	global maintenance
	if backups.lock.locked() or not pending or pending['expires'] <= time.monotonic() or token != pending['token']:
		raise ValueError('Expired')
	async with backups.lock:
		maintenance = True
		try:
			if session_manager.bot_client:
				await session_manager.bot_client.drain_members()
			await linking.close()
			return await install()
		finally:
			maintenance = False

async def install() -> Any:
	committed = False
	try:
		if not rescue:
			await asyncio.gather(*(session_manager.stop_session(uid) for uid in session_manager.tracked_users()))
			await list_notices.close()
			from handlers.user import draft_downloads
			await draft_downloads.stop_all()
			for uid in list(ui.user_states):
				ui.set_state(uid, None)
			exclusions.cache.clear()
			await db.close_pool()
		clean = await db.archive_job(restore.apply, pending['path'], pending['digest'], rescue)
		committed = True
	finally:
		try:
			discard()
		except OSError as exc:
			logging.warning('Restore staging cleanup failed: %s', type(exc).__name__)
			clean = False
		if not rescue:
			await reopen(committed)
	return clean

class RestartRequired(RuntimeError):
	"""Restore was committed but the service could not resume."""

async def reopen(committed: bool) -> None:
	try:
		if not committed and await db.archive_job(restore.reconcile) == 'blocked':
			raise ValueError('Restore state not verified')
		await load_state()
		await resume()
		if committed:
			await command_check.report()
	except Exception as exc:
		if committed:
			raise RestartRequired from exc
		if session_manager.bot_client:
			task = asyncio.create_task(restart(session_manager.bot_client))
			restarting.add(task)
			task.add_done_callback(restarting.discard)
		raise

async def restart(bot: Client) -> None:
	await bot.disconnect()

async def janitor() -> None:
	while True:
		await asyncio.sleep(60)
		expire()

def clean_staging() -> None:
	folder = backups.directory()
	if folder.exists():
		for path in (*folder.glob('bunny-save-????????'), *folder.glob('bunny-restore-????????')):
			if path.is_dir() and not path.is_symlink():
				try:
					shutil.rmtree(path)
				except OSError:
					logging.warning('Temporary backup cleanup failed')
