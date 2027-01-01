"""Exact results of storage safety, list forms, deletion scope, containment and monitoring screens."""
import asyncio
import json
import os
import sqlite3
import time
from contextlib import ExitStack, closing
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, Mock, patch

from telethon import errors, events, functions, types

import config
from database import archive, db, exclusions, media, migration, models, restore, snapshots, vault
from handlers.owner import backup_job, commands, member_accounts, members
from handlers.user import (
	auth,
	block_transfer,
	draft_downloads,
	interaction_reply,
	kick_all,
	list_albums,
	list_cycle,
	list_editor,
	list_items,
	list_media,
	list_text,
	lists,
	monitor,
	monitor_notices,
	mute,
	mute_confirm,
	mute_incoming,
	mute_order,
	previous_owner,
	repeat_cmd,
	reply_target,
	sending_task,
	transfer_checks,
	transfer_contain,
	transfer_delete,
)
from handlers.user.delete import checks, engine, replies, scan, scopes, tasks
from handlers.user.delete import commands as delete
from handlers.user.delete import exclusions as exclude
from handlers.user.delete import progress as deletion
from handlers.user.report import flow
from managers import client_events, limits, permissions
from managers import process_manager as jobs
from managers import session_manager as sessions
from tests.support import Case, clear_marker
from tests.test_functional_ui import event
from tests.test_screens import ScreenCase, t
from utils import localization as i18n
from utils import ui


async def stream(*items):
	for item in items:
		yield item


class Storage(Case):
	async def test_connection_is_durable_and_reads_do_not_lock(self):
		await db.close_pool()
		self.addAsyncCleanup(db.close_pool)
		db.cache['old'] = 1
		await db.open_pool()
		self.assertFalse(db.cache)
		self.assertEqual(db.pool.execute('PRAGMA synchronous').fetchone()[0], 2)
		seen = []
		db.pool.set_trace_callback(seen.append)
		await db.fetchone('SELECT 1')
		await db.fetchall('SELECT 1')
		await db.cached('SELECT 2')
		self.assertFalse([text for text in seen if 'BEGIN IMMEDIATE' in text])
		self.assertTrue(db.cache)
		await db.execute('UPDATE users SET is_paused=0')
		self.assertTrue([text for text in seen if 'BEGIN IMMEDIATE' in text])
		self.assertFalse(db.cache)
		db.pool.set_trace_callback(None)

	async def test_failed_write_still_drops_cached_rows(self):
		await db.close_pool()
		self.addAsyncCleanup(db.close_pool)
		await db.open_pool()
		await db.cached('SELECT 2')

		def write(conn):
			self.assertFalse(db.cache)
			db.cache['during'] = 1
			raise ValueError
		with self.assertRaises(ValueError):
			await db.run(write)
		self.assertFalse(db.cache)

	async def test_lost_connection_is_replaced_after_a_failed_run(self):
		await db.close_pool()
		self.addAsyncCleanup(db.close_pool)
		await db.open_pool()
		lost = db.pool
		lost.close()
		db.cache['old'] = 1
		with self.assertRaises(sqlite3.ProgrammingError):
			await db.fetchone('SELECT 1')
		self.assertIsNot(db.pool, lost)
		self.assertFalse(db.cache)
		self.assertEqual((await db.fetchone('SELECT 1'))[0], 1)

		def misuse(conn):
			raise sqlite3.ProgrammingError('wrong binding')
		current = db.pool
		with self.assertRaises(sqlite3.ProgrammingError):
			await db.run(misuse, False)
		self.assertIs(db.pool, current)

	async def test_removing_a_member_removes_its_files_and_moves_no_mute_twice(self):
		with patch.object(models.media, 'cleanup') as cleanup:
			await models.remove_user(2)
			cleanup.assert_called_once_with(set(), 2)
		await models.add_user(2, 'x')
		await models.add_muted_user(2, 5, 'old', 9, 'p')
		await models.move_muted_chat(2, 5, 6)
		rows = await db.fetchall('SELECT chat_id FROM muted_users')
		self.assertEqual([row[0] for row in rows], [6])
		# الشخص مكتوم في المحادثتين، فلا يبقى سجل للمحادثة القديمة بعد النقل.
		await models.add_muted_user(2, 5, 'old', 9, 'p')
		await models.move_muted_chat(2, 5, 6)
		rows = await db.fetchall('SELECT chat_id FROM muted_users')
		self.assertEqual([row[0] for row in rows], [6])

	async def test_lists_keep_readable_text(self):
		await models.add_list(2, 'x', ['عربي'])
		key, text = (await db.fetchone('SELECT list_id, content FROM lists'))
		self.assertIn('عربي', text)
		await models.update_list(key, 2, 'x', ['عربي ثاني'])
		self.assertIn('ثاني', (await db.fetchone('SELECT content FROM lists'))[0])

	async def test_new_folders_and_files_are_private(self):
		if os.name == 'nt':
			self.skipTest('POSIX modes only')
		self.addCleanup(os.umask, os.umask(0))
		snapshots.atomic(self.root / 'a/deep/file', b'x')
		snapshots.atomic(self.root / 'a/deep/file', b'y')
		with patch.object(config, 'DB_PATH', str(self.root / 'b/x.db')):
			restore.write_marker('files')
			restore.write_marker('files')
		with patch.dict(os.environ, BUNNY_KEY_FILE=str(self.root / 'c/deep/key')):
			vault.create_key()
			with self.assertRaises(FileExistsError):
				vault.create_key()
		for name in ('a/deep', 'b', 'c/deep'):
			self.assertEqual((self.root / name).stat().st_mode & 0o777, 0o700, name)
		self.assertEqual((self.root / 'c/deep/key').stat().st_mode & 0o777, 0o600)

	async def test_small_value_is_on_disk_before_the_swap(self):
		sizes = []
		with patch.object(snapshots.os, 'fsync', side_effect=lambda fd: sizes.append(os.fstat(fd).st_size)):
			snapshots.atomic(self.root / 'file', b'abc')
		self.assertEqual(sizes[0], 3)

	async def test_index_only_upgrade_keeps_every_choice(self):
		await models.update_settings(2, active_list_id=77)
		with closing(sqlite3.connect(config.DB_PATH)) as conn:
			for name, in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL AND name NOT IN ('unique_mute','unique_monitor')").fetchall():
				conn.execute(f'DROP INDEX {name}')
			present = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")]
			with patch.object(migration, 'ensure_mutes') as clean, patch.object(migration, 'needs_update', return_value=False), patch.object(migration, 'backup'):
				migration.migrate_tables(conn)
			clean.assert_not_called()
			self.assertTrue({'unique_mute', 'unique_monitor'} <= set(present))
			self.assertEqual(conn.execute('SELECT active_list_id FROM settings WHERE user_id=2').fetchone()[0], 77)

	async def test_session_saved_during_removal_keeps_the_member(self):
		async def forget(uid):
			await models.save_session(uid, 'late')
			return True
		with patch('managers.ownership.forget', forget), patch.object(sessions, 'logout_client', AsyncMock()):
			self.assertIs(await member_accounts.purge_member(2), False)
		self.assertTrue(await models.get_user(2))
		self.assertEqual(await models.get_session(2), 'late')

	async def test_snapshot_descriptors_and_old_copies(self):
		if os.name != 'nt':
			with patch.object(snapshots.os, 'close', wraps=os.close) as close:
				snapshots.atomic(self.root / 'file', b'x')
			self.assertEqual(close.call_count, 1)
		folder = snapshots.folder()
		folder.mkdir()
		with closing(sqlite3.connect(folder / 'before-1.sqlite')) as conn:
			conn.execute('CREATE TABLE sessions (user_id INTEGER, session_string TEXT)')
			conn.execute("INSERT INTO sessions VALUES (2, 'bunny:v1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA')")
			conn.commit()
		with self.assertRaises(Exception):
			snapshots.protect_old()
		self.assertTrue((folder / 'before-1.sqlite').exists())
		self.assertFalse(list(folder.glob('*.sealed')))
		(folder / 'before-1.sqlite').unlink()
		for number in range(1, 6):
			snapshots.save(folder, b'data', number)
			snapshots.prune()
			self.assertEqual(len(list(folder.glob('*.sealed'))), min(number, 3))
		self.assertEqual(sorted(path.name for path in folder.iterdir()), ['before-3.sealed', 'before-4.sealed', 'before-5.sealed'])

	async def test_upgrade_never_rewrites_a_current_session(self):
		await models.save_session(2, 'value')
		before = (await db.fetchone('SELECT session_string FROM sessions'))[0]
		with closing(sqlite3.connect(config.DB_PATH)) as conn:
			migration.upgrade(conn)
			self.assertEqual(conn.execute('SELECT session_string FROM sessions').fetchone()[0], before)
			partial = {name: ['user_id'] if name == 'sessions' else [] for name in migration.tables}
			self.assertTrue(migration.fingerprint(conn, partial))

	async def test_startup_checks_sessions_even_without_an_upgrade(self):
		with closing(sqlite3.connect(config.DB_PATH)) as conn:
			with patch.object(migration, 'check') as check, patch.object(migration, 'backup') as backup:
				migration.migrate_tables(conn)
				check.assert_called_once_with(conn)
				backup.assert_not_called()
			for wrong in (patch.object(migration, 'migrate_tables'), patch.object(snapshots, 'protect_old')):
				with wrong as later, patch.object(migration, 'check', side_effect=ValueError), self.assertRaises(ValueError):
					migration.initialize(conn)
				later.assert_not_called()

	async def test_missing_and_empty_media_are_counted(self):
		folder = self.root / 'data/media/2'
		folder.mkdir(parents=True)
		(folder / 'full').write_bytes(b'x')
		(folder / 'empty').touch()
		with closing(sqlite3.connect(':memory:')) as conn, patch.object(media, 'paths', return_value=[folder / 'full', folder / 'empty', folder / 'none']):
			conn.execute('CREATE TABLE lists (content TEXT)')
			conn.execute("INSERT INTO lists VALUES ('[1,2,3]')")
			self.assertEqual({key: migration.counts(conn)[key] for key in ('items', 'missing', 'sessions')}, dict(items=3, missing=2, sessions=None))

	async def test_encrypted_writer_reaches_the_disk(self):
		calls = []
		path = self.root / 'x'
		with path.open('wb') as raw, patch.dict(os.environ, BACKUP_PASSWORD='x'):
			file = Record(write=raw.write, flush=lambda: calls.append('flush') or raw.flush(), fileno=raw.fileno, tell=raw.tell)
			with patch.object(archive.os, 'fsync', side_effect=lambda fd: calls.append('fsync')):
				writer = archive.Writer(file)
				writer.write(b'value')
				writer.finish()
		self.assertEqual(calls[-2:], ['flush', 'fsync'])

	async def test_archive_key_cost_is_fixed(self):
		with patch.dict(os.environ, BACKUP_PASSWORD='x'), patch.object(archive, 'Scrypt') as scrypt:
			scrypt.return_value.derive.return_value = b'k' * 32
			archive.cipher(b's' * 16)
		scrypt.assert_called_once_with(salt=b's' * 16, length=32, n=65536, r=8, p=1)


