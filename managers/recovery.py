import asyncio
import logging
import secrets
import shutil
import tempfile
import time
from pathlib import Path
from database import archive, db, restore, exclusions
from managers import backups, session_manager, list_notices, permissions
from utils import ui, localization as i18n

pending = {}
maintenance = False
rescue = False

def discard():
	if pending:
		pending['folder'].cleanup()
		pending.clear()

def expire():
	if pending and pending['expires'] <= time.monotonic() and not backups.lock.locked():
		discard()

async def preview(bot, item=None, message=None):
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

async def resume():
	await db.open_pool()
	await permissions.load()
	await i18n.load_preferences()
	users = await db.fetchall('SELECT user_id FROM users WHERE is_approved=1 AND is_paused=0')
	for user in users:
		await session_manager.start_session(user[0])

async def confirm(token):
	global maintenance
	if backups.lock.locked() or not pending or pending['expires'] <= time.monotonic() or token != pending['token']:
		raise ValueError('Expired')
	async with backups.lock:
		maintenance = True
		try:
			if not rescue:
				await asyncio.gather(*(session_manager.stop_session(uid) for uid in list(session_manager.workers)))
				await list_notices.close()
				for uid in list(ui.user_states):
					ui.set_state(uid, None)
				exclusions.cache.clear()
				await db.close_pool()
			await db.archive_job(restore.apply, pending['path'], pending['digest'], rescue)
		finally:
			try:
				try:
					discard()
				finally:
					if not rescue:
						try:
							await resume()
						except Exception:
							if session_manager.bot_client:
								asyncio.create_task(restart(session_manager.bot_client))
							raise
			finally:
				maintenance = False

async def restart(bot):
	await bot.disconnect()

async def janitor():
	while True:
		await asyncio.sleep(60)
		expire()

def clean_staging():
	folder = backups.directory()
	if folder.exists():
		for path in (*folder.glob('bunny-save-????????'), *folder.glob('bunny-restore-????????')):
			if path.is_dir() and not path.is_symlink():
				try:
					shutil.rmtree(path)
				except OSError:
					logging.warning('Temporary backup cleanup failed')
