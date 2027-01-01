"""Upgrade, restore and storage: what must hold before, during and after a failure."""
import json
import os
import sqlite3
import stat
import unittest
from contextlib import chdir, closing
from pathlib import Path
from unittest.mock import patch

from cryptography.exceptions import InvalidTag

import config
from database import archive, db, migration, models, restore, snapshots, vault
from tests import test_recovery
from tests.support import Case, clear_marker


def dump(path):
	with closing(sqlite3.connect(path)) as conn:
		return list(conn.iterdump())


class Upgrade(Case):
	def outdated(self, *statements):
		"""Turn the prepared database into one from an older release."""
		with closing(sqlite3.connect(config.DB_PATH)) as conn:
			for statement in statements:
				conn.execute(statement)
			conn.commit()

	async def test_failed_trial_leaves_original_untouched(self):
		self.outdated('ALTER TABLE commands DROP COLUMN delete_end_keyword')
		before = dump(config.DB_PATH)
		original = migration.upgrade

		def broken_trial(conn):
			if not conn.execute('PRAGMA database_list').fetchone()[2]:
				raise ValueError('trial')
			original(conn)
		with patch.object(migration, 'upgrade', broken_trial), self.assertRaisesRegex(ValueError, 'trial'):
			await db.init_db()
		self.assertEqual(dump(config.DB_PATH), before)
		# نسخة الرجوع بقيت، فالمحاولة التالية آمنة.
		self.assertTrue(list(snapshots.folder().glob('before-*.sealed')))
		await db.init_db()
		self.assertIn('delete_end_keyword', await models.get_commands())

	async def test_trial_also_covers_index_and_duplicate_cleanup(self):
		self.outdated('DROP INDEX unique_mute')
		before = dump(config.DB_PATH)
		original = migration.ensure_mutes

		def broken_trial(conn):
			if not conn.execute('PRAGMA database_list').fetchone()[2]:
				raise ValueError('trial')
			original(conn)
		with patch.object(migration, 'ensure_mutes', broken_trial), self.assertRaisesRegex(ValueError, 'trial'):
			await db.init_db()
		self.assertEqual(dump(config.DB_PATH), before)

	async def test_unfaithful_snapshot_stops_the_upgrade(self):
		await models.add_list(2, 'kept', ['one'])
		self.outdated('ALTER TABLE commands DROP COLUMN delete_end_keyword')
		before = dump(config.DB_PATH)
		with closing(sqlite3.connect(':memory:')) as other, closing(sqlite3.connect(config.DB_PATH)) as source:
			source.backup(other)
			other.execute("UPDATE lists SET name='changed'")
			other.commit()
			wrong = other.serialize()
		with patch.object(snapshots, 'before_upgrade', return_value=wrong):
			with self.assertRaisesRegex(ValueError, 'Backup verification failed'):
				await db.init_db()
		self.assertEqual(dump(config.DB_PATH), before)

	async def test_upgrade_that_changes_records_is_rolled_back(self):
		await models.update_settings(2, interval_ms=1234)
		self.outdated('ALTER TABLE commands DROP COLUMN delete_end_keyword')
		before = dump(config.DB_PATH)
		original = migration.check

		def tampering(conn):
			original(conn)
			conn.execute('UPDATE settings SET interval_ms=1')
		with patch.object(migration, 'backup'), patch.object(migration, 'check', tampering):
			with self.assertRaisesRegex(ValueError, 'changed existing records'):
				with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
					conn.execute('BEGIN')
					migration.upgrade(conn)
		self.assertEqual(dump(config.DB_PATH), before)

	async def test_session_is_part_of_the_comparison(self):
		await models.save_session(2, 'first')
		with closing(sqlite3.connect(config.DB_PATH)) as conn:
			original = {name: migration.columns(conn, name) for name in migration.tables}
			before = migration.fingerprint(conn, original)
			self.assertEqual(before, migration.fingerprint(conn, original))
			# إعادة تشفير القيمة نفسها ليست تغييرًا، أما قيمة مختلفة فتغيير.
			for value, same in (('first', True), ('second', False)):
				conn.execute('UPDATE sessions SET session_string=? WHERE user_id=2', (vault.encrypt(2, value),))
				self.assertEqual(migration.fingerprint(conn, original) == before, same)

	async def test_duplicates_keep_the_oldest_record(self):
		self.outdated('DROP INDEX unique_mute', 'DROP INDEX unique_monitor',
			"INSERT INTO muted_users(id,db_user_id,chat_id,target_user_id,chat_name) VALUES (5,2,7,9,'old'),(6,2,7,9,'new'),(7,2,8,9,'other')",
			"INSERT INTO monitored_users(id,db_user_id,target_id,target_name) VALUES (3,2,9,'old'),(4,2,9,'new'),(5,2,10,'other')")
		await db.init_db()
		self.assertEqual([row['id'] for row in await models.get_muted_users(2)], [5, 7])
		self.assertEqual([row['id'] for row in await models.get_monitored_users(2)], [3, 5])

	async def test_report_counts_items_media_and_missing_files(self):
		with chdir(self.root):
			present, empty, absent = (Path('data/media/2') / name for name in ('present', 'empty', 'absent'))
			present.parent.mkdir(parents=True)
			present.write_bytes(b'x')
			empty.touch()
			await models.add_list(2, 'files', [dict(file_path=str(path), type='media') for path in (present, empty, absent)])
			await models.add_list(2, 'texts', ['one', 'two'])
			await models.save_session(2, 'demo')
			# مجلد الوسائط يُحسب نسبةً إلى موقع القاعدة، كما في التثبيت الفعلي.
			folder = self.root / 'database'
			folder.mkdir()
			with patch.object(config, 'DB_PATH', str(folder / 'x.db')), closing(sqlite3.connect(self.root / 'test.db')) as conn:
				value = migration.counts(conn)
		self.assertEqual(value, dict(sessions=1, lists=2, items=5, media=2, missing=2, decrypted=1, failed=0))

	async def test_corrupt_or_foreign_data_is_refused_before_changes(self):
		await models.save_session(2, 'demo')
		with closing(sqlite3.connect(config.DB_PATH)) as conn:
			conn.execute('UPDATE sessions SET session_string=? WHERE user_id=2', (vault.encrypt(3, 'other'),))
			conn.commit()
			with self.assertRaises(InvalidTag):
				migration.check(conn)

		class Damaged:
			def execute(self, query):
				return self

			def fetchone(self):
				return ('row 3 missing from index',)
		with self.assertRaisesRegex(ValueError, 'integrity'):
			migration.check(Damaged())

	async def test_missing_key_stops_initialization(self):
		before = dump(config.DB_PATH)
		with patch.dict(os.environ, BUNNY_KEY_FILE=str(self.root / 'lost')), self.assertRaises(FileNotFoundError):
			await db.init_db()
		self.assertEqual(dump(config.DB_PATH), before)

	async def test_snapshots_keep_three_newest(self):
		folder = snapshots.folder()
		for stamp in (1, 2, 3):
			snapshots.save(folder, b'data', stamp)
		await db.init_db()
		self.assertEqual(len(list(folder.glob('*.sealed'))), 3)
		snapshots.save(folder, b'data', 4)
		await db.init_db()
		self.assertEqual({path.name for path in folder.glob('*.sealed')}, {f'before-{n}.sealed' for n in (2, 3, 4)})