class Restoring(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.stage = self.root / 'stage'
		self.stage.mkdir()

	def staged(self, name, value):
		path = self.stage / name
		path.parent.mkdir(parents=True, exist_ok=True)
		path.write_bytes(value)
		return path

	async def test_file_kinds_and_conflicts(self):
		self.staged('a', b'one')
		target = self.root / 'live/a'
		self.assertEqual(restore.file_kinds(self.stage, dict(a=target))[0]['kind'], 'new')
		target.parent.mkdir()
		target.touch()
		self.assertEqual(restore.file_kinds(self.stage, dict(a=target))[0]['kind'], 'placeholder')
		target.write_bytes(b'one')
		self.assertEqual(restore.file_kinds(self.stage, dict(a=target))[0]['kind'], 'identical')
		target.write_bytes(b'two')
		with self.assertRaisesRegex(ValueError, 'conflict'):
			restore.file_kinds(self.stage, dict(a=target))

	async def test_installed_file_is_complete_private_and_undone(self):
		self.staged('a', b'one' * 50000)
		target = self.root / 'live/deep/a'
		synced = []
		with patch.object(restore.os, 'fsync', side_effect=lambda fd: synced.append(os.fstat(fd).st_size)):
			with ExitStack() as rollback:
				restore.install_files(self.stage, dict(a=target), rollback)
				self.assertEqual(target.read_bytes(), b'one' * 50000)
				self.assertEqual([path.name for path in target.parent.iterdir()], ['a'])
				# ملف صغير لا يتجاوز الذاكرة المؤقتة، فيلزم تفريغه قبل التثبيت على القرص.
				self.staged('b', b'one')
				restore.install_files(self.stage, dict(b=target.with_name('b')), rollback)
				target.with_name('b').unlink()
				if os.name != 'nt':
					self.assertEqual(target.parent.stat().st_mode & 0o077, 0)
				target.unlink()
		self.assertEqual(synced, [150000, 3])
		with ExitStack() as rollback:
			restore.install_files(self.stage, dict(a=target), rollback)
		self.assertFalse(target.exists())
		target.touch()
		with ExitStack() as rollback:
			restore.install_files(self.stage, dict(a=target), rollback)
		self.assertEqual(target.read_bytes(), b'')

	async def test_repair_after_interruption(self):
		folder = self.root / 'live'
		folder.mkdir()
		digest = archive.digest(self.staged('a', b'one'))
		target = folder / 'a'
		with patch.object(restore, 'manifest_entry', return_value=target):
			for kind, before, after in (('new', None, None), ('new', b'one', None), ('placeholder', b'one', b''), ('placeholder', b'', b''), ('placeholder', None, b'')):
				target.unlink(missing_ok=True)
				if before is not None:
					target.write_bytes(before)
				restore.settle_files([dict(kind=kind, sha256=digest)], False)
				self.assertEqual(target.read_bytes() if target.exists() else None, after, (kind, before))
			target.write_bytes(b'changed')
			with self.assertRaises(ValueError):
				restore.settle_files([dict(kind='new', sha256=digest)], False)
			self.assertEqual(target.read_bytes(), b'changed')
		clear_marker()
		clear_marker()

	async def test_identity_depends_on_every_row(self):
		def value(*rows):
			with closing(sqlite3.connect(':memory:')) as conn:
				conn.execute('CREATE TABLE x (a TEXT)')
				conn.executemany('INSERT INTO x VALUES (?)', [(row,) for row in rows])
				conn.commit()
				return restore.identity(conn)
		self.assertEqual(value('a', 'b'), value('a', 'b'))
		self.assertEqual(len({value('a'), value('b'), value('a', 'b'), value('ab')}), 4)

	async def test_members_missing_now_lose_everything_from_the_backup(self):
		await models.add_muted_user(2, 5, 'c', 9, 'p')
		await models.add_monitored_user(2, 9, 'p')
		with closing(sqlite3.connect(config.DB_PATH)) as current, closing(sqlite3.connect(':memory:')) as source:
			current.backup(source)
			current.execute('DELETE FROM users WHERE user_id=2')
			current.commit()
			restore.preserve_access(source, current)
			self.assertFalse(source.in_transaction)
			for table, field in (('muted_users', 'db_user_id'), ('monitored_users', 'db_user_id'), ('settings', 'user_id'), ('users', 'user_id')):
				self.assertFalse(source.execute(f'SELECT 1 FROM {table} WHERE {field}=2').fetchone(), table)

	async def test_damaged_database_blocks_every_restore_step(self):
		restore.write_marker('files', 'a' * 64, 'merge', before='x', after='y', files=[])
		with patch.object(migration, 'check', side_effect=ValueError) as check, self.assertLogs(level='ERROR'):
			self.assertEqual(restore.reconcile(), 'blocked')
			check.assert_called_once()
		self.assertTrue(restore.marker_path().exists())


class ListForms(ScreenCase):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.object(list_albums, 'bot_albums', {}))
		self.enterContext(patch.object(list_albums, 'BOT_ALBUM_DELAY', .02))

	def typed(self, text='', mid=5, grouped=None, media=None):
		item = event(text=text)
		item.message.__dict__.update(id=mid, grouped_id=grouped, media=media, message=text, entities=None)
		item.chat_id = 2
		return item

	async def test_name_step_screens(self):
		await list_editor.create_list_start(event(data=b'lists_custom_create'), self.bot)
		self.assertEqual((self.text(), self.rows(), ui.get_state(2)), (t(2, 'lists.ask_name'), [[b'lists_custom']], 'list_ask_name'))
		bad = self.typed('x' * 51)
		await list_editor.create_list_process(bad, self.bot)
		bad.delete.assert_awaited_once_with()
		self.assertEqual((self.text(), self.rows(), ui.get_state(2)), (t(2, 'lists.invalid_name'), [[b'lists_custom']], 'list_ask_name'))
		with patch.object(list_text, 'list_name', wraps=list_text.list_name) as name:
			name.side_effect = lambda text: self.assertIn(2, list_editor.editing) or 'mine'
			await list_editor.create_list_process(self.typed('mine'), self.bot)
		self.assertNotIn(2, list_editor.editing)
		self.assertEqual((self.text(), self.rows(), ui.get_state(2)), (t(2, 'lists.ask_content'), [[b'lists_custom']], 'list_ask_content'))
		await list_editor.create_list_process(self.typed('one\ntwo'), self.bot)
		data = ui.get_data(2)
		self.assertEqual((self.text(), self.rows()), (t(2, 'lists.added_success').replace('{count}', '2'), [[data['save_button']], [b'lists_custom']]))
		await list_editor.create_list_process(self.typed('y' * 2501), self.bot)
		self.assertEqual(self.text(), t(2, 'lists.failed').replace('{count}', '2'))
		await list_editor.create_list_process(self.typed('ok\n' + 'y' * 2501), self.bot)
		self.assertEqual(self.text(), t(2, 'lists.too_long').replace('{count}', '3'))
		await list_editor.save_list(event(data=ui.get_data(2)['save_button']), self.bot)
		self.assertIsNone(ui.get_state(2))
		self.assertEqual(self.text(), t(2, 'lists.custom_lists'))

	async def test_empty_result_offers_no_save(self):
		data = dict(items=[], name='x', save_button=b'old')
		ui.set_state(2, 'list_ask_content', data)
		await list_editor.show_count(event(), self.bot, data, 'failed', 0)
		self.assertEqual((self.rows(), 'save_button' in data), ([[b'lists_custom']], False))
		await list_editor.save_list(event(data=b'old'), self.bot)
		self.assertFalse(await models.get_lists(2))
		data['save_button'] = b'new'
		await list_editor.save_list(event(data=b'new'), self.bot)
		self.assertFalse(await models.get_lists(2))

	async def test_failed_download_must_be_acknowledged_before_saving(self):
		data = dict(items=['a'], name='x', save_button=b's', failed=True)
		ui.set_state(2, 'list_ask_content', data)
		await list_editor.save_list(event(data=b's'), self.bot)
		self.assertEqual(self.text(), t(2, 'lists.incomplete').replace('{count}', '1'))
		self.assertFalse(await models.get_lists(2))
		await list_editor.save_list(event(data=data['save_button']), self.bot)
		self.assertEqual(len(await models.get_lists(2)), 1)

	def hold_albums(self):
		"""The album timer fires when the test says so, so a slow machine cannot close the album early."""
		ready = asyncio.Event()
		self.enterContext(patch.object(list_albums, 'quiet', lambda entry: ready.wait()))
		return ready

	async def test_album_parts_wait_for_each_other_before_saving(self):
		ready = self.hold_albums()
		data = dict(items=[], name='x')
		ui.set_state(2, 'list_ask_content', data)
		seen = []

		async def download(group, draft):
			seen.append([part.message.id for part in group.parts])
			return [dict(type='text', content='joined')]
		with patch.object(list_media, 'download_album', download):
			parts = [self.typed(mid=mid, grouped=70, media='photo') for mid in (9, 7, 9)]
			for part in parts:
				await list_editor.add_content(part, self.bot, data, '')
			self.assertEqual([part.delete.await_count for part in parts], [1, 1, 0])
			self.assertEqual(self.bot.send_message.await_count + self.bot.edit_message.await_count, 1)
			self.assertEqual(self.text(), t(2, 'lists.media_added').replace('{count}', '1'))
			ready.set()
			await list_editor.save_list(event(data=data['save_button']), self.bot)
		self.assertEqual(seen, [[7, 9]])
		self.assertEqual(json.loads((await models.get_lists(2))[0]['content']), [dict(type='text', content='joined')])
		self.assertFalse(list_albums.bot_albums)

	async def album(self, pace, count=10, late=()):
		"""One album through the real per-member order, with every Telegram call taking the given time."""
		data = dict(items=[], name='x')
		ui.set_state(2, 'list_ask_content', data)
		gate = asyncio.Lock()

		async def slow(*args, **kwargs):
			await asyncio.sleep(pace)
			return Record(id=5)

		async def download(part, draft):
			return [dict(type='media', file_path=str(part.message.id))]

		async def receive(mid):
			async with gate:
				part = self.typed(mid=mid, grouped=70, media='photo')
				part.delete = slow
				await list_editor.add_content(part, self.bot, data, '')
		with patch.object(list_media, 'download', download), patch.object(self.bot, 'send_message', slow), patch.object(self.bot, 'edit_message', slow), \
				patch.object(list_albums, 'BOT_ALBUM_DELAY', .05):
			await asyncio.gather(*(receive(mid) for mid in range(1, count + 1)))
			for mid in late:
				await list_albums.flush_pending(2)
				await self.reach(lambda: not data['downloads'])
				await receive(mid)
			shown = draft_downloads.count(data, 0)
			await draft_downloads.finish(data)
		return shown, [[int(part['file_path']) for part in item.get('parts', [item])] for item in data['items']]

	async def test_album_stays_whole_at_any_connection_speed(self):
		for pace in (0, .03, .12):
			self.assertEqual(await self.album(pace), (1, [list(range(1, 11))]), pace)

	async def test_late_part_joins_its_album_without_raising_the_count(self):
		self.assertEqual(await self.album(0, 3, (4, 5)), (1, [[1, 2, 3, 4, 5]]))

	async def test_album_wait_is_bounded(self):
		entry = dict(parts=[], busy=1, last=0)
		with patch.object(list_albums, 'ALBUM_WAIT', .05):
			await asyncio.wait_for(list_albums.quiet(entry), 1)
		entry['parts'] = [0] * list_albums.MAX_ALBUM_PARTS
		await asyncio.wait_for(list_albums.quiet(entry), .5)

	async def test_album_of_a_new_draft_drops_the_old_one(self):
		ready = self.hold_albums()
		first, second = dict(items=[]), dict(items=[])
		with patch.object(list_media, 'download_album', AsyncMock(return_value=[])):
			await list_editor.buffer_album_part(self.typed(grouped=70), self.bot, first, 70)
			old = list_albums.bot_albums[2, 2, 70]['task']
			await list_editor.buffer_album_part(self.typed(grouped=70), self.bot, second, 70)
			await asyncio.gather(old, return_exceptions=True)
			self.assertTrue(old.cancelled())
			self.assertIs(list_albums.bot_albums[2, 2, 70]['data'], second)
			await list_albums.flush_pending(3)
			self.assertTrue(list_albums.bot_albums)
			current = list_albums.bot_albums[2, 2, 70]['task']
			ready.set()
			with self.assertNoLogs(level='ERROR'):
				await list_albums.flush_pending(2)
			self.assertTrue(current.done())
		with patch.object(draft_downloads, 'enqueue', return_value=None):
			await list_editor.buffer_album_part(self.typed(grouped=71), self.bot, second, 71)
		self.assertEqual(self.text(), t(2, 'lists.failed').replace('{count}', str(len(second['items']))))
		self.assertNotIn((2, 2, 71), list_albums.bot_albums)

	async def test_missing_download_is_not_accepted_as_a_file(self):
		message = Record(file=Record(ext='.jpg'), document=False)
		item = Record(client=AsyncMock(), message=message, sender_id=2)
		item.client.download_media.return_value = 'said it was saved'
		with self.assertRaises(ValueError):
			await list_media.download(item, {})
		for actual, expected, good in ((5, 5, True), (5, None, True), (5, 0, True), (5, 6, False), (0, 0, False)):
			with patch.object(list_media, 'expected_size', return_value=expected):
				if good:
					list_media.check_size(actual, message)
				else:
					with self.assertRaises(ValueError):
						list_media.check_size(actual, message)

	async def test_text_files_sent_together_stay_separate_items(self):
		# البند 168: النص يُحفظ وحده، والوسائط فقط تُجمع ألبومًا.
		def text(value):
			return dict(type='text', content=value)

		def file(name):
			return dict(type='media', file_path=f'data/media/2/{name}')
		for parts, expected in (([[text('a'), text('b')], [text('c')]], [text('a'), text('b'), text('c')]),
				([[text('a')], [file('1')], [text('b')]], [text('a'), file('1'), text('b')]),
				([[text('a')], [file('1')], [text('b')], [file('2')]], [text('a'), dict(type='album', parts=[file('1'), file('2')]), text('b')])):
			with patch.object(list_media, 'download', AsyncMock(side_effect=parts)):
				self.assertEqual(await list_media.download_album(Record(parts=parts), {}), expected)
			old = json.dumps(['plain', dict(type='album', parts=[part for group in parts for part in group])])
			self.assertEqual(list_items.stored_items(old), ['plain', *expected])
		whole = [dict(type='album', parts=[file('1'), file('2')])]
		self.assertEqual(list_items.stored_items(json.dumps(whole)), whole)

	async def test_failed_album_with_text_keeps_the_real_error(self):
		with patch.object(list_media, 'download', AsyncMock(side_effect=[[dict(type='text', content='a')], ValueError('incomplete')])), \
				self.assertRaisesRegex(ValueError, 'incomplete'):
			await list_media.download_album(Record(parts=[1, 2]), {})

	async def test_older_saved_text_group_is_sent_without_stopping_the_list(self):
		await models.add_list(2, 'old', [dict(type='album', parts=[dict(type='text', content='a'), dict(type='text', content='b')]), 'c'])
		row = (await models.get_lists(2))[0]
		client = AsyncMock()
		for item in list_items.stored_items(row['content']):
			self.assertTrue(await sending_task.try_item(client, 1, item))
		self.assertEqual([call.args for call in client.send_message.await_args_list], [(1, 'a'), (1, 'b'), (1, 'c')])

	async def test_formatting_position_after_windows_line_endings(self):
		message = Record(message='one\r\n\r\ntwo', entities=[types.MessageEntityBold(7, 3)])
		self.assertEqual(list_text.lines_with_entities(message)[1], dict(type='text', content='two', entities=[dict(type='bold', offset=0, length=3)]))

	async def test_finished_queue_leaves_no_working_fields(self):
		release = asyncio.Event()

		async def slow(item, data):
			await release.wait()
			return ['a', 'b']
		data = dict(items=['first'])
		ui.set_state(2, 'list_ask_content', data)
		tasks_ = [draft_downloads.enqueue(event(), data, slow) for _ in range(2)]
		self.assertEqual(data['parallel']._value, 2)
		data['correction'] = 1
		asyncio.get_running_loop().call_later(.01, release.set)
		await draft_downloads.finish(data)
		self.assertEqual(data, dict(items=['first', 'a', 'b', 'a', 'b']))
		self.assertTrue(all(task.done() for task in tasks_))
		data = dict(items=[1] * 12, added=9, adjustment=3, downloads=['x'])
		self.assertEqual(draft_downloads.count(data, 1), 15)
		data = dict(items=[1] * 12, added=10, adjustment=3, downloads=['x'])
		self.assertEqual(draft_downloads.count(data, 9), 12)


