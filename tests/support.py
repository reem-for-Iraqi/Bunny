import asyncio
import os
import tempfile
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from database import db, models, vault, exclusions
from managers import process_manager
import config

class Case(IsolatedAsyncioTestCase):
	async def asyncSetUp(self):
		temp = tempfile.TemporaryDirectory()
		self.addCleanup(temp.cleanup)
		self.root = Path(temp.name)
		self.enterContext(patch.dict(os.environ, BUNNY_KEY_FILE=str(self.root / 'key')))
		self.enterContext(patch.multiple(config, OWNER_ID=1, DB_PATH=str(self.root / 'test.db'), MEMBER_PERMISSIONS=str(self.root / 'members.db'),
			TRANSFER_REMINDERS=str(self.root / 'reminders.json'), DELETE_BATCH_DELAY=0, DELETE_CONFIRM_WAIT=0))
		self.enterContext(patch.object(process_manager, 'blocked', set()))
		self.enterContext(patch.object(db, 'db_lock', asyncio.Lock()))
		vault.create_key()
		await db.init_db()
		await models.add_user(2, 'member')

	async def asyncTearDown(self):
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
