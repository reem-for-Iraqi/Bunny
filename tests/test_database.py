import sqlite3
from contextlib import closing, chdir
from pathlib import Path
from unittest.mock import patch
from cryptography.exceptions import InvalidTag
from database import models, db, vault
from tests.support import Case
import config

class Storage(Case):
	async def test_session_label_upgrade(self):
		old = vault.encrypt(2, 'demo').replace(vault.prefix, 'previous:v1:', 1)
		await db.execute("INSERT INTO sessions VALUES (2, ?, 0)", (old,))
		await db.init_db()
		await db.init_db()
		self.assertEqual(await models.get_session(2), 'demo')
		row = await db.fetchone('SELECT session_string FROM sessions WHERE user_id = 2')
		self.assertTrue(row[0].startswith(vault.prefix))

	async def test_legacy(self):
		await db.execute("INSERT INTO sessions VALUES (2, 'demo', 0)")
		await db.execute("ALTER TABLE commands DROP COLUMN delete_end_keyword")
		await models.update_commands(start_keyword='قديم')
		await db.init_db()
		await db.init_db()
		self.assertEqual(await models.get_session(2), 'demo')
		self.assertTrue((await db.fetchone('SELECT session_string FROM sessions'))[0].startswith(vault.prefix))
		self.assertEqual((await models.get_commands())['start_keyword'], 'قديم')
		self.assertEqual((await models.get_commands())['delete_end_keyword'], 'delend')
		files = list((self.root / 'backups').glob('*.sealed'))
		self.assertEqual(len(files), 1)
		from database import snapshots
		self.assertNotIn(b'demo', files[0].read_bytes())
		with closing(sqlite3.connect(':memory:')) as saved:
			saved.deserialize(snapshots.read(files[0]))
			self.assertEqual(saved.execute('SELECT session_string FROM sessions').fetchone()[0], 'demo')

	async def test_key(self):
		await models.save_session(2, 'demo')
		key = vault.key_path().read_bytes()
		with self.assertRaises(FileExistsError):
			vault.create_key()
		vault.key_path().write_bytes(bytes(32))
		with self.assertRaises(InvalidTag):
			await db.init_db()
		vault.key_path().write_bytes(key)
		self.assertEqual(await models.get_session(2), 'demo')
		with self.assertRaises(InvalidTag):
			vault.decrypt(1, vault.encrypt(2, 'demo'))

	async def test_rollback(self):
		await db.execute('ALTER TABLE commands DROP COLUMN delete_end_keyword')
		from database import migration
		def fail(conn):
			if conn.execute('PRAGMA database_list').fetchone()[2] == config.DB_PATH:
				raise ValueError
		with patch.object(migration, 'check', fail), self.assertRaises(ValueError):
			await db.init_db()
		self.assertNotIn('delete_end_keyword', await models.get_commands())

	async def test_membership(self):
		await models.save_session(2, 'old')
		await models.update_settings(2, interval_ms=1234)
		for values in [(1, 1), (0, 0)]:
			await db.execute('UPDATE users SET is_paused=?, is_approved=? WHERE user_id=2', values)
			self.assertFalse(await models.allowed(2))
			await models.add_user(2)
			self.assertEqual(await models.get_session(2), 'old')
			self.assertEqual((await models.get_settings(2))['interval_ms'], 1234)
		await models.add_monitored_user(2, 5, 'demo')
		await models.add_muted_user(2, 5, 'demo', 7, 'a')
		await models.remove_user(2)
		self.assertIsNone(await models.get_settings(2))
		self.assertIsNone(await models.get_session(2))
		self.assertFalse(await models.get_monitored_users(2))
		self.assertFalse(await models.get_muted_users(2))

	async def test_lists(self):
		with chdir(self.root):
			path = Path('data/media/1/file')
			path.parent.mkdir(parents=True)
			path.touch()
			items = [{'file_path':str(path)}]
			await models.add_list(1, 'shared', items, True)
			await models.add_list(1, 'private', items)
			await models.add_user(3)
			await models.update_settings(2, active_list_id=1)
			self.assertIsNone(await models.get_list(2, 2))
			self.assertFalse(await models.remove_list(1, 2))
			self.assertEqual(await models.remove_list(1, 1), [2])
			self.assertIsNone((await models.get_settings(2))['active_list_id'])
			self.assertTrue(path.exists())
			await models.remove_list(2, 1)
			self.assertFalse(path.exists())

	async def test_legacy_settings_survive_repeated_startup(self):
		await db.execute("UPDATE settings SET block_transfer_text = ?, interval_ms = ? WHERE user_id = 2", ('legacy', 731))
		await db.execute("INSERT INTO restricted_features VALUES ('send')")
		await models.save_session(2, 'legacy-synthetic')
		for _ in range(2):
			await db.init_db()
		self.assertEqual(tuple(await db.fetchone("SELECT block_transfer_text,interval_ms FROM settings WHERE user_id=2")), ('legacy',731))
		self.assertEqual(await models.get_session(2), 'legacy-synthetic')
		self.assertTrue(await db.fetchone("SELECT 1 FROM restricted_features WHERE feature='send'"))
