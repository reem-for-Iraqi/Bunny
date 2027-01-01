import asyncio
import json
import os
import sqlite3
import tempfile
from contextlib import chdir, closing
from pathlib import Path
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch

from cryptography.exceptions import InvalidTag

import config
from database import archive, db, models, restore, snapshots
from managers import backups, recovery
from tests.support import Case, clear_marker


class Archives(Case):
	"""Real encrypted archives and journals. Shared with test_data_safety."""
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(chdir(self.root))
		self.enterContext(patch.dict(os.environ, BACKUP_PASSWORD=os.urandom(24).hex()))
		self.addAsyncCleanup(db.close_pool)
		await db.open_pool()
		self.file = self.root / 'sample.bunny'
		self.path = Path('data/media/2/demo')
		self.path.parent.mkdir(parents=True)
		self.path.write_bytes(os.urandom(1123456))
		await models.add_list(2,'demo',[dict(file_path=str(self.path),type='sticker')])
		await models.save_session(2,'example')

	async def create(self):
		await db.complete(archive.create, self.file)
		return archive.digest(self.file)

	def entry(self, path, kind):
		return dict(name=path.relative_to('data').as_posix(), kind=kind, sha256=archive.digest(path))

	def journal(self, phase, files):
		with closing(sqlite3.connect(config.DB_PATH)) as conn:
			current = restore.identity(conn)
		restore.write_marker(phase, 'a' * 64, 'merge', before=current,
			after=current if phase == 'committed' else 'b' * 64, files=files)


