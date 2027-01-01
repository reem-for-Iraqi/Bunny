"""The first upgrade from the original bot, whose lists keep formatting as marks inside the text."""
import json
import sqlite3
from contextlib import closing
from unittest.mock import AsyncMock, patch

from telethon import types

import config
from database import db, legacy, models, snapshots, vault
from handlers.user import item_sender
from tests.support import Case

OLD = '''
CREATE TABLE users (user_id INTEGER PRIMARY KEY, username TEXT, is_approved BOOLEAN DEFAULT 0);
CREATE TABLE sessions (user_id INTEGER PRIMARY KEY, session_string TEXT, FOREIGN KEY(user_id) REFERENCES users(user_id));
CREATE TABLE settings (user_id INTEGER PRIMARY KEY, interval_ms INTEGER DEFAULT 1000, random_send BOOLEAN DEFAULT 0,
	reply_status TEXT DEFAULT 'continuous', active_list_id INTEGER, is_active BOOLEAN DEFAULT 1, block_transfer BOOLEAN DEFAULT 0,
	block_transfer_text TEXT, keep_online BOOLEAN DEFAULT 0, mute_reply BOOLEAN DEFAULT 0);
CREATE TABLE lists (list_id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, name TEXT, content TEXT, is_ready BOOLEAN DEFAULT 0);
INSERT INTO users VALUES (2, 'x', 1);
INSERT INTO settings (user_id, block_transfer, block_transfer_text) VALUES (2, 1, 'Reject');
INSERT INTO sessions VALUES (2, 'plain');
'''
VOICE = dict(type='voice', file_path='data/media/2/a.oga', caption='**x**')
ITEMS = [dict(type='text', content='😀 **مهم** جدا'), dict(type='text', content='[موقعنا](https://t.me/x) و__مائل__'), '`رمز`',
	dict(type='text', content='سعر 5 ** 3'), 'عادي', VOICE]


class FirstUpgrade(Case):
	async def prepare(self, content):
		with closing(sqlite3.connect(config.DB_PATH)) as conn:
			for name, in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite%'").fetchall():
				conn.execute(f'DROP TABLE {name}')
			conn.executescript(OLD)
			conn.executemany('INSERT INTO lists (user_id, name, content) VALUES (2, ?, ?)', [('a', content), ('b', '{broken'), ('c', None)])
			conn.commit()
		db.invalidate()

	async def stored(self):
		return [row[0] for row in await db.fetchall('SELECT content FROM lists ORDER BY list_id')]

	async def test_marks_become_formatting_once(self):
		raw = json.dumps(ITEMS, ensure_ascii=False)
		await self.prepare(raw)
		with self.assertLogs(level='WARNING'):
			await db.init_db()
		first, broken, empty = await self.stored()
		self.assertEqual((broken, empty), ('{broken', None))
		items = json.loads(first)
		self.assertEqual(items[:3], [
			dict(type='text', content='😀 مهم جدا', entities=[dict(type='bold', offset=3, length=3)]),
			dict(type='text', content='موقعنا ومائل', entities=[dict(type='texturl', offset=0, length=6, url='https://t.me/x'), dict(type='italic', offset=8, length=4)]),
			dict(type='text', content='رمز', entities=[dict(type='code', offset=0, length=3)])])
		self.assertEqual(items[3:], ITEMS[3:])
		client = AsyncMock()
		await item_sender.send_item(client, 7, items[0])
		self.assertEqual(client.send_message.await_args.args, (7, '😀 مهم جدا'))
		mark, = client.send_message.await_args.kwargs['formatting_entities']
		self.assertIsInstance(mark, types.MessageEntityBold)
		self.assertEqual((await models.get_session(2), (await models.get_settings(2))['block_transfer']), ('plain', 1))
		saved = snapshots.read(next(snapshots.folder().glob('before-*.sealed')))
		with closing(sqlite3.connect(':memory:')) as conn:
			conn.deserialize(saved)
			self.assertEqual(conn.execute('SELECT content FROM lists WHERE list_id=1').fetchone()[0], raw)
		await models.add_list(2, 'new', [dict(type='text', content='**نجوم**')])
		before = await self.stored()
		await db.init_db()
		self.assertEqual(await self.stored(), before)

	async def test_failed_upgrade_leaves_the_old_text(self):
		raw = json.dumps(ITEMS, ensure_ascii=False)
		await self.prepare(raw)
		with patch.object(legacy, 'convert_lists', side_effect=ValueError), self.assertRaises(ValueError):
			await db.init_db()
		self.assertEqual((await self.stored())[0], raw)
		row = await db.fetchone('SELECT session_string FROM sessions')
		self.assertFalse(row[0].startswith(vault.prefix))

	def test_other_shapes_are_untouched(self):
		for item in (5, None, dict(type='text'), dict(type='text', content='**x**', entities=[]), '****', dict(type='album', parts=[])):
			self.assertEqual(legacy.convert(item), item)
		self.assertEqual(legacy.convert('```py\nx```')['entities'][0]['type'], 'pre')
