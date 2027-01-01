import asyncio
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch
from telethon import events
import main
from database import db, models, media, snapshots
from handlers.owner import backup_job
from handlers.user import interaction_reply, reply_target, start_cmd
from handlers.user import list_text
from managers import access, backups, health, process_manager
from managers import session_link
from tests import check_quality
from tests.support import Case
from utils import logger, setup_env

class Reliability(Case):
	async def test_legacy_mutes(self):
		await db.execute('DROP INDEX unique_mute')
		for chat in (8, 8, 9):
			await db.execute('INSERT INTO muted_users(db_user_id, chat_id, target_user_id) VALUES(2, ?, 4)', (chat,))
		await db.init_db()
		self.assertTrue(list(snapshots.folder().glob('*.sealed')))
		await asyncio.gather(*(models.add_muted_user(2, 8, 'chat', 4, 'user') for _ in range(10)))
		rows = await models.get_muted_users(2)
		self.assertEqual(len(rows), 2)
		await models.remove_muted_user_by_id(2, next(r['id'] for r in rows if r['chat_id'] == 8))
		self.assertFalse(await models.is_user_muted(2, 8, 4))
		self.assertTrue(await models.is_user_muted(2, 9, 4))

	async def test_migration_rollback(self):
		await db.execute('DROP INDEX unique_mute')
		with patch.object(snapshots, 'before_upgrade', side_effect=OSError), self.assertRaises(OSError):
			await db.init_db()
		self.assertIsNotNone(await models.get_user(2))
		self.assertFalse(await db.fetchone("SELECT 1 FROM sqlite_master WHERE name='unique_mute'"))

	async def test_media(self):
		self.assertEqual(media.resolve(r'data\media\2\photo'), Path('data/media/2/photo').resolve())
		with self.assertRaises(ValueError):
			media.resolve(r'data\media\..\secret')

	async def test_access_denied(self):
		event = Record(sender_id=2, is_private=True, respond=AsyncMock(side_effect=OSError))
		with patch.object(models, 'get_user', side_effect=sqlite3.OperationalError), patch.object(asyncio, 'sleep', AsyncMock()) as wait:
			with self.assertRaises(events.StopPropagation):
				await access.check(event)
			self.assertEqual([x.args[0] for x in wait.await_args_list], [.1, .3])
		await db.execute('UPDATE users SET is_paused=1 WHERE user_id=2')
		with self.assertRaises(events.StopPropagation):
			await access.check(event)

	async def test_closing(self):
		bot = Record(closing=True)
		self.assertFalse(backup_job.launch(bot))
		with self.assertRaises(RuntimeError):
			await backups.save(bot)

	async def test_shutdown_logs_stubborn_task(self):
		# البند 152: مهمة تتجاهل الإلغاء لا تعلّق الإغلاق؛ يُسجَّل اسمها وينتهي بحد أقصى.
		bot = Record(active={}, disconnect=AsyncMock(), closing=False)
		release = asyncio.Event()
		async def stubborn():
			while not release.is_set():
				try:
					await asyncio.shield(release.wait())
				except asyncio.CancelledError:
					continue
		async def consume_phase(name, work, deadline):
			await work
		job = asyncio.create_task(stubborn())
		job.set_name("stubborn-job")
		try:
			with patch.object(main, "drain", AsyncMock(return_value={job})), \
					patch.object(main, "cleanup_sessions", AsyncMock()), \
					patch.object(main, "phase", side_effect=consume_phase):
				with self.assertLogs(level="ERROR") as logs:
					await asyncio.wait_for(main.shutdown(bot, [], budget=1, grace=.01), 8)
			self.assertIn("stubborn-job", "\n".join(logs.output))
		finally:
			release.set()
			job.cancel()
			await asyncio.gather(job, return_exceptions=True)

	async def test_late_archive(self):
		bot = Record(active={}, disconnect=AsyncMock())
		started = asyncio.Event()
		release = threading.Event()
		loop = asyncio.get_running_loop()
		def write():
			loop.call_soon_threadsafe(started.set)
			return release.wait(5)
		def cleanup():
			self.assertFalse(job.done())
			release.set()
		job = asyncio.create_task(db.archive_job(write))
		try:
			await asyncio.wait_for(started.wait(), 3)
			with patch.object(main.linking, 'close', AsyncMock(side_effect=cleanup)) as close:
				await main.shutdown(bot, [job], budget=2, grace=.01)
				close.assert_awaited_once()
				bot.disconnect.assert_awaited_once()
			self.assertTrue(release.is_set())
			self.assertTrue(job.done())
		finally:
			release.set()
			await asyncio.gather(job, return_exceptions=True)

	async def test_retry_session(self):
		await models.update_settings(2, is_active=1)
		with patch.object(models, 'get_session', side_effect=[sqlite3.OperationalError('busy')]*6 + ['ok']), patch.object(asyncio, 'sleep', AsyncMock()) as wait:
			self.assertEqual(await session_link.read_session(2), 'ok')
			self.assertEqual([c.args[0] for c in wait.await_args_list], [1,2,5,10,30,30])
			process_manager.blocked.add(2)
			self.assertIsNone(await session_link.read_session(2))

	async def test_lost_database(self):
		with patch.object(main.config, 'DB_PATH', str(self.root / 'missing.db')), patch.dict(os.environ, BACKUP_PASSWORD=''):
			with self.assertRaises(SystemExit):
				main.recovery_mode()
			os.environ['BACKUP_PASSWORD'] = os.urandom(16).hex()
			self.assertTrue(main.recovery_mode())
			self.assertFalse((self.root / 'missing.db').exists())

	async def test_ignore(self):
		if not Path('.git').exists():
			self.skipTest('Git checkout required')
		for path in ['database/recovery/channel.json', 'database/recovery/new', 'sample.bunny', 'other/a.bunny']:
			self.assertEqual(subprocess.run(['git','check-ignore','--no-index','-q',path]).returncode, 0)
		self.assertIn('**/*.bunny', Path('.dockerignore').read_text())

	async def test_complexity_limits(self):
		key = ('handlers/user/start_cmd.py','process_start_command')
		# R17: السقف هو القيمة المقاسة بعد آخر تخفيض، وما زال handle_kickall تحت الحد العام بعد البند 195.
		self.assertFalse(check_quality.within_limit(('handlers/user/kick_all.py','handle_kickall'), '(11 > 10)'))
		for n in (10, 12, 13, 14, 100):
			self.assertEqual(check_quality.within_limit(key, f'({n} > 10)'), n <= 13)

	async def test_logs(self):
		f = logger.Filter()
		def record(path, msg='test'):
			return logging.LogRecord('root', logging.WARNING, path, 89, msg, (), None)
		self.assertTrue(f.filter(record('a.py')))
		self.assertTrue(f.filter(record('b.py')))
		self.assertTrue(f.filter(record('a.py','other')))
		self.assertFalse(f.filter(record('a.py')))

	async def test_ram(self):
		self.assertGreater(health.memory_mb(), 0)
		with patch.object(health.psutil, 'Process', side_effect=OSError):
			self.assertIsNone(health.memory_mb())

	async def test_ids(self):
		for n in (-2**63, 2**63-1):
			self.assertEqual(setup_env.numeric_id(str(n), signed=True), n)
		for n in (0,-1,2**63):
			self.assertFalse(setup_env.valid('OWNER_ID', str(n), r'[0-9]+'))

	async def test_names(self):
		for value in ['  ', '\u200b', 'x'*51, '\n', '']:
			self.assertIsNone(list_text.list_name(value))
		for value in ['🐇','تجربة','a'*50]:
			self.assertEqual(list_text.list_name(' '+value+'\n'), value)

	async def test_replacement(self):
		client = AsyncMock()
		msg = Record(sender_id=5, id=22, chat_id=3)
		client.get_messages.side_effect = [None, [msg], None, [], msg]
		self.assertEqual(await reply_target.resolve(client,2,3,11,5), (22,None))
		self.assertEqual(await reply_target.resolve(client,2,3,22,5), (None,5))
		self.assertEqual(await reply_target.resolve(client,2,3,22,5), (22,None))

	async def test_new_message_reenables_reply_after_fallback(self):
		# R12: وصول رسالة موثّقة بعد السقوط إلى المنشن يعيد محاولة الرد بمرجع جديد بلا جلب.
		client = AsyncMock()
		client.get_messages.side_effect = [None, []]
		with patch.multiple(reply_target, known={}, restored={}, fresh={}):
			self.assertEqual(await reply_target.resolve(client, 2, 77, 11, 5), (None, 5))
			self.assertTrue(reply_target.retry(2, 77, 5))
			self.assertIsNone(reply_target.anchor(2, 77, 5))
			reply_target.remember(2, 77, 44, 5)
			reply_target.arrived(2, 77, 5, 44)
			self.assertEqual(reply_target.anchor(2, 77, 5), 44)
			client.reset_mock()
			self.assertEqual(await reply_target.resolve(client, 2, 77, reply_target.anchor(2, 77, 5), 5), (44, None))
			client.get_messages.assert_not_awaited()
			self.assertFalse(reply_target.retry(2, 77, 5))
			reply_target.arrived(2, 77, 7, 99)
			self.assertIsNone(reply_target.anchor(2, 77, 5))

	async def test_reply_state_is_scoped_per_account(self):
		# R12: مرجع حساب لا يصلح لحساب آخر على المحادثة والهدف نفسيهما.
		client = AsyncMock()
		with patch.multiple(reply_target, known={}, restored={}, fresh={}):
			reply_target.remember(2, 7, 11, 5)
			self.assertEqual(await reply_target.resolve(client, 2, 7, 11, 5), (11, None))
			client.get_messages.side_effect = [None, []]
			self.assertEqual(await reply_target.resolve(client, 3, 7, 11, 5), (None, 5))
			reply_target.forget(3, 7, [11])
			self.assertEqual(await reply_target.resolve(client, 2, 7, 11, 5), (11, None))

	async def test_unknown_sender(self):
		event = Record(message=Record(reply_to_msg_id=1), get_reply_message=AsyncMock(return_value=None))
		await start_cmd.process_start_command(event,2,'go','go','go','[',']',{})
		self.assertFalse(process_manager.active_processes)

	async def test_failed_target_lookup_keeps_item(self):
		state = interaction_reply.InteractionState(['a'], '', '', 5, 1)
		await process_manager.start(2,3,'interaction',state)
		client = AsyncMock()
		client.get_messages.side_effect = TimeoutError
		with patch.object(asyncio,'sleep',AsyncMock()):
			await interaction_reply.process_interaction_reply(Record(client=client,chat_id=3,sender_id=5,id=7),2)
		self.assertEqual(list(state.items), ['a'])
		client.send_message.assert_not_awaited()

	async def test_untargeted_continuous(self):
		await models.add_list(2,'list',['first'])
		settings = dict(active_list_id=1, reply_status='continuous')
		command = Record(message=Record(reply_to_msg_id=None), delete=AsyncMock())
		with patch.object(start_cmd, 'start_sending_task', AsyncMock()) as start:
			await start_cmd.process_start_command(command,2,'go','go','go','[',']',settings)
			self.assertIsNone(start.await_args.args[1])
			self.assertIsNone(start.await_args.kwargs['fallback_mention_id'])

	async def test_untargeted_interaction_follows_each_speaker(self):
		await models.add_list(2,'list',['first','second'])
		settings = dict(active_list_id=1, reply_status='interaction', random_send=False)
		command = Record(chat_id=3, message=Record(reply_to_msg_id=None), delete=AsyncMock())
		await start_cmd.process_start_command(command,2,'go','go','go','[',']',settings)
		client = AsyncMock()
		for uid, mid in ((10, 55), (20, 56)):
			event = Record(chat_id=3, sender_id=uid, id=mid, client=client)
			await interaction_reply.process_interaction_reply(event, 2)
		self.assertEqual([(c.args[1],c.kwargs['reply_to']) for c in client.send_message.await_args_list],
			[('first',55),('second',56)])
		client.get_messages.assert_not_awaited()

	async def test_targeted_interaction_ignores_other_speakers(self):
		await models.add_list(2,'list',['first'])
		settings = dict(active_list_id=1, reply_status='interaction', random_send=False)
		command = Record(chat_id=3, message=Record(reply_to_msg_id=1), delete=AsyncMock(),
			get_reply_message=AsyncMock(return_value=Record(sender_id=10)))
		await start_cmd.process_start_command(command,2,'go','go','go','[',']',settings)
		client = AsyncMock()
		for uid, mid in ((20,55), (10,56)):
			event = Record(chat_id=3, sender_id=uid, id=mid, client=client)
			client.get_messages.return_value = event
			await interaction_reply.process_interaction_reply(event, 2)
		client.send_message.assert_awaited_once_with(3,'first',reply_to=56,parse_mode=None)
