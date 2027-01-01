import asyncio
import os
import tempfile
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import config
from database import db, exclusions, models, restore, vault
from handlers import wiring
from managers import features, notices, process_manager

features.bind(wiring)


def clear_marker():
	for path in (restore.marker_path(), restore.legacy_path()):
		path.unlink(missing_ok=True)

class Case(IsolatedAsyncioTestCase):
	async def asyncSetUp(self):
		temp = tempfile.TemporaryDirectory()
		self.addCleanup(temp.cleanup)
		self.root = Path(temp.name)
		self.enterContext(patch.dict(os.environ, BUNNY_KEY_FILE=str(self.root / 'key')))
		self.enterContext(patch.multiple(config, OWNER_ID=1, DB_PATH=str(self.root / 'test.db'), MEMBER_PERMISSIONS=str(self.root / 'members.db'),
			TRANSFER_REMINDERS=str(self.root / 'reminders.json'), NOTICES=str(self.root / 'notices.json'), DELETE_BATCH_DELAY=0, DELETE_CONFIRM_WAIT=0))
		self.enterContext(patch.object(process_manager, 'blocked', set()))
		self.enterContext(patch.object(db, 'db_lock', asyncio.Lock()))
		# Direct deletion tests start after the question. The question itself has its own tests.
		self.enterContext(patch('handlers.user.delete.tasks.confirmed', self.proceed))
		self.enterContext(patch('handlers.user.upload_limits.free', lambda: 1 << 40))
		self.enterContext(patch.multiple('handlers.user.monitor_notices', latest={}, last_sent={}, heard={}, serving={}, NOTICE_GAP=0))
		self.enterContext(patch.multiple(notices, entries={}, state={'writer': None, 'dirty': False}))
		vault.create_key()
		await db.init_db()
		await models.add_user(2, 'member')

	async def proceed(self, *args):
		return True

	async def asyncTearDown(self):
		await notices.close()
		for uid in list(process_manager.active_processes):
			await process_manager.stop(uid)
		self.assertFalse(process_manager.active_processes)
		self.assertFalse(exclusions.cache)

	async def reach(self, condition):
		"""Wait for a state itself, never for a fixed time: disks and runners differ."""
		for _ in range(2000):
			if condition():
				return
			await asyncio.sleep(.005)
		self.fail('Timed out waiting for the expected state')