class Files(Case):
	def test_failed_replace_keeps_the_previous_file_and_no_leftovers(self):
		target = self.root / 'nested' / 'state'
		snapshots.atomic(target, b'first')
		self.assertEqual(target.read_bytes(), b'first')
		with patch.object(snapshots.os, 'replace', side_effect=OSError), self.assertRaises(OSError):
			snapshots.atomic(target, b'second')
		self.assertEqual(target.read_bytes(), b'first')
		self.assertEqual([path.name for path in target.parent.iterdir()], ['state'])
		with self.assertRaises(FileExistsError):
			snapshots.atomic(target, b'third', exclusive=True)
		self.assertEqual(target.read_bytes(), b'first')

	@unittest.skipIf(os.name == 'nt', 'POSIX permissions')
	def test_private_files_are_readable_by_the_owner_only(self):
		target = self.root / 'fresh' / 'state'
		snapshots.atomic(target, b'value')
		self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
		self.assertEqual(stat.S_IMODE(target.parent.stat().st_mode), 0o700)
		self.assertEqual(stat.S_IMODE(vault.key_path().stat().st_mode) & 0o077, 0)

	def test_written_bytes_reach_the_disk_before_the_name(self):
		steps = []
		sync, replace = os.fsync, os.replace
		with (patch.object(snapshots.os, 'fsync', side_effect=lambda fd: (steps.append('sync'), sync(fd))),
				patch.object(snapshots.os, 'replace', side_effect=lambda *names: (steps.append('replace'), replace(*names)))):
			snapshots.atomic(self.root / 'ordered', b'value')
		self.assertEqual(steps[:2], ['sync', 'replace'])
		# ويندوز لا يسمح بمزامنة المجلد نفسه.
		self.assertEqual(steps[2:], [] if os.name == 'nt' else ['sync'])


