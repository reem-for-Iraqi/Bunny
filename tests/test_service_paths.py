"""Startup, local diagnostics, transport failure and shutdown on isolated state."""

import asyncio
import io
import logging
import os
import queue
import sqlite3
import sys
from collections import OrderedDict
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, Mock, patch

from telethon import errors

import bootstrap
import config
import main
import prepare
from database import models, vault
from managers import health, recovery, session_link, startup
from managers import process_manager as jobs
from managers import session_manager as sessions
from tests.support import Case
from utils import logger, ui


class LocalService(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(chdir(self.root))
		self.enterContext(patch.object(config, 'LOG_FILE', str(self.root / 'logs/service.log')))
		self.enterContext(patch.dict(os.environ, {'BACKUP_PASSWORD': ''}))
		self.addCleanup(os.umask, os.umask(0o077))
		self.enterContext(redirect_stdout(io.StringIO()))

	async def test_launcher_builds_then_hands_off_check(self):
		env = self.root / '.venv'
		exe = env / 'bin/python'
		self.enterContext(patch.multiple(bootstrap, ROOT=self.root, ENV=env, PYTHON=exe))
		with (
			patch.object(bootstrap.subprocess, 'run') as create,
			patch.object(bootstrap.subprocess, 'call', return_value=11) as handoff,
		):
			with self.assertRaisesRegex(SystemExit, 'Invalid'):
				bootstrap.launch()
			create.assert_called_once_with([sys.executable, '-m', 'venv', str(env)], check=True)
			exe.parent.mkdir(parents=True)
			(env / 'unrelated').touch()
			with self.assertRaisesRegex(SystemExit, 'Incomplete'):
				bootstrap.launch()
			exe.touch()
			(env / 'pyvenv.cfg').touch()
			self.assertEqual(bootstrap.launch(True), 11)
			self.assertEqual(handoff.call_args.args[0][-1], '--check')
			with patch.object(bootstrap, 'supported', return_value=False), self.assertRaises(SystemExit):
				bootstrap.launch()

	async def test_pinned_install_check_and_config(self):
		Path('.env').write_text('# test\nIGNORED\nLOCAL_OPTION = a=b\n', encoding='utf8')
		config.load_env()
		self.assertEqual(os.environ['LOCAL_OPTION'], 'a=b')
		Path('requirements.lock').write_text('# dependencies\n\nfixture==3\n')
		with (
			patch.multiple(bootstrap, ROOT=self.root, ENV=Path(sys.prefix)),
			patch.object(bootstrap.subprocess, 'run') as run,
		):
			self.assertEqual(bootstrap.launch(True), 0)
			self.assertEqual(run.call_count, 2)
			self.assertIn('requirements.lock', run.call_args_list[0].args[0])
			self.assertEqual(run.call_args.args[0][-1], 'check')
			with patch.object(main, 'run', None), self.assertRaisesRegex(SystemExit, 'Invalid entry'):
				bootstrap.launch(True)

	async def test_protect_existing_key_and_reject_empty_database(self):
		await models.save_session(2, 'fixture')
		key = vault.key_path().read_bytes()
		with self.assertRaisesRegex(RuntimeError, 'session key'):
			await prepare.prepare(True)
		self.assertEqual(vault.key_path().read_bytes(), key)
		self.assertEqual(await models.get_session(2), 'fixture')
		Path('empty').touch()
		with patch.object(config, 'DB_PATH', 'empty'), self.assertRaisesRegex(SystemExit, 'Empty'):
			main.recovery_mode()

	async def test_logging_redacts_and_flushes(self):
		root = logging.getLogger()
		old = root.handlers[:]
		root.handlers.clear()
		self.addCleanup(root.handlers.extend, old)
		self.addCleanup(root.setLevel, root.level)
		transport = logging.getLogger('telethon')
		self.addCleanup(transport.setLevel, transport.level)
		with redirect_stderr(io.StringIO()):
			try:
				logger.setup_logging()
				for _ in range(2):
					logging.warning('once only')
				logging.error('password=private-value')
				transport.warning('connection detail')
				try:
					raise ValueError('private-value')
				except ValueError:
					logging.exception('private-value')
			finally:
				logger.close()
		text = Path(config.LOG_FILE).read_text(encoding='utf8')
		self.assertNotIn('private-value', text)
		self.assertNotIn('connection detail', text)
		self.assertIn('Telegram transport event', text)
		self.assertIn('ValueError', text)
		self.assertEqual(text.count('once only'), 1)
		self.assertIsNone(logger.listener)

	async def test_logging_pressure_is_bounded(self):
		buffer = queue.Queue(1)
		handler = logger.Background(buffer)
		self.addCleanup(handler.close)
		handler.enqueue('first')
		handler.enqueue('overflow')
		self.assertEqual(buffer.get_nowait(), 'first')
		f = logger.Filter()
		for i in range(514):
			self.assertTrue(f.filter(logging.LogRecord('app', 30, 'test', i, 'notice', (), None)))
		self.assertEqual(len(f.times), 512)

	async def test_health_detects_overdue_backups_and_outage(self):
		self.enterContext(patch.multiple(health, integrity=None, disk=0))
		self.enterContext(patch.object(session_link, 'offline', {2: -500, 3: -500}))
		self.enterContext(patch.object(sessions, 'retry_stalled', AsyncMock()))
		self.enterContext(patch.object(health.backups, 'state', return_value={'next': 0}))
		self.enterContext(patch.object(ui, 'recent', OrderedDict(expired=0)))
		clock = Row(
			sleep=AsyncMock(side_effect=asyncio.CancelledError),
			get_running_loop=asyncio.get_running_loop,
			all_tasks=asyncio.all_tasks,
		)
		with patch.object(health, 'asyncio', clock), patch.object(health, 'critical') as alert:
			with self.assertRaises(asyncio.CancelledError):
				await health.monitor()
			self.assertTrue(health.integrity)
			self.assertNotIn('expired', ui.recent)
			alert.assert_any_await('owner.outage', None)
			alert.assert_any_await('owner.backup_fault', None)
			with patch.object(health, 'check', side_effect=OSError):
				await health.daily()
			self.assertFalse(health.integrity)
			alert.assert_awaited_with('owner.integrity_fault', None)
			with patch.object(health.backups, 'state', side_effect=ValueError):
				self.assertIn('ERROR', health.report(1))

	async def test_startup_alert_storage_unavailable(self):
		incident = startup.Incident()
		incident.path.parent.mkdir()
		incident.path.write_text('invalid')
		with self.assertLogs(level='WARNING'):
			self.assertFalse(startup.Incident().sent)
		with patch.object(os, 'replace', side_effect=OSError), self.assertLogs(level='ERROR'):
			incident.save()
		with patch.object(Path, 'unlink', side_effect=OSError):
			await incident.recovered()
		self.assertFalse(startup.Incident().sent)
		with patch.object(config, 'BOT_TOKEN', ''):
			self.assertFalse(startup.post('offline'))
		self.assertIn('integrity', startup.reason_en(ValueError()))

	async def test_service_handles_cancel_and_failed_shutdown_phase(self):
		loop = asyncio.get_running_loop()
		bot = AsyncMock()
		bot.run_until_disconnected.side_effect = asyncio.CancelledError
		with patch.object(loop, 'add_signal_handler'), patch.object(loop, 'remove_signal_handler'):
			await main.serve(bot)
		bot.run_until_disconnected.assert_awaited_once()
		with self.assertLogs(level='ERROR'):
			await main.phase('offline', AsyncMock(side_effect=OSError)(), loop.time() + 1)
		self.assertEqual(await main.drain(Row(active={}), [], 0, loop.time()), set())

	async def test_rescue_registers_only_recovery(self):
		bot = Row(
			active={},
			start=AsyncMock(),
			disconnect=AsyncMock(),
			get_me=AsyncMock(return_value=Row(id=9)),
			add_event_handler=Mock(),
		)
		self.enterContext(patch.object(recovery, 'rescue', False))
		self.enterContext(patch.object(main, 'TelegramClient', return_value=bot))
		self.enterContext(patch.object(main, 'setup_logging'))
		self.enterContext(patch.object(main, 'serve', AsyncMock()))
		with (
			patch.object(config, 'DB_PATH', str(self.root / 'absent.db')),
			patch.dict(os.environ, BACKUP_PASSWORD=os.urandom(20).hex()),
		):
			await main.main()
			self.assertTrue(recovery.rescue)
			self.assertFalse(Path(config.DB_PATH).exists())
		self.assertEqual(bot.add_event_handler.call_count, 3)
		bot.disconnect.assert_awaited_once()
		with patch.object(startup, 'initialize', return_value=None), self.assertRaises(SystemExit):
			await main.main()
		bot.start.assert_awaited_once()


class Sessions(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(
			patch.multiple(sessions, clients={}, workers={}, stalled=set()))
		self.enterContext(patch.multiple(session_link, offline={}, network=None)
		)
		self.client = AsyncMock()
		self.client.is_connected = Mock(return_value=True)
		self.client.add_event_handler = Mock()
		self.enterContext(patch.object(sessions, 'send_notification', AsyncMock()))
		self.enterContext(patch.object(sessions, 'critical', AsyncMock()))
		await models.save_session(2, 'local')

	async def test_paused_and_active_sessions(self):
		await models.update_settings(2, is_active=0)
		self.assertFalse(await sessions.activate(self.client, 2))
		self.assertIsNone(await sessions.get_client(2))
		await models.update_settings(2, is_active=1, keep_online=1)
		with patch.object(sessions.keep_online, 'start') as start:
			self.assertTrue(await sessions.activate(self.client, 2))
			start.assert_called_once_with(2)
		self.assertIs(await sessions.get_client(2), self.client)
		jobs.blocked.add(2)
		self.assertIsNone(await sessions.get_client(2))
		self.assertIsNone(await sessions.read_settings(2))
		self.assertFalse(await sessions.activate(self.client, 2))

	async def test_revoked_vs_unexpected_error(self):
		for problem, retained in [(ValueError(), True), (errors.SessionRevokedError(None), False)]:
			self.client.connect.side_effect = problem
			with patch.object(session_link, 'make_client', return_value=self.client):
				await sessions.watch(2)
			self.assertEqual(bool(await models.get_session(2)), retained)
			self.assertNotIn(2, sessions.clients)
			self.assertTrue(sessions.send_notification.await_args.kwargs['urgent'])
		sessions.critical.assert_awaited_once_with('owner.session_fault', 2)
		self.assertEqual(self.client.disconnect.await_count, 2)

	async def test_shutdown_clears_range_and_disconnects(self):
		from handlers.user.delete import commands

		commands.remember((2, 44), 12)
		sessions.clients[2] = self.client
		self.client.disconnect.side_effect = OSError
		sessions.workers[2] = asyncio.create_task(asyncio.sleep(60))
		with self.assertLogs(level='WARNING'):
			await sessions.stop_session(2)
		self.assertNotIn((2, 44), commands.range_starts)
		self.assertNotIn(2, sessions.clients)
		self.assertNotIn(2, sessions.workers)
		self.assertIn(2, jobs.blocked)

	async def test_transient_and_permanent_storage_errors(self):
		exc = sqlite3.OperationalError()
		exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
		self.assertTrue(session_link.temporary_storage_error(exc))
		with (
			patch.object(models, 'get_session', side_effect=sqlite3.OperationalError('bad schema')),
			self.assertRaises(sqlite3.OperationalError),
		):
			await session_link.read_session(2)
		await models.update_settings(2, is_active=0)
		with (
			patch.object(models, 'get_session', side_effect=OSError),
			patch.object(asyncio, 'sleep', AsyncMock()),
		):
			self.assertIsNone(await session_link.read_session(2))
		sessions.stalled.update([2, 3, 4])
		jobs.blocked.add(3)
		sessions.workers[4] = asyncio.current_task()
		with patch.object(models, 'get_settings', side_effect=OSError):
			await sessions.retry_stalled()
		self.assertEqual(sessions.stalled, {2, 4})
		sessions.workers.clear()

	async def test_reconnect_delay_and_timeout(self):
		session_link.offline[3] = 1
		session_link.network = asyncio.Event()
		with patch.object(asyncio, 'wait_for', side_effect=TimeoutError) as wait:
			session_link.network.wait = Mock(return_value=asyncio.get_running_loop().create_future())
			await session_link.backoff(2, 3, 0)
			self.assertGreaterEqual(wait.await_args.args[1], 5)
		self.assertIn(2, session_link.offline)
		with patch.object(config, 'API_ID', 1), patch.object(config, 'API_HASH', 'offline'):
			client = session_link.make_client('')
			self.assertFalse(client.is_connected())
			await client.disconnect()
