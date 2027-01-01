import json
import sqlite3
from contextlib import chdir, closing
from pathlib import Path
from unittest.mock import patch

from cryptography.exceptions import InvalidTag

import config
from database import db, models, vault
from tests.support import Case


class Storage(Case):
	async def test_session_label_upgrade(self):
		old = vault.encrypt(2, 'demo').replace(vault.prefix, 'previous:v1:', 1)
		await db.execute("INSERT INTO sessions VALUES (2, ?, 0)", (old,))
		await db.init_db()
		await db.init_db()
		self.assertEqual(await models.get_session(2), 'demo')
		row = await db.fetchone('SELECT session_string FROM sessions WHERE user_id = 2')
		self.assertTrue(row[0].startswith(vault.prefix))

	async def test_index_only_upgrade_creates_lists_owner_without_cleanup(self):
		# R10: وجود الفهرين الفريدين لا يمنع إنشاء lists_owner، وترقية الفهرس وحدها لا تعيد التنظيف المدمّر.
		await db.execute("INSERT INTO lists(list_id, user_id, name, content, is_ready) VALUES (1, 2, 'a', '[]', 0)")
		await db.execute("UPDATE settings SET active_list_id = 999 WHERE user_id = 2")
		with closing(sqlite3.connect(config.DB_PATH)) as conn:
			conn.execute('DROP INDEX IF EXISTS lists_owner')
			conn.commit()
		await db.init_db()
		with closing(sqlite3.connect(config.DB_PATH)) as conn:
			names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
			self.assertIn('lists_owner', names)
			self.assertEqual(conn.execute("SELECT active_list_id FROM settings WHERE user_id = 2").fetchone()[0], 999)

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

	def orphan(self, rows):
		with closing(sqlite3.connect(config.DB_PATH)) as conn:
			conn.execute("PRAGMA foreign_keys = OFF")
			for query, values in rows:
				conn.execute(query, values)
			conn.commit()

	async def test_orphan_rows_dropped(self):
		await db.execute("INSERT INTO users (user_id, username, is_approved) VALUES (93, 'kept', 1)")
		await db.execute("INSERT INTO muted_users (db_user_id, chat_id, target_user_id) VALUES (93, 7, 9)")
		self.orphan([
			("DROP INDEX IF EXISTS unique_mute", ()),
			("DROP INDEX IF EXISTS unique_monitor", ()),
			("INSERT INTO muted_users (db_user_id, chat_id, target_user_id) VALUES (?, ?, ?)", (91, 7, 9)),
			("INSERT INTO monitored_users (db_user_id, target_id) VALUES (?, ?)", (91, 9)),
		])
		await db.init_db()
		mutes = await db.fetchall("SELECT db_user_id FROM muted_users")
		self.assertEqual([row[0] for row in mutes], [93])
		self.assertEqual(await db.fetchall("SELECT * FROM monitored_users"), [])
		indexes = await db.fetchall("SELECT name FROM sqlite_master WHERE type='index' AND name IN ('unique_mute', 'unique_monitor')")
		self.assertEqual(len(indexes), 2)

	async def test_missing_active_list_cleared(self):
		await db.execute("INSERT INTO users (user_id, username, is_approved) VALUES (94, 'x', 1)")
		await db.execute("INSERT INTO settings (user_id, active_list_id) VALUES (94, 999999)")
		await db.execute("INSERT INTO lists (user_id, name, content, is_ready) VALUES (94, 'kept', '[]', 0)")
		kept = (await db.fetchone("SELECT list_id FROM lists WHERE user_id = 94"))[0]
		await db.execute("INSERT INTO users (user_id, username, is_approved) VALUES (95, 'y', 1)")
		await db.execute("INSERT INTO settings (user_id, active_list_id) VALUES (95, ?)", (kept,))
		self.orphan([("DROP INDEX IF EXISTS unique_monitor", ())])
		await db.init_db()
		self.assertIsNone((await db.fetchone("SELECT active_list_id FROM settings WHERE user_id = 94"))[0])
		self.assertEqual((await db.fetchone("SELECT active_list_id FROM settings WHERE user_id = 95"))[0], kept)

	async def test_upgrade_report_written_once(self):
		await db.execute("INSERT INTO sessions VALUES (2, 'demo', 0)")
		await db.execute("ALTER TABLE commands DROP COLUMN delete_end_keyword")
		await db.init_db()
		path = Path(config.DB_PATH).parent / '.upgrade-report.json'
		self.assertTrue(path.is_file())
		value = json.loads(path.read_text())
		self.assertEqual(value['before']['sessions'], 1)
		self.assertEqual(value['after']['sessions'], 1)
		self.assertIn('media', value['after'])
		path.unlink()
		await db.init_db()
		self.assertFalse(path.exists())

	async def test_query_plans(self):
		# البنود 59 و138: قياس خطة الاستعلام أولاً، ثم فهرس القوائم منفصلاً عن فهرس المراقبة.
		import sqlite3

		from database import schema
		conn = sqlite3.connect(":memory:")
		self.addCleanup(conn.close)
		for name, fields in schema.tables.items():
			conn.execute(f"CREATE TABLE {name} ({fields})")
		conn.execute("CREATE UNIQUE INDEX unique_monitor ON monitored_users(db_user_id,target_id)")
		conn.execute("CREATE INDEX lists_owner ON lists(user_id,is_ready)")
		conn.executemany("INSERT INTO monitored_users (db_user_id,target_id) VALUES (?,?)", [(i % 50, i) for i in range(20000)])
		conn.executemany("INSERT INTO lists (user_id,name,content,is_ready) VALUES (?,?,?,0)", [(i % 50, "n", "x") for i in range(5000)])
		monitor = " ".join(row[3] for row in conn.execute(
			"EXPLAIN QUERY PLAN SELECT id FROM monitored_users WHERE db_user_id = ? AND target_id = ?", (3, 1003)))
		private = " ".join(row[3] for row in conn.execute(
			"EXPLAIN QUERY PLAN SELECT * FROM lists WHERE user_id = ? AND is_ready = 0", (3,)))
		self.assertIn("unique_monitor", monitor)
		self.assertIn("lists_owner", private)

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