class Connection(Case):
	async def test_every_connection_enforces_relations(self):
		with closing(db.get_connection()) as conn:
			self.assertEqual(conn.execute('PRAGMA foreign_keys').fetchone()[0], 1)

	async def test_pool_is_durable_and_closed_for_real(self):
		self.addAsyncCleanup(db.close_pool)
		await db.open_pool()
		conn = db.pool
		self.assertEqual(conn.execute('PRAGMA synchronous').fetchone()[0], 2)
		self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
		await db.open_pool()
		self.assertIs(db.pool, conn)
		await db.close_pool()
		self.assertIsNone(db.pool)
		with self.assertRaises(sqlite3.ProgrammingError):
			conn.execute('SELECT 1')
		await db.close_pool()

	async def test_failed_write_is_rolled_back_and_locks_first(self):
		def half(conn):
			self.assertTrue(conn.in_transaction)
			conn.execute('UPDATE settings SET interval_ms=9 WHERE user_id=2')
			raise ValueError
		with self.assertRaises(ValueError):
			await db.run(half)
		self.assertNotEqual((await models.get_settings(2))['interval_ms'], 9)

		def read(conn):
			self.assertFalse(conn.in_transaction)
		await db.run(read, False)

	async def test_cache_serves_repeats_and_never_survives_a_write(self):
		self.addAsyncCleanup(db.close_pool)
		await db.open_pool()
		self.assertFalse(db.cache)
		query = 'SELECT interval_ms FROM settings WHERE user_id=?'
		first = await db.cached(query, (2,))
		with patch.object(db, '_run', side_effect=AssertionError('read twice')):
			self.assertIs(await db.cached(query, (2,)), first)
		await models.update_settings(2, interval_ms=777)
		self.assertFalse(db.cache)
		self.assertEqual((await db.cached(query, (2,)))[0], 777)
		with self.assertRaises(sqlite3.OperationalError):
			await db.execute('UPDATE missing SET a=1')
		self.assertFalse(db.cache)
		await db.cached(query, (2,))
		await db.close_pool()
		self.assertFalse(db.cache)

	async def test_cache_drops_the_least_recently_used(self):
		self.addAsyncCleanup(db.close_pool)
		await db.open_pool()
		for number in range(4096):
			db.cache['fill', number] = number
		self.assertEqual(await db.cached('SELECT 1'), await db.cached('SELECT 1'))
		self.assertEqual(len(db.cache), 4096)
		self.assertNotIn(('fill', 0), db.cache)
		await db.cached('SELECT 1')
		db.cache.move_to_end(('fill', 1))
		await db.cached('SELECT 1')
		self.assertEqual(next(reversed(db.cache)), ('SELECT 1', ()))

	async def test_reads_reopen_a_closed_pool_once(self):
		self.addAsyncCleanup(db.close_pool)
		await db.open_pool()
		db.pool.close()
		self.assertEqual((await db.cached('SELECT 5'))[0], 5)
		self.assertEqual(db.pool.execute('SELECT 1').fetchone()[0], 1)
		# خطأ برمجي آخر لا يعيد فتح الاتصال.
		current = db.pool
		with self.assertRaises(sqlite3.ProgrammingError):
			await db.fetchone('SELECT ?', (1, 2))
		self.assertIs(db.pool, current)

	async def test_session_envelope_is_bound_to_its_key_and_label(self):
		# قيمة قديمة غير مشفّرة تمر كما هي، وأي غلاف مشفّر يجب أن يكون صحيحًا.
		self.assertEqual(vault.decrypt(2, 'plain'), 'plain')
		self.assertEqual(vault.encrypt(2, ''), '')
		sealed = vault.encrypt(2, 'demo').partition(':v1:')[2]
		for label in ('пример', 'a1', '', 'two words'):
			with self.subTest(label=label), self.assertRaisesRegex(ValueError, 'envelope'):
				vault.decrypt(2, f'{label}:v1:{sealed}')
		vault.key_path().write_bytes(b'short')
		with self.assertRaisesRegex(ValueError, 'Invalid Bunny key'):
			vault.decrypt(2, f'bunny:v1:{sealed}')