class Deletion(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.notice = self.enterContext(patch.object(tasks, 'send_notification', AsyncMock()))
		self.enterContext(patch.multiple(permissions, restricted=set(), member_restricted=set()))

	def message(self, mid, **values):
		return Record(**dict(id=mid, chat_id=1, sender_id=7, out=False, grouped_id=None, reply_to=None) | values)

	async def test_history_scope_options(self):
		async def read(own, from_user, low=5, topic=None):
			client = Record(get_me=AsyncMock(return_value=Record(id=2)), iter_messages=Mock(return_value=stream(
				self.message(5), self.message(6, sender_id=2), self.message(7, out=True), self.message(8, reply_to=Record(reply_to_top_id=3, forum_topic=True)))))
			found = [msg.id async for msg in scan.messages_in_range(client, 1, low, 9, None, own, topic, from_user)]
			return found, client.get_me.await_count, client.iter_messages.call_args.kwargs
		self.assertEqual(await read(False, None), ([5, 6, 7, 8], 0, dict(min_id=4, max_id=9)))
		self.assertEqual(await read(True, None), ([6, 7], 1, dict(min_id=4, max_id=9)))
		self.assertEqual((await read(True, 'me'))[1:], (0, dict(min_id=4, max_id=9, from_user='me')))
		self.assertEqual((await read(False, None, low=0))[2]['min_id'], 0)
		self.assertEqual((await read(False, None, topic=3))[0], [8])

	async def test_history_size_answers(self):
		async def size(count, *messages, **values):
			client = Record(iter_messages=Mock(return_value=stream(*messages)))
			return await scan.history_state(client, 1, count, **values), client.iter_messages.call_args.kwargs
		album = [self.message(9, grouped_id=4), self.message(8, grouped_id=4)]
		self.assertEqual(await size(1, *album), ('covers', dict(min_id=0, max_id=0)))
		self.assertEqual((await size(1, *album, self.message(7)))[0], 'smaller')
		self.assertEqual((await size(20000, *(self.message(9) for _ in range(9999))))[0], 'covers')
		self.assertEqual((await size(20000, *(self.message(9) for _ in range(10000))))[0], 'unknown')
		client = Record(iter_messages=Mock(side_effect=OSError))
		self.assertEqual(await scan.history_state(client, 1, 5), 'unknown')

	async def execute(self, chat=None, state='smaller', group=None, topic=None, **values):
		client = AsyncMock()
		command = Record(chat_id=1, client=client, delete=AsyncMock(), chat=Record(title='Name'), message=Record(reply_to=topic))
		scope = Mock(side_effect=lambda *args: stream())
		with patch.object(tasks, 'get_chat_info', AsyncMock(return_value=(chat or Record(), 'Name'))), patch.object(tasks, 'has_delete_permission', AsyncMock(return_value=True)), \
				patch.object(tasks, 'execute_delete_units', AsyncMock()) as run, patch.object(scan, 'messages_in_range', scope), \
				patch.object(scan, 'history_state', AsyncMock(return_value=state)) as history, \
				patch.object(scopes, 'resolve_message_group', AsyncMock(side_effect=group or OSError)) as resolve:
			await tasks.run_delete(command, 2, **values)
		return scope.call_args and scope.call_args.args[1:], run.await_count, history, resolve

	async def test_scope_of_each_request(self):
		scope, ran, history, _ = await self.execute(count=None, cmd_id=50)
		self.assertEqual((scope, ran), ((1, 0, 50, 50, False, None, None), 1))
		history.assert_not_awaited()
		scope = (await self.execute(count=3, cmd_id=50, start=40))[0]
		self.assertEqual(scope[1:3], (0, 41))
		albums = [([10, 11], 1), ([19, 20, 21], 1)]
		scope, _, _, resolve = await self.execute(count=None, cmd_id=50, edges=(20, 10), target_id=9, group=albums)
		self.assertEqual(scope, (1, 10, 22, 50, False, None, 9))
		self.assertEqual([call.kwargs for call in resolve.await_args_list], [dict(boundary=True)] * 2)
		scope, _, _, resolve = await self.execute(count=None, cmd_id=20, edges=(10, 20), group=[([10], None)])
		self.assertEqual(scope[1:3], (10, 21))
		scope, _, _, resolve = await self.execute(count=None, cmd_id=10, edges=(10, 20), group=[([20], None)])
		self.assertEqual(scope[1:3], (10, 21))
		channel = types.Channel(1, 'x', types.ChatPhotoEmpty(), None)
		scope = (await self.execute(chat=channel, count=None, cmd_id=5, own=True, target_id=9))[0]
		self.assertEqual((scope[4], scope[6]), (True, 'me'))
		channel.forum = True
		scope = (await self.execute(chat=channel, count=None, cmd_id=5, own=True, topic=Record(reply_to_top_id=3, forum_topic=True)))[0]
		self.assertEqual((scope[5], scope[6]), (3, None))
		self.assertEqual((await self.execute(chat=channel, count=None, cmd_id=5))[0][5], scan.GENERAL)
		self.notice.assert_not_awaited()

	async def test_count_that_covers_everything_needs_the_full_permission(self):
		for state in ('covers', 'unknown'):
			with patch.object(jobs, 'tag') as tag, patch.object(permissions, 'require', AsyncMock(return_value=False)) as require:
				self.assertEqual((await self.execute(count=5, cmd_id=50, state=state))[1], 0)
				tag.assert_called_once_with('delete_all')
				require.assert_awaited_once_with(2, 'delete_all')

	async def test_batch_answers(self):
		state = deletion.Progress('x', 1)
		client = AsyncMock()
		entry = [None, set(), set()]
		with patch.object(engine, 'has_delete_permission', AsyncMock(return_value=True)) as allowed, patch.object(engine.asyncio, 'sleep', AsyncMock()) as pause:
			async def send(*problems, batch=((None, [5]), (7, [6, 8]))):
				client.delete_messages.side_effect = list(problems)
				return await engine.send_batch(client, 'c', 1, list(batch), entry, state, False)
			self.assertIs(await send(None), True)
			client.delete_messages.assert_awaited_with(1, [5, 6, 8])
			for problem, reason in ((errors.ChatAdminRequiredError(None), 'delete.lost'), (errors.MessageDeleteForbiddenError(None), 'delete.refused')):
				state = deletion.Progress('x', 1)
				self.assertIs(await send(problem), False)
				self.assertEqual((state.reason, state.unknown, state.pending), (reason, 0, {}))
			flood = errors.FloodWaitError(None, capture=4)
			state = deletion.Progress('x', 1)
			self.assertIs(await send(flood, None), True)
			self.assertIs(await send(flood, flood, None), True)
			self.assertEqual([call.args for call in pause.await_args_list], [(5,)] * 3)
			state = deletion.Progress('x', 1)
			with self.assertRaises(limits.Stopped) as stop:
				await send(errors.FloodWaitError(None, capture=901))
			self.assertEqual((stop.exception.seconds, state.unknown, state.pending), (901, 0, {}))
			self.assertEqual(pause.await_count, 3)
			state = deletion.Progress('x', 1)
			entry[1].add(6)
			self.assertIs(await send(None), True)
			self.assertEqual((state.excluded, client.delete_messages.await_args.args[1]), (1, [5]))
			allowed.return_value = False
			self.assertIs(await send(None), False)
			self.assertEqual(state.reason, 'delete.permission')

	async def test_confirmation_wait_and_summary(self):
		state = deletion.Progress('x', 1)
		self.assertIs(state.channel, False)
		state.begin([5, 6])
		self.assertEqual(state.discard([5]), 1)
		self.assertEqual(state.discard([5]), 0)
		loop = Record(time=Mock(side_effect=[0, 0, .05, .1]))
		pause = AsyncMock()
		with patch.object(deletion, 'asyncio', Record(get_running_loop=lambda: loop, sleep=pause)):
			await state.settle(0)
			loop.time.assert_not_called()
			await state.settle(.1)
			self.assertEqual([call.args for call in pause.await_args_list], [(.1,), (.1,)])
		for reason, deleted, text in (('delete.permission', 0, i18n.text(2, 'delete.permission')), ('delete.refused', 1, i18n.text(2, 'delete.refused'))):
			state = deletion.Progress('x', 1)
			state.reason, state.deleted = reason, deleted
			self.assertEqual(state.summary(user_id=2), text)
		state.reason, state.deleted = 'delete.permission', 2
		self.assertNotEqual(state.summary(user_id=2), i18n.text(2, 'delete.permission'))

	async def test_album_lookup_window(self):
		client = Record(get_messages=AsyncMock(return_value=[]))
		found = Record(id=100, grouped_id=4, chat_id=1)
		with patch.object(checks, 'read', AsyncMock(side_effect=[found, [found]])) as read:
			try:
				await checks.resolve_message_group(client, 1, 100)
			except Exception:
				pass
		ids = next(value for call in read.await_args_list for value in (*call.args, *call.kwargs.values()) if isinstance(value, (range, list)))
		self.assertEqual((min(ids), max(ids), len(ids)), (85, 115, 31))

	async def test_command_edges(self):
		words = ('del', 'from', 'to', 'mine', 'keep')
		command = Record(chat_id=1, message=Record(id=9, reply_to_msg_id=None, reply_to=None), client='c')
		key = 2, 1
		self.addCleanup(delete.forget, key)
		with patch.object(delete, 'discard', AsyncMock()), patch.object(delete, 'send_notification', AsyncMock()) as notice, patch.object(client_events, 'dispatch', AsyncMock()) as dispatch, \
				patch.object(delete, '_start_delete_task', AsyncMock(return_value=True)) as begin:
			self.assertIs(await delete.run_delete(command, 2, 'other', words, 'x'), False)
			self.assertIs(await delete.run_delete(command, 2, 'other', ('', '', '', '', ''), 'x'), False)
			begin.assert_not_awaited()
			delete.remember(key, 4, 3)
			self.assertIs(await delete.end_range(command, 2, 'delete_range'), True)
			notice.assert_awaited_once_with(2, i18n.text(2, 'delete.topic'), group='delete')
			self.assertNotIn(key, delete.range_starts)
			delete.remember(key, 4)
			with patch.object(replies, 'reply_sender', AsyncMock(return_value=replies.UNRESOLVED)):
				command.message.reply_to_msg_id = 5
				self.assertIs(await delete.run_delete(command, 2, 'from', words, 'delete_range'), True)
			self.assertNotIn(key, delete.range_starts)
			self.assertIs(await delete.run_delete(command, 2, 'keep', words, 'exclude'), True)
			dispatch.assert_awaited_once()
			delete.remember(key, 4)
			with patch.object(permissions, 'require', AsyncMock(return_value=False)):
				command.message.message = 'delstart'
				self.assertIs(await delete.process_delete_command(command, 2, {}, True), True)
			self.assertNotIn(key, delete.range_starts)
		self.assertIsNone(scan.message_topic(Record(reply_to=Record(reply_to_msg_id=4))))
		self.assertEqual(scan.message_topic(Record(reply_to=Record(forum_topic=True, reply_to_msg_id=4))), 4)

	async def test_reply_from_another_topic_is_refused(self):
		def command(topic):
			header = Record(forum_topic=True, reply_to_top_id=topic, reply_to_msg_id=5)
			return Record(chat_id=1, message=Record(id=9, reply_to_msg_id=5, reply_to=header), get_reply_message=AsyncMock(
				return_value=self.message(5, reply_to=Record(forum_topic=True, reply_to_top_id=3, reply_to_msg_id=4))))
		self.assertIs(await replies.reply_sender(command(8)), replies.UNRESOLVED)
		self.assertEqual(await replies.reply_sender(command(3)), 7)

	async def test_exclusion_names_the_chat(self):
		for chat, name in ((Record(title='T'), 'T'), (Record(first_name='F'), 'F'), (None, '1')):
			with patch.object(exclude, 'resolve_message_group', AsyncMock(return_value=([5], None))), patch.object(exclude, 'send_notification', AsyncMock()) as notice, \
					patch.object(models, 'toggle_excluded_messages', AsyncMock(return_value=(True, 1))):
				await exclude.handle_toggle_exclude(Record(client='c', chat_id=1, chat=chat), 2, 5)
			notice.assert_awaited_once_with(2, i18n.text(2, 'delete.exclude_added', chat=name, count=1), group='exclude')
		await models.toggle_excluded_messages(1, [5, 6], 4)
		async with exclusions.shared(1) as entry:
			self.assertEqual((entry[1], entry[2]), ({5, 6}, {4}))
			await models.toggle_excluded_messages(1, [5, 6], 4)
			self.assertEqual((entry[1], entry[2]), (set(), set()))


class Containment(Case):
	async def test_wait_requests_of_telegram(self):
		for seconds, waits in ((20, [21]), (21, [])):
			call = AsyncMock(side_effect=[errors.FloodWaitError(None, capture=seconds), 'ok'])
			with patch.object(transfer_contain.asyncio, 'sleep', AsyncMock()) as pause:
				if waits:
					self.assertEqual(await transfer_contain.patient(call), 'ok')
				else:
					with self.assertRaises(errors.FloodWaitError):
						await transfer_contain.patient(call)
				self.assertEqual([item.args[0] for item in pause.await_args_list], waits)

	async def test_each_step_reports_only_what_it_proved(self):
		chat = types.Channel(5, 'x', types.ChatPhotoEmpty(), None, access_hash=1, megagroup=True)
		admin = types.User(9, access_hash=1)
		for people, complete, acted in (([[]], True, []), ([[admin], []], True, ['demote']), ([[admin], [admin]], False, ['demote'])):
			progress = []
			with patch.object(transfer_contain, 'administrators', AsyncMock(side_effect=people)):
				self.assertEqual((await transfer_contain.demote(AsyncMock(), chat, 2, 9, progress), progress), (complete, acted))
		for ids, complete, acted in (([[]], True, []), ([[4], []], True, ['scheduled']), ([[4], [4]], False, ['scheduled'])):
			progress = []
			with patch.object(transfer_contain, 'scheduled', AsyncMock(side_effect=ids)):
				self.assertEqual((await transfer_contain.cancel_scheduled(AsyncMock(), chat, 2, 9, progress), progress), (complete, acted))
		client = AsyncMock(return_value=Record(messages=[Record(id=4)]))
		self.assertEqual(await transfer_contain.scheduled(client, types.InputPeerSelf()), [4])
		self.assertEqual(client.await_args.args[0].hash, 0)
		client = AsyncMock(return_value=Record(chats=[], full_chat=Record(boosts_unrestrict=None)))
		progress = []
		self.assertIs(await transfer_contain.lock_members(client, chat, 2, 9, progress), False)
		self.assertEqual(progress, ['lock'])
		self.assertEqual(transfer_contain.functions.channels.EditAdminRequest, functions.channels.EditAdminRequest)

		async def broken(*args):
			raise OSError
		with self.assertLogs(level='WARNING'):
			self.assertEqual(await transfer_contain.step(broken, client, chat, 2, 9), (False, False))

	async def test_chat_kind_and_proof(self):
		channel = types.Channel(5, 'اسم', types.ChatPhotoEmpty(), None, broadcast=True, username='open')
		for chat, kind, name, handles, expected in ((channel, 'channel', 'اسم', set(), True), (channel, 'group', 'اسم', set(), False), (channel, 'channel', 'غير', set(), False),
				(types.User(5), 'channel', 'اسم', set(), False), (channel, 'channel', 'اسم', {'open'}, True), (channel, 'channel', 'اسم', {'other'}, False)):
			self.assertIs(transfer_delete.matches(chat, kind, name, handles), expected)
		self.assertIs(await transfer_delete.confirmed_small('c', 'x', None, 1), False)
		self.assertIs(await transfer_delete.confirmed_small('c', 'x', 7, 1), False)
		await models.update_settings(2, block_transfer=1)
		with patch.object(transfer_delete, 'recent', return_value=True):
			for proof in (None, (None, None)):
				self.assertIsNone(await transfer_delete.resolve_transfer('c', 'p', 'm', 2, ('channel', 'x', b''), (channel, proof)))

	async def test_official_notice_that_cannot_be_read_is_reported(self):
		def msg(title):
			return Record(message=title, reply_markup=None, get_entities_text=lambda: [])
		with patch.object(transfer_checks, 'warn', return_value='warned') as warn:
			self.assertEqual(transfer_checks.classify(msg('\u26a0\ufe0f تم نقل قناة: بلا نهاية')), 'warned')
			self.assertEqual(transfer_checks.classify(msg('\u26a0\ufe0f تم نقل قناة: تجربة إليك.')), 'warned')
			self.assertIsNone(transfer_checks.classify(msg('مرحبا')))
			self.assertEqual(warn.call_count, 2)

	async def test_contact_and_lookup_limits(self):
		with patch.object(previous_owner.asyncio, 'wait_for', AsyncMock(side_effect=TimeoutError)) as wait:
			client = Mock()
			client.get_entity = Mock(return_value='call')
			await previous_owner.contact(client, 9, None, owner=2)
			self.assertEqual(wait.await_args.args, ('call', 2))
		text, _ = await previous_owner.contact(AsyncMock(), 9, types.User(9, first_name='x' * 90), owner=2)
		self.assertTrue(text.endswith(' · ' + 'x' * 80))


class Protection(ScreenCase):
	async def test_switch_shows_the_new_state(self):
		for value, key in ((1, 'enabled'), (0, 'disabled')):
			await block_transfer.toggle_block_transfer(event(), self.bot)
			self.assertEqual((await models.get_settings(2))['block_transfer'], value)
			self.assertEqual(self.buttons()[b'settings_block_transfer'], t(2, 'block_transfer.title') + ': ' + t(2, 'settings.' + key))

	async def test_request_is_recorded_as_running_before_it_is_sent(self):
		await models.update_settings(2, block_transfer=1)
		msg = Record(id=5)
		seen = []

		async def reject(*args):
			seen.append(json.loads((await db.fetchone('SELECT recent_transfers FROM settings WHERE user_id=2'))[0])['5']['state'])
			return transfer_delete.REJECTED
		received = Record(message=msg, client='c', get_input_chat=AsyncMock())
		self.enterContext(patch.object(block_transfer, 'foreign_button', return_value=None))
		with patch.object(block_transfer, 'original', return_value=True), patch.object(block_transfer, 'classify', return_value=('channel', 'x', b'1')) as kind, \
				patch.object(block_transfer, 'reject', reject), patch.object(previous_owner, 'lookup', AsyncMock(return_value=None)):
			self.assertIs(await block_transfer.check_block_transfer(received, 2), True)
			self.assertIs(await block_transfer.check_block_transfer(received, 2), True)
			kind.return_value = ('channel', 'x', None)
			self.assertIs(await block_transfer.check_block_transfer(received, 2), True)
			kind.return_value = None
			self.assertIs(await block_transfer.check_block_transfer(received, 2), True)
		self.assertEqual(seen, ['running'])


class Failures(ScreenCase):
	async def test_failed_member_save_returns_to_a_usable_screen(self):
		ui.set_state(1, 'member_add')
		with patch.object(member_accounts, 'lookup_target', AsyncMock(side_effect=OSError)):
			await members.add_member_process(event(1, text='9'), self.bot)
		self.assertEqual((self.text(), self.rows(), ui.get_state(1)), (t(1, 'owner.lookup_error'), [[b'member_add']], None))
		ui.set_state(1, 'member_add')
		with patch.object(member_accounts, 'lookup_target', AsyncMock(return_value=types.Channel(9, 'x', types.ChatPhotoEmpty(), None))):
			await members.add_member_process(event(1, text='9'), self.bot)
		self.assertEqual(self.text(), t(1, 'start.manage_members_btn'))

	async def test_each_account_is_asked_once_for_a_new_member(self):
		one, other = AsyncMock(), AsyncMock()
		one.get_entity.side_effect = other.get_entity.side_effect = ValueError
		for bot, owner, given in ((one, other, one), (one, one, other), (None, other, one), (one, None, other)):
			one.get_entity.reset_mock()
			other.get_entity.reset_mock()
			with patch.object(sessions, 'bot_client', bot), patch.object(sessions, 'get_client', AsyncMock(return_value=owner)):
				self.assertIsNone(await member_accounts.lookup_target(given, 9))
			self.assertEqual((one.get_entity.await_count, other.get_entity.await_count), (1, 1))

	async def test_saved_command_returns_to_the_command_list(self):
		ui.set_state(1, 'cmds_edit_delete')
		await commands.commands_process(event(1, text='erase'), self.bot)
		self.assertEqual((self.text(), ui.get_state(1)), ('تم الحفظ.\nأمر الحذف: erase\n\n' + t(1, 'owner.deletes_title'), None))
		ui.set_state(1, 'cmds_edit_lists')
		await commands.commands_process(event(1, text='go\nhalt'), self.bot)
		self.assertEqual(self.text(), 'تم الحفظ.\nأمر بدء الإرسال: go\nأمر إيقاف الإرسال: halt\n\n' + t(1, 'owner.commands_title'))

	async def test_missing_list_choice_returns_to_the_lists(self):
		await lists.select_list(event(data=b'list_select_999'), self.bot)
		self.assertEqual(self.text(), t(2, 'lists.title'))

	async def test_opened_list_leaves_the_unfinished_form(self):
		await models.add_list(2, 'x', ['a'])
		key = (await models.get_lists(2))[0]['list_id']
		ui.set_state(2, 'list_ask_name')
		await lists.manage_list(event(data=f'list_manage_{key}'.encode()), self.bot)
		self.assertIsNone(ui.get_state(2))

	async def test_report_comment_is_removed_from_the_chat(self):
		ui.set_state(2, flow.REPORT_COMMENT, dict(ids=[1]))
		typed = event(text='private words')
		with patch.object(flow, 'launch', AsyncMock()), self.assertRaises(events.StopPropagation):
			await flow.comment(typed, self.bot)
		typed.delete.assert_awaited_once_with()


class Watching(ScreenCase):
	async def test_monitoring_screens(self):
		tail = [[b'monitor_add'], [b'user_settings']]
		ui.set_state(2, 'monitor_add')
		await monitor.monitor_dashboard(event(), self.bot)
		self.assertEqual((self.text(), self.rows(), ui.get_state(2)), (t(2, 'monitor.title'), tail, None))
		await monitor.add_monitor_start(event(), self.bot)
		self.assertEqual((self.text(), self.rows(), ui.get_state(2)), (t(2, 'monitor.ask_user'), [[b'monitor_dashboard']], 'monitor_add'))
		for entity in (types.User(9, bot=True), types.User(9, deleted=True), types.Channel(9, 'x', types.ChatPhotoEmpty(), None)):
			self.bot.get_entity.return_value = entity
			await monitor.add_monitor_process(event(text='9'), self.bot)
			self.assertEqual((self.text(), ui.get_state(2)), (t(2, 'monitor.not_found'), 'monitor_add'))
		self.bot.get_entity.return_value = types.User(9, first_name='Name')
		await monitor.add_monitor_process(event(text='9'), self.bot)
		self.assertEqual((self.rows(), ui.get_state(2)), ([[b'monitor_manage_9']] + tail, None))
		manage = [[b'monitor_toggle_9'], [b'monitor_delete_9'], [b'monitor_dashboard']]
		for text in ('monitor.resume_btn', 'monitor.pause_btn'):
			await monitor.toggle_monitor_status(event(data=b'monitor_toggle_9'), self.bot)
			self.assertEqual((self.text(), self.rows(), self.buttons()[b'monitor_toggle_9']), ('Name', manage, t(2, text)))
		await monitor.delete_monitored_user(event(data=b'monitor_delete_9'), self.bot)
		self.assertEqual((self.text(), self.rows()), (t(2, 'monitor.title'), tail))
		await monitor.manage_user_dashboard(event(data=b'monitor_manage_9'), self.bot)
		self.assertEqual(self.text(), t(2, 'monitor.title'))
		self.bot.get_entity.return_value = types.User(9, first_name='Name')
		ui.set_state(2, 'monitor_add')
		with patch.object(monitor, 'monitor_dashboard', AsyncMock(side_effect=OSError)):
			await monitor.add_monitor_process(event(text='9'), self.bot)
		self.assertEqual((self.text(), ui.get_state(2)), (t(2, 'monitor.saved_no_panel'), None))

	async def test_excerpt_limit_and_missing_original(self):
		def item(text):
			return Record(message=Record(message=text))
		self.assertEqual(monitor_notices.excerpt(2, item('x' * 350)), 'x' * 350)
		self.assertEqual(monitor_notices.excerpt(2, item('x' * 351)), 'x' * 350 + '…\n' + t(2, 'monitor.too_long'))
		client = AsyncMock()
		client.get_messages.side_effect = OSError
		with self.assertLogs(level='WARNING'):
			self.assertIs(await monitor_notices.original_exists(Record(client=client, chat_id=1, message=Record(id=5))), False)

	async def test_finished_notice_frees_its_place(self):
		await models.add_monitored_user(2, 9, 'Name')
		received = Record(chat_id=1, message=Record(fwd_from=None), is_group=True, sender_id=9, out=False, client='c')
		with patch.object(sessions, 'clients', {2: 'c'}), patch.object(sessions, 'bot_client', self.bot), patch.object(monitor_notices, 'deliver_notification', AsyncMock()) as deliver:
			await monitor_notices.check_and_notify_monitored_message(received, 2)
			self.assertEqual(len(monitor_notices.notify_tasks), 1)
			await self.reach(lambda: not monitor_notices.notify_tasks)
			deliver.assert_awaited_once_with(2, received)

	async def test_mute_screens(self):
		for chat, name, shown in ((9, 'Private', t(2, 'mute.private')), (9, '', t(2, 'mute.private')), (-5, 'Private', 'Private'), (0, 'Private', 'Private'), (9, 'Name', 'Name')):
			await models.clear_muted_users(2)
			await models.add_muted_user(2, chat, name, 7, 'Person')
			await mute.mute_dashboard(event(), self.bot)
			self.assertEqual(self.shown()[1][1][0].text, f'Person | {shown}')
		with patch('asyncio.sleep', AsyncMock()) as pause:
			await mute.clear_all_muted(event(), self.bot)
			pause.assert_awaited_once_with(1)
		self.assertEqual((self.text(), self.rows()), (t(2, 'mute.no_muted'), [[b'main_menu']]))
		mute_order.mark_muted(2, -5, 7, 1)
		mute_order.mark_muted(2, -6, 7, 1)
		self.addCleanup(mute_order.since.clear)
		with patch.object(mute_order, 'drop_since') as drop:
			self.assertTrue(await mute.migrate_muted_chat(2, -5, -1005))
			drop.assert_called_once_with(2, -5)

	async def test_confirmation_token_is_read_whole(self):
		record = dict(user_id=2, chat_id=5, target_id=5, message_id=7, expires=time.monotonic() + 50)
		self.addCleanup(mute_order.since.clear)
		with patch.dict(mute_confirm.confirm, {'abc': record}, clear=True), patch.object(mute_incoming, 'confirm_group', AsyncMock()) as confirm:
			await mute.group_confirm(event(3, b'mute_yes_abc'), self.bot, True)
			confirm.assert_not_awaited()
			await mute.group_confirm(event(2, b'mute_yes_abc'), self.bot, True)
			confirm.assert_awaited_once_with(record)
			self.assertFalse(mute_confirm.confirm)

	async def test_stopped_account_cannot_confirm_an_old_question(self):
		client = AsyncMock()
		record = dict(user_id=2, client=client, chat_id=5, target_id=6, message_id=7, settings=None, command=None, expires=time.monotonic() + 50)
		with patch.dict(mute_confirm.confirm, {'abc': record, 'other': dict(record, user_id=3)}, clear=True):
			await mute_incoming.clear_queues(2)
			await mute.group_confirm(event(2, b'mute_yes_abc'), self.bot, True)
			client.delete_messages.assert_not_awaited()
			self.assertEqual(set(mute_confirm.confirm), {'other'})

	async def test_question_lifetime(self):
		clock = Record(monotonic=lambda: 100.0)
		with patch.object(mute_confirm, 'time', clock), patch.dict(mute_confirm.confirm, {}, clear=True):
			for expires, valid in ((100.0, True), (99.9, False)):
				mute_confirm.confirm['k'] = dict(user_id=2, chat_id=5, target_id=6, expires=expires)
				self.assertIs(mute_confirm.pending_question(2, 5, 6, None), valid)
				mute_confirm.confirm['k'] = dict(user_id=2, chat_id=5, target_id=6, expires=expires)
				self.assertEqual(mute_confirm.take_confirm('k') is not None, valid)

	async def test_unmute_releases_everything_and_waits(self):
		released = []

		async def work():
			try:
				await asyncio.Event().wait()
			finally:
				await asyncio.sleep(0)
				released.append(True)
		task = asyncio.create_task(work())
		await asyncio.sleep(0)
		with patch.dict(mute_incoming.pending, {task: (2, 5, 3)}, clear=True), patch.dict(mute_confirm.confirm, {}, clear=True), patch.dict(mute_order.since, {}, clear=True):
			mute_confirm.confirm.update(a=dict(user_id=2, chat_id=5, target_id=6), b=dict(user_id=3, chat_id=5, target_id=6))
			mute_order.mark_muted(2, 5, 6, 1)
			await mute_incoming.unmuted(2)
			self.assertEqual((released, set(mute_confirm.confirm), mute_order.since, mute_incoming.pending), ([True], {'b'}, {}, {}))


class Sending(Case):
	async def test_exhausted_or_revoked_work_sends_nothing(self):
		cycle = list_cycle.ListCycle(['a'], list_id=77)
		cycle.version = 'older'
		self.assertIs(await cycle.refresh(2), False)
		cycle.waiting = True
		with patch.object(cycle, 'advance', AsyncMock(return_value=False)), patch.object(cycle, 'finish') as finish:
			await cycle.prepare_reply(2, 'c')
			finish.assert_called_once_with()

	async def test_stopped_round_does_not_send_the_next_item(self):
		async def work():
			async def resolve(*args):
				asyncio.current_task().cancel()
			context = Record(resolve=resolve, fallback=5)
			result.append(await sending_task.send_round('c', 1, 2, list_cycle.deque([dict(type='text', content='a')]), '', '', context, 0))
		result = []
		with patch.object(list_items, 'available', return_value=True), patch.object(sending_task, 'try_item', AsyncMock()) as send:
			await asyncio.gather(asyncio.create_task(work()), return_exceptions=True)
			send.assert_not_awaited()
		self.assertEqual(result, [False])

	async def test_reply_memory(self):
		self.enterContext(patch.multiple(reply_target, known={}, fresh={}, restored={}, deleted={}))
		for values in ((0, 5, 7), (1, None, 7), (1, 5, None)):
			reply_target.remember(2, *values)
		self.assertFalse(reply_target.known)
		reply_target.remember(2, 1, 5, 7)
		reply_target.arrived(2, 1, 7, 6)
		reply_target.arrived(2, 1, 8, 5)
		reply_target.forget(2, 1, [5])
		self.assertEqual((reply_target.known, reply_target.fresh, reply_target.deleted), ({}, {(2, 1, 7): 6}, {(2, 1, 5): True}))
		client = Record(get_messages=AsyncMock(side_effect=[None, [Record(id=9, sender_id=7, chat_id=1)]]))
		reply_target.restored[2, 1, 7] = True
		self.assertEqual(await reply_target.resolve(client, 2, 1, 5, 7), (9, None))
		self.assertEqual((reply_target.restored, reply_target.fresh), ({}, {}))
		client.get_messages.side_effect = [None, []]
		self.assertEqual(await reply_target.resolve(client, 2, 1, 5, 7), (None, 7))
		self.assertTrue(reply_target.retry(2, 1, 7))

	async def test_cancelled_interaction_ends_quietly(self):
		state = interaction_reply.InteractionState(['a'], '', '', None, 1, 2, 0, 0)
		task = Mock()
		state.pending.add(task)
		state.cancel()
		self.assertIs(state.cancelled, True)
		task.cancel.assert_called_once_with()

	async def test_unknown_permission_answer_never_allows_a_kick(self):
		for answer, expected in ((Record(is_creator=False), False), (Record(is_creator=False, ban_users=True), True), (Record(is_creator=True), True)):
			self.assertIs(await kick_all.permitted(Record(get_permissions=AsyncMock(return_value=answer)), 'c', 'me'), expected)

	async def test_kick_permission_answers(self):
		for problem, logged in ((errors.ChatAdminRequiredError(None), 0), (OSError(), 1)):
			with patch.object(kick_all, 'permitted', AsyncMock(side_effect=problem)), patch.object(kick_all, 'send_notification', AsyncMock()), \
					patch.object(kick_all, 'finish', AsyncMock()), patch.object(kick_all.logging, 'error') as log:
				self.assertIsNone(await kick_all.permission_entry(2, AsyncMock(), 'x'))
			self.assertEqual(log.call_count, logged)

	async def test_repeat_word_boundaries(self):
		self.assertIs(bool(await repeat_cmd.process_repeat_command(Record(), 2, 'other', 'other', 'rep', {})), False)

	async def test_code_length(self):
		with patch.object(auth, 'screen', AsyncMock()) as screen, patch.dict(auth.linking.attempts, {2: dict(client=AsyncMock(), phone='+1', hash='h')}, clear=True), \
				patch.object(auth, 'complete', AsyncMock()) as complete:
			for code, good in (('123', 0), ('1234', 1), ('12345678', 1), ('123456789', 0)):
				complete.reset_mock()
				await auth.send_code(Record(sender_id=2), 'bot', code)
				self.assertEqual(complete.await_count, good, code)
			screen.assert_awaited_with(Record(sender_id=2), 'bot', i18n.text(2, 'errors.auth_code_invalid'))

	async def test_backup_screen_answers(self):
		with patch.multiple(ui, user_states={}, user_data={}, touched={}, last_messages={}):
			bot = Record(gate=lambda uid: asyncio.Lock(), edit_message=AsyncMock())
			self.assertIs(await backup_job.backup_status(bot, 'x'), False)
			ui.set_state(1, 'backup_progress')
			self.assertIs(await backup_job.backup_status(bot, 'x'), False)
			ui.last_messages[1] = 5
			self.assertIs(await backup_job.backup_status(bot, 'x'), True)