class Recovery(Archives):
	async def test_repeat_preference_round_trip_and_old_archive(self):
		legacy = await self.create()
		old_file = self.file.rename(self.root / 'old.bunny')
		self.assertFalse((await models.get_settings(2))['repeat_list'])
		await models.update_settings(2, repeat_list=True)
		current = await self.create()
		await db.close_pool()
		await db.archive_job(restore.apply, old_file, legacy)
		self.assertFalse((await models.get_settings(2))['repeat_list'])
		self.assertEqual(await models.get_session(2), 'example')
		self.assertTrue(await models.get_list(1, 2))
		await models.update_settings(2, repeat_list=True)
		await db.init_db()
		self.assertTrue((await models.get_settings(2))['repeat_list'])
		await models.update_settings(2, repeat_list=False)
		await db.archive_job(restore.apply, self.file, current)
		self.assertTrue((await models.get_settings(2))['repeat_list'])
		self.assertFalse((await models.get_settings(1))['repeat_list'])

	async def test_restore_keeps_exclusions_added_after_the_backup(self):
		await models.toggle_excluded_messages(-1005, [1])
		await models.toggle_excluded_messages(-1005, [5, 6], 77)
		digest = await self.create()
		await models.toggle_excluded_messages(-1005, [1])
		await models.toggle_excluded_messages(-1005, [9])
		await models.toggle_excluded_messages(-1006, [3, 4], 88)
		await db.close_pool()
		await db.archive_job(restore.apply, self.file, digest)
		rows = await db.fetchall('SELECT chat_id, message_id, group_id FROM excluded_messages ORDER BY chat_id, message_id')
		self.assertEqual([tuple(row) for row in rows], [(-1006, 3, 88), (-1006, 4, 88), (-1005, 1, None), (-1005, 5, 77), (-1005, 6, 77), (-1005, 9, None)])

	async def test_restore_marker_reported(self):
		from database import restore
		from managers import startup
		# البند 141: علامة استعادة متبقية تُبلَّغ وتُغلق قبل بدء الجلسات.
		self.journal('committed', [self.entry(self.path, 'identical')])
		self.assertTrue(restore.marker_path().is_file())
		self.assertEqual(restore.read_marker()['phase'], 'committed')
		with patch.object(startup, 'notify', AsyncMock()) as notify:
			await startup.restore_report()
		notify.assert_awaited_once_with('Bunny · ' + startup.i18n.text(1, 'owner.restore_verified'))
		self.assertFalse(restore.marker_path().is_file())
		await startup.restore_report()
		self.assertFalse(restore.marker_path().is_file())

	async def test_person_command_word_is_optional_in_old_archives(self):
		legacy = await self.create()
		old = self.file.rename(self.root / 'old.bunny')
		self.assertEqual((await models.get_commands())['delete_user_keyword'], 'deluser')
		await models.update_commands(delete_user_keyword='امسحه')
		self.assertEqual((await models.get_commands())['delete_user_keyword'], 'امسحه')
		await db.close_pool()
		await db.archive_job(restore.apply, self.file, await self.create())
		self.assertEqual((await models.get_commands())['delete_user_keyword'], 'امسحه')
		await db.close_pool()
		await db.archive_job(restore.apply, old, legacy)
		self.assertEqual((await models.get_commands())['delete_user_keyword'], 'deluser')
		await models.update_commands(repeat_keyword=' DelUser ')
		self.assertNotIn('delete_user_keyword', await models.get_commands())

	async def test_partial_archive_restores_without_its_missing_media(self):
		await models.add_list(2, 'more', [dict(file_path='data/media/2/gone', type='media')])
		digest = await self.create()
		await models.update_settings(2, interval_ms=777)
		await db.close_pool()
		await db.archive_job(restore.apply, self.file, digest)
		self.assertNotEqual((await models.get_settings(2))['interval_ms'], 777)
		self.assertIsNone(restore.read_marker())
		self.assertEqual(restore.reconcile(), 'none')
		with patch.object(config, 'DB_PATH', str(self.root / 'clean' / 'bot.db')):
			(self.root / 'clean').mkdir()
			restore.apply(self.file, digest, True)
			self.assertIsNone(restore.read_marker())
			with closing(sqlite3.connect(config.DB_PATH)) as conn:
				self.assertEqual(set(archive.media_files(conn)), {'media/2/demo', 'media/2/gone'})

	async def test_only_the_recorded_media_may_be_missing(self):
		await models.add_list(2, 'more', [dict(file_path='data/media/2/gone', type='media')])
		with closing(sqlite3.connect(config.DB_PATH)) as conn:
			after = restore.identity(conn)
		good = self.entry(self.path, 'identical')
		for missing, result in ((['media/2/gone'], 'finished'), ([], 'blocked'), (['media/2/other'], 'blocked'), ('media/2/gone', 'blocked'),
				(['media/2/gone', 'media/2/demo'], 'blocked'), (['media/2/gone', 'media/2/extra'], 'blocked')):
			with self.subTest(missing=missing):
				restore.write_marker('committed', 'a' * 64, 'merge', before=after, after=after, files=[good])
				value = json.loads(restore.marker_path().read_text())
				restore.marker_path().write_text(json.dumps(value | dict(missing=missing)))
				self.assertEqual(restore.reconcile(), result)
				clear_marker()

	async def test_rollback_notice_is_distinct_from_commit(self):
		from managers import startup
		self.journal('files', [self.entry(self.path, 'identical')])
		with patch.object(startup, 'notify', AsyncMock()) as notify:
			await startup.restore_report()
			await startup.restore_report()
			notify.assert_awaited_once_with('Bunny · ' + startup.i18n.text(1, 'owner.restore_rolled_back'))

	async def test_marker_without_database_blocks_startup(self):
		# R09: علامة استعادة بلا قاعدة سليمة = دليل غير كافٍ: تُحفظ وتُمنع الإقلاعة.
		from database import restore
		from managers import startup
		with tempfile.TemporaryDirectory() as folder:
			with patch.object(config, 'DB_PATH', str(Path(folder) / 'missing.db')):
				restore.write_marker('files', 'a' * 64, 'merge')
				with patch.object(startup, 'notify', AsyncMock()) as notify:
					with self.assertRaises(ValueError):
						await startup.restore_report()
				notify.assert_awaited_once()
				self.assertTrue(restore.marker_path().is_file())
				self.assertEqual(restore.read_marker()['mode'], 'merge')
				self.assertEqual(restore.read_marker()['digest'], 'a' * 64)

	async def test_failed_install_keeps_evidence_marker(self):
		# R09: فشل التثبيت لا يمحو العلامة؛ تبقى دليلاً حتى تسوية الإقلاع.
		digest = await self.create()
		with patch.object(restore, 'install_files', side_effect=OSError('disk')):
			with self.assertRaises(OSError):
				await db.complete(restore.apply, self.file, digest)
		self.assertTrue(restore.marker_path().is_file())
		self.assertEqual(restore.read_marker()['mode'], 'merge')
		# R09/4: الهوية قبل العملية مطابقة بعد التراجع، فتُسوّى كرجوع مُثبت لا كنجاح.
		self.assertEqual(restore.reconcile(), 'rolled_back')
		self.assertEqual(restore.read_marker(), None)
		self.assertFalse(restore.marker_path().is_file())

	async def test_pending_record_carries_identity_without_content(self):
		# R09/2: السجل الدائم يحمل هوية العملية والهوية قبل/بعد وبيان الملفات، بلا أسرار ولا محتوى قاعدة.
		before = archive.digest(Path(config.DB_PATH).resolve())
		restore.write_marker("files", "a" * 64, "merge", before=before, after="b" * 64,
			files=[{"name": "media/2/demo", "kind": "new"}])
		record = restore.read_marker()
		self.assertEqual(len(record["id"]), 32)
		self.assertEqual((record["phase"], record["mode"], record["digest"]), ("files", "merge", "a" * 64))
		self.assertEqual((record["before"], record["after"]), (before, "b" * 64))
		self.assertEqual(record["files"], [{"name": "media/2/demo", "kind": "new"}])
		text = restore.marker_path().read_text()
		self.assertNotIn("session_string", text)
		clear_marker()

	async def test_reconcile_matches_committed_identity(self):
		self.journal('committed', [self.entry(self.path, 'new')])
		self.assertEqual(restore.reconcile(), 'finished')
		self.assertTrue(self.path.exists())

	async def test_conflict_prevents_partial_rollback_and_preserves_evidence(self):
		other = self.path.with_name('other')
		other.write_bytes(b'present')
		self.journal('files', [self.entry(self.path, 'new'), self.entry(other, 'placeholder')])
		other.write_bytes(b'changed')
		for _ in range(2):
			self.assertEqual(restore.reconcile(), 'blocked')
			self.assertTrue(self.path.exists())
			self.assertTrue(restore.marker_path().exists())
		other.write_bytes(b'')
		self.assertEqual(restore.reconcile(), 'rolled_back')
		self.assertFalse(self.path.exists())
		self.assertEqual(other.read_bytes(), b'')

	async def test_journal_rejects_inventory_drift_or_missing_proof(self):
		self.journal('committed', [])
		self.assertEqual(restore.reconcile(), 'blocked')
		entry = self.entry(self.path, 'identical')
		self.journal('committed', [dict(entry, sha256='invalid')])
		self.assertEqual(restore.reconcile(), 'blocked')
		restore.write_marker('committed', 'x', 'merge', after='a'*64, files=[entry])
		self.assertEqual(restore.reconcile(), 'blocked')
		restore.write_marker('files', files=[])
		self.assertEqual(restore.reconcile(), 'blocked')
		self.assertTrue(self.path.exists())

	async def test_upgrade_report_retained_until_delivery(self):
		from database import migration
		from managers import startup
		from utils import localization
		with closing(sqlite3.connect(':memory:')) as conn:
			empty = migration.counts(conn)
			self.assertIsNone(empty['sessions'])
			self.assertIsNone(empty['items'])
			conn.execute('CREATE TABLE lists (content TEXT)')
			conn.execute("INSERT INTO lists VALUES ('invalid')")
			conn.execute('CREATE TABLE sessions (user_id INTEGER, session_string TEXT)')
			conn.execute("INSERT INTO sessions VALUES (2,'damaged')")
			with patch.object(migration.vault, 'decrypt', side_effect=ValueError):
				counts = migration.counts(conn)
			self.assertEqual((counts['missing'], counts['failed']), (1, 1))
		migration.report(empty, counts)
		report = self.root / '.upgrade-report.json'
		with patch.object(startup, 'notify', AsyncMock(side_effect=[False, True])) as notify:
			await startup.upgrade_report()
			self.assertTrue(report.exists())
			self.assertIn(localization.text(1, 'owner.upgrade_partial'), notify.await_args.args[0])
			await startup.upgrade_report()
			self.assertFalse(report.exists())
			report.write_text('{')
			await startup.upgrade_report()
			self.assertEqual(notify.await_count, 2)

	async def test_blocked_restore_never_resumes_sessions(self):
		self.journal('committed', [])
		with patch.object(recovery, 'load_state', AsyncMock()) as load, patch.object(recovery, 'resume', AsyncMock()) as resume:
			with self.assertRaises(ValueError):
				await recovery.reopen(False)
			load.assert_not_awaited()
			resume.assert_not_awaited()
		self.assertTrue(restore.marker_path().exists())

	async def test_reconcile_requires_media(self):
		self.journal('committed', [self.entry(self.path, 'new')])
		self.path.unlink()
		self.assertEqual(restore.reconcile(), 'blocked')
		self.assertTrue(restore.marker_path().exists())

	async def test_reconcile_rolls_back_only_files_the_operation_created(self):
		fresh = self.path.with_name('fresh')
		fresh.write_bytes(b'x')
		self.journal('files', [self.entry(fresh, 'new'), self.entry(self.path, 'identical')])
		self.assertEqual(restore.reconcile(), 'rolled_back')
		self.assertFalse(fresh.exists())
		self.assertTrue(self.path.exists())
		self.assertIsNone(restore.read_marker())

	async def test_placeholder_rollback_is_repeatable(self):
		self.journal('files', [self.entry(self.path, 'placeholder')])
		self.assertEqual(restore.reconcile(), 'rolled_back')
		self.assertEqual(self.path.read_bytes(), b'')
		self.assertEqual(restore.reconcile(), 'none')

	async def test_reconcile_ignores_untrusted_paths_in_the_record(self):
		outside = self.root / 'outside.txt'
		outside.write_text('keep')
		self.journal('files', [dict(name='media/../outside.txt', kind='new', sha256=archive.digest(outside))])
		self.assertEqual(restore.reconcile(), 'blocked')
		self.assertTrue(outside.exists())
		self.assertIsNotNone(restore.read_marker())

	async def test_corrupted_record_blocks_and_is_preserved(self):
		# R09/4: سجل تالف أو بلا هوية لا يُحكم بالمرحلة، ويبقى دليلاً.
		restore.marker_path().write_text("{not json")
		self.assertEqual(restore.reconcile(), "blocked")
		self.assertTrue(restore.marker_path().is_file())
		clear_marker()
	async def test_snapshot(self):
		digest = await self.create()
		content = self.path.read_bytes()
		self.path.unlink()
		await models.update_settings(2,interval_ms=5000)
		await db.close_pool()
		await db.complete(restore.apply,self.file,digest)
		self.assertEqual(await models.get_session(2),'example')
		self.assertEqual((await models.get_settings(2))['interval_ms'],1000)
		self.assertEqual(content,self.path.read_bytes())

	async def test_corrupt(self):
		digest = await self.create()
		with patch.dict(os.environ,BACKUP_PASSWORD=os.urandom(24).hex()):
			with self.assertRaises(InvalidTag):
				await db.complete(restore.apply,self.file,digest)
		data = bytearray(self.file.read_bytes())
		data[200] ^= 1
		self.file.write_bytes(data)
		with self.assertRaises(InvalidTag):
			await db.complete(restore.apply,self.file,archive.digest(self.file))
		self.assertEqual(await models.get_session(2),'example')

	async def test_revoked(self):
		digest = await self.create()
		await models.remove_user(2)
		await db.close_pool()
		await db.complete(restore.apply,self.file,digest)
		self.assertFalse(await models.allowed(2))
		self.assertIsNone(await models.get_session(2))

	async def test_clean_restore(self):
		digest = await self.create()
		await db.close_pool()
		with patch.object(config,'DB_PATH',str(self.root/'new.db')):
			await db.complete(restore.apply,self.file,digest,True)
			self.assertEqual(await models.get_session(2),'example')
			with self.assertRaises(ValueError):
				await db.complete(restore.apply,self.file,digest,True)

	async def test_old_snapshot(self):
		folder = snapshots.folder()
		folder.mkdir(exist_ok=True)
		with closing(sqlite3.connect(folder/'before-old.sqlite')) as conn:
			conn.execute('CREATE TABLE example(name TEXT)')
			conn.execute("INSERT INTO example VALUES ('sample')")
			conn.commit()
		await db.init_db()
		self.assertFalse(list(folder.glob('*.sqlite')))
		self.assertIn(b'sample',snapshots.read(next(folder.glob('*.sealed'))))

	async def test_rotation(self):
		bot = AsyncMock()
		chat = Record()
		items = [dict(id=i,doc=i) for i in range(5)]
		data = dict(entries=items)
		bot.get_messages.side_effect = [Record(document=Record(id=0),chat_id=11),None]
		with patch.object(backups.utils,'get_peer_id',return_value=11):
			await backups.rotate(bot,chat,data)
		bot.delete_messages.assert_awaited_once_with(chat,[0])
		self.assertEqual(len(backups.state()['entries']),4)

	async def test_upload_failure(self):
		bot = AsyncMock()
		bot.send_file.side_effect = TimeoutError()
		backups.store(dict(entries=[dict(id=i) for i in range(4)],channel=123,next=0))
		with patch.object(backups,'target',AsyncMock()), self.assertRaises(TimeoutError):
			await backups.save(bot)
		self.assertEqual(len(backups.state()['entries']),4)
		bot.delete_messages.assert_not_awaited()

	async def test_no_confirmation(self):
		with self.assertRaises(ValueError):
			await recovery.confirm('invalid')

	async def test_cached_permissions(self):
		self.assertTrue(await models.allowed(2))
		await db.execute('UPDATE users SET is_paused=1 WHERE user_id=2')
		self.assertFalse(await models.allowed(2))
		await models.add_user(2)
		self.assertTrue(await models.allowed(2))
		await asyncio.gather(*(models.get_settings(2) for _ in range(100)))
		self.assertFalse(any('sessions' in query for query, params in db.cache))

	async def test_owner_logout(self):
		await models.save_session(1,'old')
		digest = await self.create()
		await db.execute('UPDATE sessions SET logout_pending=1 WHERE user_id=1')
		await models.update_settings(1,is_active=0)
		await models.save_session(2,'new')
		await db.close_pool()
		await db.complete(restore.apply,self.file,digest)
		self.assertIsNone(await models.get_session(1))
		self.assertTrue((await db.fetchone('SELECT logout_pending FROM sessions WHERE user_id=1'))[0])
		self.assertFalse((await models.get_settings(1))['is_active'])
		self.assertEqual(await models.get_session(2),'new')

	async def test_closed(self):
		db.pool.close()
		self.assertTrue(await models.allowed(2))

	async def test_sidecar(self):
		digest = await self.create()
		(self.root/'new.db-wal').touch()
		with patch.object(config,'DB_PATH',str(self.root/'new.db')), self.assertRaises(ValueError):
			await db.complete(restore.apply,self.file,digest,True)

	async def test_retry_download(self):
		bot = AsyncMock()
		bot.send_file.return_value = Record(id=1,document=Record(id=2))
		backups.store(dict(entries=[],channel=123,next=0))
		with patch.object(backups,'target',AsyncMock()), patch.object(backups,'get_file',side_effect=[TimeoutError(),TimeoutError(),None]) as get:
			with patch.object(backups.asyncio,'sleep',new_callable=AsyncMock):
				await backups.save(bot)
			self.assertEqual(get.await_count,3)
		bot.send_file.assert_awaited_once()
		self.assertEqual(len(backups.state()['entries']),1)

	async def test_failed_install(self):
		digest = await self.create()
		self.path.unlink()
		dest = self.root/'empty.db'
		with patch.object(config,'DB_PATH',str(dest)), patch.object(snapshots,'atomic',side_effect=OSError()):
			with self.assertRaises(OSError):
				await db.archive_job(restore.apply,self.file,digest,True)
		self.assertFalse(dest.exists())
		self.assertFalse(self.path.exists())

	async def test_conflicting_media(self):
		digest = await self.create()
		self.path.write_bytes(b'current')
		await models.update_settings(2,interval_ms=700)
		await db.close_pool()
		with self.assertRaises(ValueError):
			await db.archive_job(restore.apply,self.file,digest)
		self.assertEqual(self.path.read_bytes(),b'current')
		self.assertEqual((await models.get_settings(2))['interval_ms'],700)

	async def test_cleanup_warning(self):
		digest = await self.create()
		await db.close_pool()
		with patch.object(snapshots, 'prune', side_effect=OSError):
			self.assertIs(await db.archive_job(restore.apply, self.file, digest), False)