class Restore(test_recovery.Archives):
	"""Runs on the same real archives as test_recovery, one failure at a time."""
	async def test_damaged_current_database_is_never_replaced(self):
		digest = await self.create()
		await db.close_pool()
		before = dump(config.DB_PATH)
		with patch.object(migration, 'check', side_effect=[None, ValueError('damaged')]) as check, patch.object(snapshots, 'save') as save:
			# الفحص الأول للنسخة، والثاني للقاعدة الحالية قبل أي نسخ أو تغيير.
			with self.assertRaisesRegex(ValueError, 'damaged'):
				await db.complete(restore.apply, self.file, digest)
			self.assertEqual(check.call_count, 2)
			save.assert_not_called()
		self.assertEqual(dump(config.DB_PATH), before)
		self.assertIsNone(restore.read_marker())

	async def test_clean_restore_is_confirmed_and_keeps_no_journal(self):
		digest = await self.create()
		await db.close_pool()
		for target, problem in (('new', None), ('other', ValueError('unproven'))):
			(self.root / target).mkdir()
			with patch.object(config, 'DB_PATH', str(self.root / target / 'x.db')), patch.object(restore, 'committed', wraps=restore.committed) as committed:
				committed.side_effect = problem
				if problem:
					with self.assertRaisesRegex(ValueError, 'unproven'):
						await db.complete(restore.apply, self.file, digest, True)
				else:
					await db.complete(restore.apply, self.file, digest, True)
					self.assertIsNone(restore.read_marker())
				committed.assert_called_once_with()

	async def test_old_duplicates_in_the_backup_are_cleaned(self):
		digest = await self.create()
		with patch.object(migration, 'ensure_mutes', wraps=migration.ensure_mutes) as clean:
			await db.complete(restore.apply, self.file, digest)
		clean.assert_called_once()


	async def test_current_data_is_saved_before_a_merge(self):
		digest = await self.create()
		await models.update_settings(2, interval_ms=4321)
		await db.close_pool()
		self.assertTrue(await db.archive_job(restore.apply, self.file, digest))
		saved = max(snapshots.folder().glob('before-*.sealed'))
		with closing(sqlite3.connect(':memory:')) as conn:
			conn.deserialize(snapshots.read(saved))
			self.assertEqual(conn.execute('SELECT interval_ms FROM settings WHERE user_id=2').fetchone()[0], 4321)
		self.assertEqual((await models.get_settings(2))['interval_ms'], 1000)

	async def test_unsaved_current_data_blocks_the_merge(self):
		digest = await self.create()
		await models.update_settings(2, interval_ms=4321)
		await db.close_pool()
		with patch.object(snapshots, 'save', side_effect=OSError), self.assertRaises(OSError):
			await db.archive_job(restore.apply, self.file, digest)
		self.assertEqual((await models.get_settings(2))['interval_ms'], 4321)
		self.assertIsNone(restore.read_marker())

	async def test_owner_restrictions_win_over_the_archive(self):
		await db.execute("INSERT INTO restricted_features VALUES ('send')")
		digest = await self.create()
		await db.execute('DELETE FROM restricted_features')
		await db.execute("INSERT INTO restricted_features VALUES ('kick')")
		await db.close_pool()
		await db.archive_job(restore.apply, self.file, digest)
		self.assertEqual([row[0] for row in await db.fetchall('SELECT feature FROM restricted_features')], ['kick'])

	async def test_removed_member_leaves_nothing_behind(self):
		await models.add_muted_user(2, 5, 'chat', 7, 'name')
		await models.add_monitored_user(2, 8, 'name')
		digest = await self.create()
		await models.remove_user(2)
		await db.close_pool()
		await db.archive_job(restore.apply, self.file, digest)
		for table, column in (('users', 'user_id'), ('settings', 'user_id'), ('lists', 'user_id'), ('sessions', 'user_id'),
				('muted_users', 'db_user_id'), ('monitored_users', 'db_user_id')):
			self.assertFalse(await db.fetchall(f'SELECT 1 FROM {table} WHERE {column}=2'), table)

	async def test_member_added_after_the_backup_keeps_access_but_stays_off(self):
		digest = await self.create()
		await models.add_user(3, 'later')
		await models.save_session(3, 'later-session')
		await db.close_pool()
		await db.archive_job(restore.apply, self.file, digest)
		self.assertEqual((await models.get_user(3))['username'], 'later')
		self.assertTrue(await models.allowed(3))
		self.assertFalse((await models.get_settings(3))['is_active'])
		self.assertEqual(await models.get_session(3), 'later-session')

	async def test_changed_archive_is_refused(self):
		digest = await self.create()
		with self.file.open('ab') as file:
			file.write(b'x')
		before = dump(config.DB_PATH)
		with self.assertRaisesRegex(ValueError, 'Backup changed'):
			await db.archive_job(restore.apply, self.file, digest)
		self.assertEqual(dump(config.DB_PATH), before)

	async def test_unsettled_operation_blocks_a_new_restore(self):
		digest = await self.create()
		self.journal('committed', [])
		record = restore.marker_path().read_bytes()
		with self.assertRaisesRegex(ValueError, 'Pending restore'):
			await db.archive_job(restore.apply, self.file, digest)
		self.assertEqual(restore.marker_path().read_bytes(), record)
		# بعد تسوية السجل نفسه تنجح الاستعادة.
		self.journal('files', [self.entry(self.path, 'identical')])
		await db.close_pool()
		self.assertTrue(await db.archive_job(restore.apply, self.file, digest))

	async def test_empty_placeholder_is_filled_and_returns_on_failure(self):
		digest = await self.create()
		content = self.path.read_bytes()
		await db.close_pool()
		self.path.write_bytes(b'')
		with patch.object(restore.os, 'link', side_effect=OSError), self.assertRaises(OSError):
			await db.archive_job(restore.apply, self.file, digest)
		self.assertEqual(self.path.read_bytes(), b'')
		self.assertEqual([path.name for path in self.path.parent.iterdir()], [self.path.name])
		self.assertEqual(restore.reconcile(), 'rolled_back')
		await db.archive_job(restore.apply, self.file, digest)
		self.assertEqual(self.path.read_bytes(), content)

	async def test_second_file_failure_removes_the_first(self):
		other = self.path.with_name('second')
		other.write_bytes(b'second')
		await models.add_list(2, 'more', [dict(file_path=str(other), type='sticker')])
		digest = await self.create()
		await db.close_pool()
		self.path.unlink()
		other.unlink()
		link = os.link

		def second_fails(source, target):
			if fake.call_count == 2:
				raise OSError
			link(source, target)
		with patch.object(restore.os, 'link', side_effect=second_fails) as fake, self.assertRaises(OSError):
			await db.archive_job(restore.apply, self.file, digest)
		self.assertEqual(fake.call_count, 2)
		self.assertFalse(list(self.path.parent.iterdir()))

	async def test_commit_that_cannot_be_verified_is_not_reported_as_success(self):
		digest = await self.create()
		await db.close_pool()
		original = restore.reconcile

		def damaged():
			self.path.write_bytes(b'changed')
			return original()
		with patch.object(restore, 'reconcile', damaged), self.assertLogs(level='ERROR'):
			with self.assertRaisesRegex(ValueError, 'requires reconciliation'):
				await db.archive_job(restore.apply, self.file, digest)
		self.assertEqual(restore.read_marker()['phase'], 'committed')

	async def test_every_unproven_journal_is_kept_and_changes_nothing(self):
		entry = self.entry(self.path, 'identical')
		outside = self.root / 'outside'
		outside.write_bytes(self.path.read_bytes())
		link = self.path.with_name('link')
		cases = [
			dict(id=''), dict(digest=''), dict(after=''), dict(mode='other'), dict(phase='other'), dict(files={'name': 1}),
			dict(files=[entry, entry]), dict(files=[dict(entry, kind='other')]), dict(files=[dict(entry, name='media/2/../demo')]),
			dict(files=[dict(entry, name='media/x/demo')]), dict(files=[dict(entry, sha256='A' * 64)]),
			dict(files=[dict(entry, sha256='0' * 64)]), dict(before='c' * 64),
		]
		content = self.path.read_bytes()
		for change in cases:
			with self.subTest(change=change):
				self.journal('files', [entry])
				record = json.loads(restore.marker_path().read_text()) | change
				restore.marker_path().write_text(json.dumps(record))
				self.assertEqual(restore.reconcile(), 'blocked')
				self.assertEqual(json.loads(restore.marker_path().read_text()), record)
				self.assertEqual(self.path.read_bytes(), content)
		if os.name != 'nt':
			link.symlink_to(outside)
			self.journal('files', [dict(entry, name='media/2/link', kind='new')])
			self.assertEqual(restore.reconcile(), 'blocked')
			self.assertTrue(outside.exists())
			link.unlink()
		self.journal('files', [entry])
		self.assertEqual(restore.reconcile(), 'rolled_back')

	async def test_old_unverifiable_marker_blocks_startup(self):
		self.journal('files', [self.entry(self.path, 'identical')])
		restore.legacy_path().write_text('{}')
		self.assertEqual(restore.reconcile(), 'blocked')
		restore.marker_path().unlink()
		self.assertEqual(restore.read_marker(), {})
		self.assertEqual(restore.reconcile(), 'blocked')
		clear_marker()
		self.assertEqual(restore.reconcile(), 'none')

	async def test_recovery_record_without_database_rolls_back(self):
		fresh = self.path.with_name('fresh')
		fresh.write_bytes(b'x')
		for mode, expected in (('merge', 'blocked'), ('recovery', 'rolled_back')):
			with patch.object(config, 'DB_PATH', str(self.root / 'absent.db')):
				restore.write_marker('files', 'a' * 64, mode, after='b' * 64, files=[self.entry(fresh, 'new')])
				self.assertEqual(restore.reconcile(), expected)
			self.assertEqual(fresh.exists(), mode == 'merge')

	async def test_marker_that_cannot_be_deleted_keeps_the_bot_stopped(self):
		with patch.object(config, 'DB_PATH', str(self.root / 'absent.db')):
			restore.write_marker('files', 'a' * 64, 'recovery', after='b' * 64, files=[self.entry(self.path, 'identical')])
			with patch.object(Path, 'unlink', side_effect=PermissionError):
				self.assertEqual(restore.reconcile(), 'blocked')
			self.assertIsNotNone(restore.read_marker())
			self.assertEqual(restore.reconcile(), 'rolled_back')

	async def test_archive_with_broken_relations_or_old_schema_is_refused(self):
		with closing(sqlite3.connect(':memory:')) as conn:
			with closing(sqlite3.connect(config.DB_PATH)) as source:
				source.backup(conn)
			self.assertEqual(list(archive.validate(conn)), ['media/2/demo'])
			self.assertEqual(conn.execute('PRAGMA trusted_schema').fetchone()[0], 0)
			conn.execute('PRAGMA foreign_keys=OFF')
			conn.execute("INSERT INTO lists(user_id,name,content) VALUES (404,'orphan','[]')")
			self.assertTrue(conn.execute('PRAGMA foreign_key_check').fetchall())
			with self.assertRaisesRegex(ValueError, 'Incompatible data'):
				archive.validate(conn)
			conn.execute('DELETE FROM lists WHERE user_id=404')
			archive.validate(conn)
			conn.execute('ALTER TABLE commands DROP COLUMN delete_end_keyword')
			with self.assertRaisesRegex(ValueError, 'Incompatible data'):
				archive.validate(conn)

	async def test_archive_checks_sessions_and_media_locations(self):
		with closing(sqlite3.connect(':memory:')) as conn:
			with closing(sqlite3.connect(config.DB_PATH)) as source:
				source.backup(conn)
			for path in ('data/media/2/deep/file', 'data/media/name/file', 'data/media/file'):
				conn.execute("UPDATE lists SET content=?", (json.dumps([dict(file_path=path, type='media')]),))
				with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'Invalid media path'):
					archive.validate(conn)
			conn.execute("UPDATE lists SET content='[]'")
			self.assertEqual(archive.validate(conn), {})
			conn.execute("UPDATE sessions SET session_string=?", (vault.encrypt(9, 'x'),))
			with self.assertRaises(InvalidTag):
				archive.validate(conn)

	async def test_archive_with_extra_or_missing_entries_is_refused(self):
		from zipfile import ZipFile
		with closing(sqlite3.connect(config.DB_PATH)) as source:
			data = snapshots.serialize(source)
		for names in ((), ('media/2/demo', 'media/2/extra')):
			with self.file.open('wb') as stream:
				writer = archive.Writer(stream)
				with ZipFile(writer, 'w') as packed:
					packed.writestr('database.sqlite', data)
					for name in names:
						packed.writestr(name, b'x')
				writer.finish()
			with self.subTest(names=names), self.assertRaisesRegex(ValueError, 'contents mismatch'):
				archive.verify(self.file)

	async def test_encrypted_stream_boundaries(self):
		for size in (0, 1, archive.chunk - 1, archive.chunk, archive.chunk + 1, 2 * archive.chunk):
			content = os.urandom(size)
			with self.file.open('wb') as stream:
				writer = archive.Writer(stream)
				writer.write(content)
				writer.finish()
			with self.subTest(size=size), self.file.open('rb') as stream:
				reader = archive.Reader(stream)
				self.assertEqual(reader.size, size)
				self.assertEqual(reader.readall(), content)
				reader.seek(-min(3, size), 2)
				self.assertEqual(reader.read(), content[max(0, size - 3):])
				self.assertEqual(reader.tell(), size)
			raw = self.file.read_bytes()
			self.file.write_bytes(raw[:-1])
			with self.subTest(size=size, cut=True), self.file.open('rb') as stream, self.assertRaises((InvalidTag, ValueError)):
				archive.Reader(stream)
		# حذف آخر جزء كامل يُكتشف عند الفتح، قبل قراءة أي بيانات.
		self.file.write_bytes(raw[:archive.header + 2 * archive.step])
		with self.file.open('rb') as stream, self.assertRaisesRegex(ValueError, 'Incomplete'):
			archive.Reader(stream)

	async def test_archive_belongs_to_owner_and_password(self):
		await self.create()
		with patch.object(config, 'OWNER_ID', 9), self.assertRaises(InvalidTag):
			archive.verify(self.file)
		for value in ('', '   '):
			with patch.dict(os.environ, BACKUP_PASSWORD=value), self.assertRaisesRegex(ValueError, 'password missing'):
				archive.verify(self.file)
		self.file.write_bytes(b'NotABackup__' + self.file.read_bytes()[12:])
		with self.assertRaisesRegex(ValueError, 'Invalid backup'):
			archive.verify(self.file)
