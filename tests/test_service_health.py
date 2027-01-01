"""Background services, alerts, tasks, logs and first-time setup at their exact limits."""
import asyncio
import io
import logging
import os
import queue
import sqlite3
import sys
import unittest
from contextlib import chdir, closing, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, Mock, patch

from telethon import errors

import bootstrap
import config
import prepare
from database import db, models, vault
from managers import access, alerts, backups, health, keep_online, keywords, linking, permissions, retry, session_link, startup
from managers import process_manager as jobs
from managers import session_manager as sessions
from tests import test_setup_env
from tests.support import Case
from utils import install_storage, logger, setup_env, ui
from utils import localization as i18n


class Clock:
	"""Replaces a module's time functions so limits are tested exactly, not nearly."""
	def __init__(self, now=1000.0):
		self.now = now

	def monotonic(self):
		return self.now

	time = monotonic
	process_time = monotonic


class Health(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(chdir(self.root))
		self.enterContext(patch.object(config, 'LOG_FILE', str(self.root / 'logs/bot.log')))
		self.enterContext(patch.multiple(health, integrity=None, disk=0, faults={}, samples=health.deque(maxlen=2016)))
		self.enterContext(patch.multiple(session_link, offline={}))
		self.enterContext(patch.multiple(sessions, stopped={}))
		self.alert = self.enterContext(patch.object(health, 'critical', AsyncMock()))

	async def ticks(self, count, **patches):
		sleeps = []

		async def pause(seconds):
			sleeps.append(seconds)
			if len(sleeps) == count:
				raise asyncio.CancelledError
		clock = Row(sleep=pause, get_running_loop=asyncio.get_running_loop)
		with patch.object(health, 'asyncio', clock), patch.multiple(health, **patches), self.assertRaises(asyncio.CancelledError):
			await health.monitor()
		self.assertEqual(sleeps, [300] * count)

	async def test_schedule_of_each_check(self):
		stalled, clean, daily = AsyncMock(), Mock(), AsyncMock()
		state = Mock(return_value={})
		with patch.object(sessions, 'retry_stalled', stalled), patch.object(backups, 'state', state):
			await self.ticks(289, cleanup=clean, daily=daily)
		self.assertEqual((stalled.await_count, clean.call_count, daily.await_count, state.call_count), (289, 97, 2, 5))
		self.alert.assert_not_awaited()

	async def test_one_failed_check_does_not_stop_the_monitor(self):
		stalled = AsyncMock(side_effect=[OSError, None])
		with patch.object(sessions, 'retry_stalled', stalled), self.assertLogs(level='WARNING'):
			await self.ticks(2, cleanup=Mock(), daily=AsyncMock())
		self.assertEqual(stalled.await_count, 2)

	async def test_outage_and_late_backup_thresholds(self):
		loop = asyncio.get_running_loop()
		for offsets, late, expected in (((300, 300), 0, ['owner.outage']), ((300, 299), 0, []), ((400,), 0, []), ((), 600, []),
				((), 601, ['owner.backup_fault'])):
			self.alert.reset_mock()
			now = loop.time()
			clock = Clock()
			session_link.offline.clear()
			session_link.offline.update((uid, now - value) for uid, value in enumerate(offsets))
			with patch.object(sessions, 'retry_stalled', AsyncMock()), patch.object(backups, 'state', return_value=dict(next=clock.now - late)), \
					patch.object(health, 'time', clock), patch.object(loop, 'time', return_value=now):
				await self.ticks(1, cleanup=Mock(), daily=AsyncMock())
			self.assertEqual([call.args[0] for call in self.alert.await_args_list], expected, (offsets, late))

	async def test_disk_use_counts_real_files_once(self):
		for folder in ('data/media/2', 'logs', 'database'):
			Path(folder).mkdir(parents=True)
		Path('data/media/2/a').write_bytes(b'x' * 1048576)
		Path('logs/bot.log').write_bytes(b'x' * 524288)
		if os.name != 'nt':
			Path('logs/link').symlink_to(self.root / 'data/media/2/a')
		with patch.object(config, 'DB_PATH', 'database/x.db'):
			self.assertEqual(health.sizes(), 1.5)

	async def test_daily_records_integrity_and_size(self):
		with patch.object(health, 'sizes', return_value=7.5):
			await health.daily()
			self.assertIs(health.integrity, True)
			self.assertEqual(health.disk, 7.5)
			self.alert.assert_not_awaited()
			with patch.object(health, 'check', return_value='row missing'):
				await health.daily()
		self.assertIs(health.integrity, False)
		self.alert.assert_awaited_once_with('owner.integrity_fault', None)

	async def test_idle_drafts_and_expired_entries_are_cleaned(self):
		clock = Clock()
		self.enterContext(patch.multiple(ui, user_states={}, user_data={}, touched={}, recent={}))
		from handlers.user import client_events, list_editor
		with patch.object(health, 'time', clock), patch.object(list_editor, 'editing', {5}), \
				patch.object(client_events, 'seen', {'old': clock.now, 'live': clock.now + 1}) as seen:
			for uid, state, age in ((2, 'list_ask_name', 900), (3, 'list_ask_content', 899), (4, 'auth_code', 5000), (5, 'list_ask_content', 5000)):
				ui.set_state(uid, state)
				ui.touched[uid] = clock.now - age
			ui.recent.update(old=clock.now - 1, live=clock.now + 1)
			health.cleanup()
		self.assertEqual(set(ui.user_states), {3, 4, 5})
		self.assertEqual((set(ui.recent), set(seen)), ({'live'}, {'live'}))

	async def test_owner_report_shows_peak_faults_and_backup_age(self):
		clock = Clock(10000)
		with patch.object(health, 'time', clock), patch.multiple(health, started=10000 - 600, previous=(9990.0, 9990.0), disk=3.5, integrity=True):
			health.note_disconnect(2, 'OSError')
			clock.now += 120
			health.note_disconnect(3, 'TimeoutError')
			clock.now += 60
			sessions.stopped.update({9: 'expired'})
			health.samples.append((400, 1, 900.0, 0, 0, 0))
			with patch.object(health, 'memory_mb', return_value=50.0), patch.object(backups, 'state', return_value=dict(entries=[dict(stamp=0), dict(stamp=clock.now - 300)])):
				text = health.report(1)
			expected = i18n.text(1, 'advanced.report', uptime=13, cpu=100.0, memory=50.0, peak=900.0, users=len(sessions.clients), tasks=len(jobs.kinds),
				total=len(asyncio.all_tasks()), disk=3.5, age=5, disconnect='3 · TimeoutError · 1m', stopped='9 · expired', peak_age='6', status='OK')
			self.assertEqual(text, expected)
			# العضو يرى حالته وحدها.
			self.assertEqual(health.session_status(2), ('OSError · 3m', '-'))
			self.assertEqual(health.session_status(9), ('-', 'expired'))

	async def test_network_signal_only_when_connection_returns(self):
		states = [True, True, False, True, True]
		seen, waiters = [], []

		async def pause(seconds):
			if not waiters:
				waiters.append(asyncio.create_task(session_link.network.wait()))
			for _ in range(3):
				await asyncio.sleep(0)
			seen.append((seconds, waiters[0].done()))
			if len(seen) == 2:
				session_link.offline[2] = 1
			if not states:
				raise asyncio.CancelledError
		with patch.object(health, 'asyncio', Row(sleep=pause, Event=asyncio.Event)), self.assertRaises(asyncio.CancelledError):
			await health.network(Row(is_connected=lambda: states.pop(0)))
		# الإشارة تصل بعد عودة الاتصال لا قبلها، والفحص أسرع عند وجود حساب منقطع.
		self.assertEqual(seen, [(5, False), (5, False), (1, False), (1, True), (1, True)])
		self.assertIsNone(session_link.network)

	async def test_temporary_storage_failure_is_retried_at_startup(self):
		busy = sqlite3.OperationalError('database is locked')
		setup = Mock()
		with patch.object(startup, 'restore_report', AsyncMock(side_effect=[busy, ConnectionError(), None])), \
				patch.object(startup, 'notify', AsyncMock(return_value=True)) as notify, patch.object(startup.asyncio, 'sleep', AsyncMock()) as pause, \
				self.assertLogs(level='ERROR'):
			incident = await startup.initialize(setup)
		self.assertEqual([call.args[0] for call in pause.await_args_list], [5, 10])
		self.assertEqual(setup.call_count, 3)
		notify.assert_awaited_once()
		self.assertTrue(incident.sent)

	async def test_startup_alert_is_spaced_and_forgotten_after_recovery(self):
		clock = Clock()
		incident = startup.Incident()
		with patch.object(startup, 'time', clock), patch.object(startup, 'notify', AsyncMock(return_value=False)) as notify, self.assertLogs(level='ERROR'):
			await incident.failed(ValueError())
			clock.now += 299
			await incident.failed(ValueError())
			self.assertEqual(notify.await_count, 1)
			clock.now += 1
			notify.return_value = True
			await incident.failed(ValueError())
			self.assertEqual(notify.await_count, 2)
			clock.now += 999
			await startup.Incident().failed(ValueError())
			self.assertEqual(notify.await_count, 2)
			await startup.Incident().recovered()
			self.assertEqual(notify.await_args.args[0], i18n.text(1, 'owner.recovered'))
		self.assertFalse(incident.path.exists())
		self.assertFalse(startup.Incident().sent)

	async def test_reasons_never_reveal_details(self):
		errors_seen = {startup.reason(exc) for exc in (ValueError('secret'), FileNotFoundError('secret'), sqlite3.OperationalError('database is busy'))}
		self.assertEqual(len(errors_seen), 3)
		self.assertNotIn('secret', ''.join(errors_seen))
		wrong = sqlite3.OperationalError('no such table')
		self.assertFalse(startup.temporary(wrong))
		wrong.sqlite_errorcode = sqlite3.SQLITE_BUSY | 256
		self.assertTrue(startup.temporary(wrong))

	async def test_direct_message_needs_both_settings_and_a_true_answer(self):
		for owner, token in ((0, 'x'), (1, '')):
			with patch.multiple(config, OWNER_ID=owner, BOT_TOKEN=token), patch.object(startup, 'HTTPSConnection') as connect:
				self.assertIs(startup.post('text'), False)
				connect.assert_not_called()
		for status, body, expected in ((200, b'{"ok":true}', True), (200, b'{"ok":false}', False), (500, b'{"ok":true}', False)):
			with patch.multiple(config, OWNER_ID=1, BOT_TOKEN='x'), patch.object(startup, 'HTTPSConnection') as connect:
				connect.return_value.getresponse.return_value = Row(status=status, read=lambda: body)
				self.assertIs(startup.post('text'), expected)
				connect.return_value.close.assert_called_once_with()

	async def test_upgrade_summary_flags_every_kind_of_loss(self):
		good = dict(sessions=1, lists=2, items=3, media=4, decrypted=1, failed=0, missing=0)
		partial = i18n.text(1, 'owner.upgrade_partial')
		self.assertNotIn(partial, startup.upgrade_report_text(dict(before=good, after=good)))
		self.assertIn(f"{i18n.text(1, 'owner.upgrade_decrypt')}: 1 · 0", startup.upgrade_report_text(dict(before=good, after=good)))
		for change in (dict(sessions=0), dict(media=None), dict(failed=1), dict(missing=1), dict(items=2)):
			self.assertIn(partial, startup.upgrade_report_text(dict(before=good, after=good | change)), change)
		self.assertIn(partial, startup.upgrade_report_text(dict(before=None, after=good)))


class Tasks(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(permissions, restricted=set(), member_restricted=set()))
		self.notice = self.enterContext(patch.object(jobs, 'send_notification', AsyncMock()))

	async def forever(self):
		await asyncio.Event().wait()

	def running(self):
		return {(uid, chat) for uid, items in jobs.active_processes.items() for chat in items}

	async def test_refusals_release_the_unused_work(self):
		self.assertIs(await jobs.start(2, 1, 'send', self.forever()), True)
		works = []

		def work():
			works.append(self.forever())
			return works[-1]
		self.assertIs(await jobs.start(2, 1, 'send', work()), False)
		self.notice.assert_awaited_with(2, i18n.text(2, 'tasks.busy'), topic='tasks.busy', group='work')
		for chat in range(2, 6):
			self.assertTrue(await jobs.start(2, chat, 'send', self.forever()))
		self.assertIs(await jobs.start(2, 9, 'send', work()), False)
		self.notice.assert_awaited_with(2, i18n.text(2, 'tasks.limit'), topic='tasks.limit', group='work')
		self.assertIs(await jobs.start(3, 9, 'send', self.forever()), True)
		await jobs.stop(2)
		jobs.blocked.add(2)
		self.assertIs(await jobs.start(2, 9, 'send', work()), False)
		self.notice.assert_awaited_with(2, i18n.text(2, 'tasks.paused'), topic='tasks.paused', group='work')
		jobs.blocked.clear()
		permissions.member_restricted.add((2, 'send'))
		with patch.object(permissions, 'require', AsyncMock()) as require:
			self.assertIs(await jobs.start(2, 9, 'send', work()), False)
		require.assert_awaited_once_with(2, 'send')

		async def cancelled():
			asyncio.current_task().cancel()
			outcomes.append(await jobs.start(3, 10, 'send', work()))
		outcomes = []
		await asyncio.gather(asyncio.create_task(cancelled()), return_exceptions=True)
		self.assertEqual(outcomes, [False])
		for item in works:
			self.assertEqual(item.cr_frame, None)

	async def test_revoking_cancels_only_that_feature_and_member(self):
		for uid in (1, 2, 3):
			for chat, kind in ((1, 'send'), (2, 'kick')):
				await jobs.start(uid, chat, kind, self.forever())
		jobs.cancel_feature('send', only=2)
		await self.reach(lambda: self.running() == {(1, 1), (1, 2), (2, 2), (3, 1), (3, 2)})
		jobs.cancel_feature('kick')
		await self.reach(lambda: self.running() == {(1, 1), (1, 2), (3, 1)})
		task = jobs.process_for(3, 1)
		self.assertEqual(jobs.member_counts(), (1, 1))
		self.assertEqual(await jobs.stop_members(), 1)
		self.assertIn(task, jobs.silent)
		self.assertTrue(jobs.has_processes(1))

	async def test_revoking_reaches_events_in_progress(self):
		async def handler():
			await asyncio.Event().wait()
		running = {(uid, feature): asyncio.create_task(jobs.dispatch(uid, feature, handler)) for uid in (1, 2, 3) for feature in ('mute', 'monitor')}
		await asyncio.sleep(0)
		jobs.cancel_feature('mute', only=2)
		await asyncio.sleep(0)
		await asyncio.sleep(0)
		self.assertEqual({key for key, task in running.items() if task.done()}, {(2, 'mute')})
		detached = {uid: asyncio.create_task(self.forever()) for uid in (1, 2, 3)}
		for uid, task in detached.items():
			jobs.features_by_task[task], jobs.task_owners[task] = ('monitor',), uid
		jobs.cancel_feature('monitor', only=3)
		await asyncio.gather(detached[3], running[3, 'monitor'], return_exceptions=True)
		self.assertEqual([task.cancelled() for task in detached.values()], [False, False, True])
		permissions.member_restricted.add((2, 'mute'))
		self.assertIs(await jobs.dispatch(2, 'mute', handler), False)
		for task in [*running.values(), *detached.values()]:
			task.cancel()
		await asyncio.gather(*running.values(), *detached.values(), return_exceptions=True)
		self.assertFalse(jobs.in_flight)

	async def test_interaction_slot_waits_for_its_last_reply(self):
		release = asyncio.Event()

		async def reply():
			try:
				await asyncio.Event().wait()
			except asyncio.CancelledError:
				await release.wait()

		class State:
			def __init__(self, *pending):
				self.pending = set(pending)
				self.cancelled = 0

			def cancel(self):
				self.cancelled += 1
				for task in self.pending:
					task.cancel()
		task = asyncio.create_task(reply())
		await asyncio.sleep(0)
		busy, empty = State(task), State()
		jobs.add_process(2, 1, busy, 'interaction')
		jobs.add_process(2, 2, empty, 'interaction')
		self.assertEqual(jobs.cancel(2, 2, empty), ())
		self.assertEqual(jobs.cancel(2, 1, busy), (task,))
		jobs.cancel(2, 1, busy)
		self.assertEqual(busy.cancelled, 1)
		self.assertTrue(jobs.is_running(2, 1))
		self.assertFalse(jobs.is_running(2, 2))
		release.set()
		await task
		await asyncio.sleep(0)
		self.assertFalse(jobs.is_running(2, 1))

	async def test_failed_task_is_logged_and_releases_its_slot(self):
		async def broken():
			raise LookupError('private')
		with self.assertLogs(level='ERROR') as log:
			await jobs.start(2, 1, 'send', broken())
			await self.reach(lambda: log.output)
		self.assertIn('LookupError', log.output[0])
		self.assertNotIn('private', log.output[0])
		self.assertFalse(jobs.is_running(2, 1))
		self.assertFalse(jobs.kinds)

	async def test_stopped_deletion_is_reported_once(self):
		await jobs.start(2, 1, 'delete', self.forever())
		task = jobs.process_for(2, 1)
		self.assertEqual(await jobs.stop(2, 1, 'kick'), 0)
		self.assertEqual(await jobs.stop(2, 1), 1)
		self.notice.assert_awaited_once_with(2, i18n.text(2, 'delete.before', chat=1), group='delete', chat_id=1)
		await jobs.report_stopped(2, [(1, task)])
		self.notice.assert_awaited_once()
		done = asyncio.create_task(asyncio.sleep(0))
		await done
		await jobs.report_stopped(2, [(1, done)])
		self.notice.assert_awaited_once()

	async def test_account_handlers_finish_before_it_is_released(self):
		released = []

		async def handler():
			with jobs.track_handler(2):
				try:
					await asyncio.Event().wait()
				finally:
					await asyncio.sleep(0)
					released.append(True)
		asyncio.create_task(handler())
		await asyncio.sleep(0)
		await jobs.cancel_handlers(3)
		self.assertFalse(released)
		await jobs.cancel_handlers(2)
		self.assertTrue(released)
		self.assertFalse(jobs.handlers)


class Services(Case):
	async def test_retry_policy(self):
		pause = AsyncMock()
		flood = errors.FloodWaitError(None, capture=6)
		with patch.object(retry.asyncio, 'sleep', pause):
			call = AsyncMock(side_effect=[OSError, EOFError, 'ok'])
			self.assertEqual(await retry.read(call), 'ok')
			self.assertEqual([args.args[0] for args in pause.await_args_list], [.1, .3])
			for problem, attempts in ((OSError, 3), (ValueError, 1), (flood, 1)):
				call = AsyncMock(side_effect=problem)
				with self.assertRaises(type(problem) if isinstance(problem, Exception) else problem):
					await retry.read(call)
				self.assertEqual(call.await_count, attempts)
			pause.reset_mock()
			call = AsyncMock(side_effect=[flood, OSError, 'ok'])
			self.assertEqual(await retry.read(call, retry.WAITS, retry.WAIT_ERRORS, retry.pause), 'ok')
			self.assertEqual([args.args[0] for args in pause.await_args_list], [6, .5])

	async def test_mute_recheck_runs_once_a_day_per_account(self):
		self.enterContext(patch.multiple(keep_online, _last_recheck={}, _recheck_tasks={}))
		with patch('handlers.user.mute.recheck_muted_chats', AsyncMock(return_value=3)) as check:
			self.assertEqual(await keep_online.maybe_recheck_mutes(2, 'c', 100), 3)
			day = keep_online.MUTE_RECHECK_SECONDS
			self.assertEqual(await keep_online.maybe_recheck_mutes(2, 'c', 99 + day), 0)
			self.assertEqual(await keep_online.maybe_recheck_mutes(3, 'c', 99 + day), 3)
			self.assertEqual(await keep_online.maybe_recheck_mutes(2, 'c', 100 + day), 3)
			self.assertEqual(await keep_online.maybe_recheck_mutes(4, 'c'), 3)
			self.assertEqual(await keep_online.maybe_recheck_mutes(4, 'c'), 0)
		rounds = []

		async def pause(seconds):
			rounds.append(seconds)
			if len(rounds) == 2:
				sessions.clients.pop(2)
		with patch.object(sessions, 'clients', {2: 'c'}), patch.object(keep_online, 'maybe_recheck_mutes', AsyncMock(side_effect=[OSError, 0])) as check, \
				patch.object(keep_online.asyncio, 'sleep', pause), self.assertLogs(level='WARNING'):
			await keep_online._recheck_loop(2)
		self.assertEqual((rounds, check.await_count), ([day, day], 2))

	async def test_keep_online_resumes_only_eligible_accounts(self):
		await models.update_settings(2, keep_online=1)
		self.enterContext(patch.multiple(permissions, restricted=set(), member_restricted=set()))
		self.enterContext(patch.object(keep_online, '_tasks', {}))
		with patch.object(sessions, 'clients', {1: 'a', 2: 'b'}), patch.object(keep_online, 'start') as start:
			await keep_online.resume_members()
			start.assert_called_once_with(2)
			for prepare_case, undo in ((lambda: sessions.clients.pop(2), lambda: sessions.clients.update({2: 'b'})),
					(lambda: jobs.blocked.add(2), lambda: jobs.blocked.clear()),
					(lambda: permissions.member_restricted.add((2, 'online')), lambda: permissions.member_restricted.clear())):
				prepare_case()
				await keep_online.resume_member(2)
				undo()
			await models.update_settings(2, keep_online=0)
			await keep_online.resume_member(2)
			await keep_online.resume_member(1)
			start.assert_called_once()
		permissions.member_restricted.add((2, 'online'))
		keep_online.start(2)
		self.assertFalse(keep_online.is_running(2))
		permissions.member_restricted.clear()
		keep_online.start(2)
		task = keep_online._tasks[2]
		keep_online.start(2)
		self.assertIs(keep_online._tasks[2], task)
		self.assertTrue(keep_online.is_running(2))
		await keep_online.stop(2)
		self.assertTrue(task.done())
		self.assertFalse(keep_online.is_running(2))

	async def test_alert_window_counts_accounts_then_starts_over(self):
		clock = Clock()
		self.enterContext(patch.multiple(alerts, next_alert={}, affected_accounts={}, messages={}))
		sent = Row(edit=AsyncMock())
		base = i18n.text(1, 'owner.session_fault')
		with patch.object(alerts, 'time', clock), patch.object(alerts, 'send_notification', AsyncMock(return_value=sent)) as send:
			await alerts.critical('owner.session_fault', 1)
			send.assert_not_awaited()
			for uid in (2, 2, 3):
				await alerts.critical('owner.session_fault', uid)
			send.assert_awaited_once_with(1, base, urgent=True)
			sent.edit.assert_awaited_once_with(base + '\n' + i18n.text(1, 'alerts.count', count=2), parse_mode=None)
			sent.edit.side_effect = OSError
			clock.now += 899
			await alerts.critical('owner.session_fault', 4)
			send.assert_awaited_once()
			clock.now += 1
			await alerts.critical('owner.session_fault', 5)
			self.assertEqual(send.await_args.args[1], base)
			clock.now += 900
			send.return_value = None
			await alerts.critical('owner.session_fault', 5)
			self.assertFalse(alerts.messages)
			clock.now += 29
			await alerts.critical('owner.session_fault', 5)
			self.assertEqual(send.await_count, 3)
			clock.now += 1
			await alerts.critical('owner.session_fault', 5)
			self.assertEqual(send.await_count, 4)

	async def test_new_link_attempt_closes_the_old_one(self):
		first, second = AsyncMock(), AsyncMock()
		with patch.object(linking, 'attempts', {}), patch.object(linking, 'make_client', side_effect=[first, second]):
			old = await linking.begin(2)
			new = await linking.begin(2)
			first.disconnect.assert_awaited_once_with()
			await asyncio.sleep(0)
			self.assertTrue(old['timer'].cancelled())
			self.assertIs(linking.attempts[2], new)
			await linking.close()
			second.disconnect.assert_awaited_once_with()
			self.assertFalse(linking.attempts)

	async def test_maintenance_and_closing_drop_updates(self):
		bot = Row(closing=False, generation=0, active={}, gates={}, members=asyncio.Semaphore(2))
		for name in ('gate', 'ordered', 'deliver'):
			setattr(bot, name, getattr(access.OrderedBot, name).__get__(bot))
		bot.gate = lambda uid: asyncio.Lock()
		callback = AsyncMock(return_value='ok')
		self.assertEqual(await bot.ordered(2, callback, 'x'), 'ok')
		bot.closing = True
		await bot.ordered(2, callback, 'x')
		bot.closing = False
		from managers import recovery
		with patch.object(recovery, 'maintenance', True):
			await bot.ordered(2, callback, 'x')
			await bot.deliver(2, callback, 'x', 0)
		await bot.deliver(2, callback, 'x', 5)
		callback.assert_awaited_once_with('x')
		self.assertFalse(bot.active)

	async def test_individual_permission_store_keeps_its_guard(self):
		self.enterContext(patch.multiple(permissions, restricted=set(), member_restricted=set(), loaded_store=None))
		await permissions.load()
		await permissions.set_member(2, 'send', True)
		path = permissions.store_path()
		marker = path.with_name(path.name + '.initialized')
		self.assertTrue(marker.exists())
		marker.unlink()
		permissions.loaded_store = None
		permissions.member_restricted.add((9, 'kick'))
		await permissions.load()
		self.assertTrue(marker.exists())
		self.assertEqual(permissions.member_restricted, {(2, 'send')})
		permissions.restricted.add('mute')
		await permissions.load()
		self.assertFalse(permissions.restricted)
		for statement in ("UPDATE meta SET value='0'", 'DROP TABLE member_restrictions'):
			with closing(sqlite3.connect(path)) as conn:
				conn.execute("UPDATE meta SET value='1'")
				conn.execute(statement)
				conn.commit()
			permissions.loaded_store = None
			with self.assertRaises(sqlite3.Error):
				await permissions.load()
		path.unlink()
		with self.assertRaises(sqlite3.OperationalError):
			await permissions.load()
		self.assertFalse(path.exists())
		permissions.loaded_store = permissions.store_path()
		permissions.member_restricted.add((2, 'send'))
		with self.assertLogs(level='ERROR'):
			await permissions.load()
		self.assertIn((2, 'send'), permissions.member_restricted)
		self.assertIs(permissions.allowed(2, 'unknown'), False)
		self.assertIs(permissions.allowed(2, 'send'), False)
		self.assertIs(permissions.allowed(1, 'send'), True)

	async def test_shared_list_permission_marks_the_task(self):
		self.enterContext(patch.multiple(permissions, restricted=set(), member_restricted=set()))
		self.assertIs(await permissions.list_allowed(2, None), False)
		self.assertIs(await permissions.list_allowed(2, dict(is_ready=0)), True)
		with patch.object(jobs, 'tag') as tag:
			self.assertIs(await permissions.list_allowed(2, dict(is_ready=1)), True)
			tag.assert_called_once_with('ready')
			permissions.member_restricted.add((2, 'ready'))
			with patch.object(ui, 'send_notification', AsyncMock()) as notice:
				self.assertIs(await permissions.list_allowed(2, dict(is_ready=1)), False)
			notice.assert_awaited_once()
			tag.assert_called_once()

	async def test_notifications_are_throttled_and_bounded(self):
		clock = Clock()
		bot = AsyncMock()
		with patch.object(sessions, 'bot_client', bot), patch.object(ui, 'time', clock), patch.object(ui, 'recent', ui.OrderedDict()):
			await ui.send_notification(2, 'a', topic='t')
			clock.now += 59
			await ui.send_notification(2, 'a', topic='t')
			self.assertEqual(bot.send_message.await_count, 1)
			await ui.send_notification(2, 'a', topic='t', urgent=True)
			clock.now += 1
			await ui.send_notification(2, 'a', topic='t')
			await ui.send_notification(2, 'a')
			await ui.send_notification(2, 'a')
			self.assertEqual(bot.send_message.await_count, 5)
			for number in range(600):
				await ui.send_notification(number, 'a', topic='bulk')
			self.assertEqual(len(ui.recent), 512)
			self.assertEqual(next(iter(ui.recent))[0], 88)
			for owner in range(4200):
				ui.remember_owner(owner, 1, None)
			self.assertEqual(len(ui.last_owners), 4096)
		ui.last_owners.clear()

	async def test_screen_replacement(self):
		bot = AsyncMock()
		bot.edit_message.return_value = Row(id=5)
		bot.send_message.return_value = Row(id=9)
		event = Row(sender_id=2)
		with patch.multiple(ui, last_messages={2: 5}, last_owners={}):
			self.assertEqual((await ui.send_or_edit(event, bot, 'x')).id, 5)
			self.assertIs(ui.last_owners[2, 5], bot)
			bot.send_message.assert_not_awaited()
			sent = await ui.send_or_edit(event, bot, 'x', force_new=True)
			self.assertEqual((sent.id, ui.last_messages[2]), (9, 9))
			self.assertIs(bot.send_message.await_args.kwargs['silent'], True)
			bot.delete_messages.assert_awaited_once_with(2, 5)
			bot.edit_message.side_effect = errors.MessageNotModifiedError(None)
			self.assertIsNone(await ui.send_or_edit(event, bot, 'x'))
			bot.send_message.assert_awaited_once()
			await ui.send_or_edit(Row(sender_id=None, chat_id=7), bot, 'x', silent=False)
			self.assertEqual(bot.send_message.await_args.args[0], 7)
			self.assertIs(bot.send_message.await_args.kwargs['silent'], False)
			bot.delete_messages.side_effect = OSError
			self.assertIs(await ui.remove_stale(bot, 2, 5), False)
			self.assertIs(await ui.remove_stale(None, 2, 5), False)

	async def test_cancelled_form_stops_its_downloads_and_files(self):
		download = Mock()
		path = self.root / 'data/media/2/draft'
		path.parent.mkdir(parents=True)
		path.touch()
		with chdir(self.root), patch.multiple(ui, user_states={}, user_data={}, touched={}):
			data = dict(downloads={download}, drafts={str(path)})
			ui.set_state(2, 'list_ask_content', data)
			ui.set_state(2, 'list_ask_content', data)
			download.cancel.assert_not_called()
			self.assertTrue(path.exists())
			ui.set_state(2, None)
			self.assertEqual((ui.user_states, ui.user_data, ui.touched), ({}, {}, {}))
		download.cancel.assert_called_once_with()
		self.assertFalse(path.exists())


class Words(unittest.TestCase):
	def test_counts(self):
		for text, expected in (('delete 5', 5), ('delete ٥', 5), ('delete  5 ', 5), ('delete', None), ('delete5', None), ('delete 0', None),
				('delete x', None), ('delete 1.5', None), ('other 5', None), ('delete ' + '9' * 19, int('9' * 19)), ('delete ' + '9' * 20, None)):
			self.assertEqual(keywords.parse_count_arg(text, 'delete'), expected, text)
		self.assertIsNone(keywords.parse_count_arg('5', ''))

	def test_separator_ignores_links_and_escapes(self):
		for text, start, expected in (('a/b', 0, 1), ('a//b/c', 0, 4), ('see http://x.y/z /end', 0, 17), ('/x', 0, 0), ('a/b/c', 2, 3), ('plain', 0, -1),
				('HTTPS://x/y', 0, -1), ('a//', 0, -1)):
			self.assertEqual(keywords.find_symbol(text, '/', start), expected, text)
		self.assertEqual(keywords.find_symbol('http|x', '|'), 4)
		self.assertEqual(keywords.find_symbol('aXb', 'x'), 1)
		self.assertEqual(keywords.find_symbol('abc', ''), -1)
		self.assertEqual(keywords.unescape('a//b http://x//y ///'), 'a/b http://x//y //')

	def test_symbols_that_contain_each_other(self):
		for prefix, suffix, expected in (('*', '**', True), ('**', '*', True), ('*', '/', False), ('', '/', False), (None, None, False)):
			self.assertIs(keywords.overlap(dict(prefix_symbol=prefix, suffix_symbol=suffix)), expected)

	def test_conflicts(self):
		base = dict(start_keyword='start', stop_keyword='stop', prefix_symbol='-', suffix_symbol='/', delete_keyword='del', repeat_keyword='rep')
		self.assertFalse(keywords.conflicts(base))
		for change, bad in ((dict(stop_keyword='START'), {'start'}), (dict(stop_keyword=' '), {''}), (dict(stop_keyword='del 5'), {'del 5'}),
				(dict(stop_keyword='rep x'), {'rep x'}), (dict(stop_keyword='start-'), {'start-', 'start'}),
				(dict(delete_keyword='start-'), {'start-', 'start'})):
			self.assertEqual(keywords.conflicts(base | change), bad, change)
		self.assertTrue(keywords.accepts(base, 'start_keyword', 'start-x'))
		self.assertFalse(keywords.accepts(base, 'start_keyword', 'startx'))
		self.assertFalse(keywords.accepts(base, 'stop_keyword', 'stop now'))
		self.assertFalse(keywords.accepts({}, 'stop_keyword', 'stop'))


class Logs(unittest.TestCase):
	def record(self, text, line=1, name='app', args=(), exc=None):
		return logging.LogRecord(name, logging.WARNING, 'file', line, text, args, exc)

	def test_repeats_are_dropped_for_thirty_seconds(self):
		clock = Clock()
		filter_ = logger.Filter()
		with patch.object(logger, 'time', clock):
			self.assertIs(filter_.filter(self.record('a')), True)
			clock.now += 29
			self.assertIs(filter_.filter(self.record('a')), False)
			self.assertIs(filter_.filter(self.record('a', 2)), True)
			clock.now += 1
			self.assertIs(filter_.filter(self.record('a')), True)
			for line in range(3, 600):
				filter_.filter(self.record('a', line))
		self.assertEqual(len(filter_.times), 512)
		self.assertEqual(min(key[2] for key in filter_.times), 88)

	def test_secrets_never_reach_the_file(self):
		for number, (text, args) in enumerate((('token %s', ('123456:abc',)), ('+9647700000000', ()), ('x' * 64, ()), ('API_HASH 1', ()), ('Password', ()))):
			record = self.record(text, number, args=args)
			logger.Filter().filter(record)
			self.assertEqual(record.getMessage(), 'Sensitive details withheld')
		record = self.record('plain 12345', 9)
		logger.Filter().filter(record)
		self.assertEqual(record.getMessage(), 'plain 12345')

	def test_setup_replaces_and_closes_the_previous_listener(self):
		root = logging.getLogger()
		self.addCleanup(root.setLevel, root.level)
		self.addCleanup(root.handlers.__setitem__, slice(None), root.handlers[:])
		transport = logging.getLogger('telethon')
		self.addCleanup(transport.setLevel, transport.level)
		import tempfile
		folder = self.enterContext(tempfile.TemporaryDirectory())
		path = Path(folder) / 'deep/logs/bot.log'
		self.addCleanup(logger.close)
		with patch.object(config, 'LOG_FILE', str(path)), redirect_stderr(io.StringIO()) as shown:
			logger.setup_logging()
			first = logger.listener
			logger.setup_logging()
			self.assertIsNone(first._thread)
			self.assertEqual(root.handlers, [logger.listener.input])
			self.assertEqual(root.level, logging.INFO)
			logging.getLogger('sample').info('ready')
			logger.close()
		self.assertEqual(root.handlers, [])
		self.assertRegex(path.read_text(encoding='utf-8'), r'^\d{4}-\d\d-\d\d .* \| INFO \| test_service_health:\d+ \| .*ready\n$')
		self.assertIn('| INFO |', shown.getvalue())
		logger.close()

	def test_dropped_count_survives_a_full_queue(self):
		pending = queue.Queue(1)
		handler = logger.Background(pending)
		self.addCleanup(handler.close)
		with patch.object(logger.Background, 'dropped', 0):
			for _ in range(3):
				handler.enqueue(self.record('x'))
			self.assertEqual(logger.Background.dropped, 2)
			pending.get_nowait()
			handler.enqueue(self.record('y'))
			self.assertEqual(pending.get_nowait().getMessage(), 'Log records dropped: 2')
			self.assertEqual(logger.Background.dropped, 1)


class Setup(test_setup_env.SetupTests):
	"""Uses the prepared folder and prompts of test_setup_env."""

	def test_missing_or_changed_key_never_creates_another(self):
		Path('database').mkdir()
		install_storage.SETUP_PENDING.write_text('elsewhere')
		with self.assertRaisesRegex(SystemExit, 'key path changed'):
			Path('test.key').write_bytes(b'k' * 32)
			install_storage.prepare_storage(False)
		Path('test.key').write_bytes(b'short')
		with self.assertRaisesRegex(ValueError, 'Invalid Bunny key'):
			install_storage.needs_key(False)

	def test_service_without_terminal_cannot_confirm_a_new_key(self):
		for stdin, stderr in ((False, True), (True, False)):
			with patch('sys.stdin.isatty', return_value=stdin), patch('sys.stderr.isatty', return_value=stderr):
				with self.assertRaisesRegex(SystemExit, 'Missing key'):
					install_storage.needs_key(False)
				with self.assertRaisesRegex(SystemExit, 'terminal'):
					setup_env.interactive(True, None, set())
		self.read.return_value = 'no'
		with self.assertRaisesRegex(SystemExit, 'cancelled'):
			install_storage.needs_key(False)
		self.assertTrue(install_storage.needs_key(True))

	def test_every_trace_of_old_data_blocks_a_fresh_install(self):
		install_storage.check_fresh_install()
		for path in ('test.key', 'database/account_manager.db', 'database/account_manager.db-wal', 'bot_session.session', 'data/media/x',
				'database/backups/x', 'database/recovery/x'):
			target = Path(path)
			target.parent.mkdir(parents=True, exist_ok=True)
			target.touch()
			with self.subTest(path=path), self.assertRaisesRegex(SystemExit, 'Restore your existing'):
				install_storage.check_fresh_install()
			target.unlink()
			if target.name == 'x':
				target.parent.rmdir()
		install_storage.check_fresh_install()

	def test_fresh_storage_is_created_once(self):
		with patch.object(config, 'DB_PATH', 'database/account_manager.db'):
			self.addCleanup(os.umask, os.umask(0o077))
			install_storage.prepare_storage(True)
			key = vault.key_path().read_bytes()
			size = Path(config.DB_PATH).stat().st_size
			install_storage.prepare_storage(False)
		self.assertGreater(size, 0)
		self.assertEqual(vault.key_path().read_bytes(), key)
		self.assertFalse(install_storage.SETUP_PENDING.exists())

	def test_changed_settings_file_is_not_overwritten(self):
		setup_env.ENV.write_bytes(b'A=1\n')
		with self.assertRaisesRegex(SystemExit, 'changed during setup'):
			setup_env.save({'B': '2'}, b'A=0\n')
		self.assertEqual(setup_env.ENV.read_text(), 'A=1\n')
		setup_env.save({'A': '3', 'B': '2'}, b'A=1\n')
		self.assertEqual(setup_env.ENV.read_text(), 'A=3\nB=2\n')
		self.assertEqual([path.name for path in Path().iterdir()], ['.env'])

	def test_identifiers_at_their_limits(self):
		self.assertTrue(setup_env.valid('API_ID', '2147483647', r'[1-9][0-9]{0,9}'))
		self.assertFalse(setup_env.valid('API_ID', '2147483648', r'[1-9][0-9]{0,9}'))
		self.assertFalse(setup_env.valid('API_ID', 'x', r'[1-9][0-9]{0,9}'))
		self.assertEqual(setup_env.numeric_id(str(2 ** 63 - 1)), 2 ** 63 - 1)
		self.assertEqual(setup_env.numeric_id('1'), 1)
		self.assertEqual(setup_env.numeric_id(str(-(2 ** 63)), signed=True), -(2 ** 63))
		for value, signed in ((2 ** 63, False), (0, False), (-1, False), (-(2 ** 63) - 1, True), (0, True)):
			with self.assertRaises(ValueError):
				setup_env.numeric_id(str(value), signed=signed)

	def test_unreadable_password_prompt_is_not_shown(self):
		import warnings

		def visible(prompt):
			warnings.warn('echo', setup_env.getpass.GetPassWarning)
			return 'secret'
		self.secret.side_effect = visible
		with self.assertRaises(setup_env.getpass.GetPassWarning):
			setup_env.hidden('x')

	def test_invalid_settings_path(self):
		setup_env.ENV.mkdir()
		with self.assertRaisesRegex(SystemExit, 'Invalid .env path'):
			setup_env.configure()


for name in [name for name in dir(test_setup_env.SetupTests) if name.startswith('test_')]:
	setattr(Setup, name, None)


class Launcher(unittest.TestCase):
	def test_dependencies_must_match_exactly(self):
		import tempfile
		folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
		(folder / 'requirements.lock').write_text('# comment\n\na==1\nb==2\n')
		versions = dict(a='1', b='2')

		def version(name):
			if name not in versions:
				raise bootstrap.metadata.PackageNotFoundError
			return versions[name]
		with patch.object(bootstrap, 'ROOT', folder), patch.object(bootstrap.metadata, 'version', version):
			self.assertIs(bootstrap.needs_install(), False)
			versions['b'] = '3'
			self.assertIs(bootstrap.needs_install(), True)
			versions.pop('b')
			self.assertIs(bootstrap.needs_install(), True)

	def test_supported_versions(self):
		for version, expected in (((3, 10, 9), False), ((3, 11, 0), True), ((3, 15, 1), True), ((3, 16, 0), False)):
			with patch.object(bootstrap.sys, 'version_info', version):
				self.assertIs(bootstrap.supported(), expected)

	def test_service_starts_from_its_folder_with_private_files(self):
		import main
		with (patch.object(bootstrap, 'ENV', Path(sys.prefix)), patch.object(bootstrap.os, 'chdir') as folder, patch.object(bootstrap.os, 'umask') as mask,
				patch.object(bootstrap, 'needs_install', return_value=False), patch.object(bootstrap.subprocess, 'run') as run,
				patch('utils.setup_env.configure', return_value=True) as configure, patch.object(main, 'run') as service):
			self.assertEqual(bootstrap.launch(), 0)
		folder.assert_called_once_with(bootstrap.ROOT)
		mask.assert_called_once_with(0o077)
		configure.assert_called_once_with(automatic=True)
		service.assert_called_once_with(True)
		run.assert_called_once_with([sys.executable, '-m', 'pip', 'check'], check=True)

	def test_prepare_uses_a_private_mask_and_creates_only_when_asked(self):
		with (patch.object(prepare.os, 'umask') as mask, patch.object(prepare.vault, 'create_key') as create,
				patch.object(prepare.db, 'init_db', AsyncMock()) as init, redirect_stdout(io.StringIO())):
			asyncio.run(prepare.prepare(False))
			create.assert_not_called()
			with patch.object(config, 'DB_PATH', '/absent/x.db'):
				asyncio.run(prepare.prepare(True))
			create.assert_called_once_with()
		self.assertEqual(init.await_count, 2)
		mask.assert_called_with(0o077)

	def test_command_line_entry(self):
		import subprocess
		import tempfile
		folder = self.enterContext(tempfile.TemporaryDirectory())
		root = Path(bootstrap.__file__).parent
		env = dict(os.environ, BUNNY_KEY_FILE=str(Path(folder) / 'key'), OWNER_ID='1', PYTHONPATH=str(root), PYTHONUTF8='1')
		(Path(folder) / 'database').mkdir()
		for arguments, code in ((['--init-key'], 0), ([], 0), (['--init-key'], 1)):
			result = subprocess.run([sys.executable, str(root / 'prepare.py'), *arguments], cwd=folder, env=env, capture_output=True, timeout=60)
			self.assertEqual(result.returncode, code, result.stderr)
		self.assertGreater((Path(folder) / 'database/account_manager.db').stat().st_size, 0)
		self.assertEqual((Path(folder) / 'key').stat().st_size, 32)


class Backups(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.object(backups, 'lock', asyncio.Lock()))
		backups.directory().mkdir()
		self.bot = Row(closing=False)

	async def schedule(self, data, **changes):
		backups.store(data)
		sleeps = []

		async def pause(seconds):
			sleeps.append(seconds)
			if len(sleeps) > 1:
				raise asyncio.CancelledError
		names = dict(save=AsyncMock(), rotate=AsyncMock()) | changes
		with patch.object(backups, 'asyncio', Row(sleep=pause)), patch.object(backups, 'time', Clock()), patch.multiple(backups, **names), \
				patch.object(backups, 'target', AsyncMock(return_value='channel')), \
				patch.dict(os.environ, BACKUP_PASSWORD='x'):
			with self.assertRaises(asyncio.CancelledError):
				await backups.scheduler(self.bot)
		return names['save'], names['rotate']

	async def test_scheduler_acts_only_when_due(self):
		four, five = [dict(id=n) for n in range(4)], [dict(id=n) for n in range(5)]
		for data, saves, rotations in ((dict(next=1000, entries=[]), 1, 0), (dict(next=1001, entries=four), 0, 0),
				(dict(next=1001, entries=four, pending=dict(id=1)), 1, 0), (dict(next=1001, entries=five), 0, 1), ({}, 0, 0)):
			save, rotate = await self.schedule(data)
			self.assertEqual((save.await_count, rotate.await_count), (saves, rotations), data)
		save, _ = await self.schedule(dict(next=0, entries=[]))
		save.assert_awaited_once_with(self.bot, True)
		async with backups.lock:
			save, _ = await self.schedule(dict(next=0, entries=[]))
		save.assert_not_awaited()

	async def test_unconfirmed_upload_is_checked_before_another(self):
		item = dict(id=7, doc=8, digest='d', stamp=900, partial=False)
		data = dict(channel=1, access=1, entries=[], pending=item, next=0)
		clock = Clock()
		for scheduled, stamp, uploads in ((True, clock.now - 10, 0), (True, clock.now - backups.period, 1), (False, clock.now - 10, 1)):
			backups.store(data | dict(pending=item | dict(stamp=stamp)))

			async def upload(bot, channel, state, folder, verifying=None):
				state['entries'].append(dict(id=9, partial=True))
			with patch.object(backups, 'target', AsyncMock()), patch.multiple(backups, time=clock, get_file=AsyncMock(), rotate=AsyncMock(), critical=AsyncMock()), \
					patch.object(backups, 'upload', AsyncMock(side_effect=upload)) as sent:
				partial = await backups.save(self.bot, scheduled)
			self.assertEqual((sent.await_count, partial), (uploads, bool(uploads)), (scheduled, stamp))
			self.assertNotIn('pending', backups.state() if uploads == 0 else {})

	async def test_unreachable_pending_waits_until_the_next_period(self):
		item = dict(id=7, doc=8, digest='d', partial=False)
		clock = Clock(backups.period * 2)
		for stamp, uploads in ((clock.now - 10, 0), (clock.now - backups.period, 1)):
			backups.store(dict(channel=1, access=1, entries=[dict(id=1)], pending=item | dict(stamp=stamp), next=0))
			with patch.object(backups, 'target', AsyncMock()), patch.multiple(backups, time=clock, rotate=AsyncMock()), patch.object(backups, 'verify_upload', AsyncMock(side_effect=OSError)), \
					patch.object(backups, 'upload', AsyncMock()) as sent:
				if uploads:
					await backups.save(self.bot, True)
				else:
					with self.assertRaises(OSError):
						await backups.save(self.bot, True)
			self.assertEqual(sent.await_count, uploads)

	async def test_rejected_document_is_forgotten_and_never_listed(self):
		data = dict(entries=[dict(id=1)], pending=dict(id=7, stamp=5), next=0)
		with patch.object(backups, 'get_file', AsyncMock(side_effect=backups.InvalidBackup)) as get, self.assertLogs(level='WARNING'):
			self.assertIs(await backups.verify_upload(self.bot, 'c', data, self.root), False)
		get.assert_awaited_once()
		self.assertEqual(backups.state(), dict(entries=[dict(id=1)], next=0))
		data = dict(entries=[], pending=dict(id=7, stamp=5), next=0)
		with patch.object(backups, 'get_file', AsyncMock(side_effect=OSError)) as get, patch.object(backups.asyncio, 'sleep', AsyncMock()) as pause, \
				self.assertRaises(OSError):
			await backups.verify_upload(self.bot, 'c', data, self.root)
		self.assertEqual((get.await_count, [call.args[0] for call in pause.await_args_list]), (3, [1, 2]))

	async def test_partial_warning_is_sent_once_per_change(self):
		data = dict(entries=[dict(partial=True)])
		with patch.object(backups, 'critical', AsyncMock()) as alert:
			for partial, warned in ((True, 1), (True, 1), (False, 1), (True, 2)):
				data['entries'] = [dict(partial=partial)]
				await backups.notify_partial(data)
				self.assertEqual((alert.await_count, backups.state()['warned']), (warned, partial))
		self.assertIs(backups.RetentionFailed(True).partial, True)
		self.assertEqual(str(backups.RetentionFailed(True)), 'Backup retention failed')

	async def test_upload_is_a_quiet_document_and_recorded_before_checking(self):
		sent = Row(id=4, document=Row(id=5))
		bot = Row(send_file=AsyncMock(return_value=sent))
		data = dict(entries=[], next=0)

		async def verify(bot_, channel, state, folder):
			self.assertEqual(backups.state()['pending']['id'], 4)
			return True
		with patch.dict(os.environ, BACKUP_PASSWORD='x'), patch.object(backups, 'verify_upload', verify):
			await backups.upload(bot, 'channel', data, self.root)
		self.assertEqual(bot.send_file.await_args.kwargs, dict(force_document=True, silent=True))
		with patch.dict(os.environ, BACKUP_PASSWORD='x'), patch.object(backups, 'verify_upload', AsyncMock(return_value=False)), \
				self.assertRaises(backups.InvalidBackup):
			await backups.upload(bot, 'channel', data, self.root)

	async def test_state_file_errors(self):
		self.assertEqual(backups.state(), {})
		(backups.directory() / 'channel.json').write_text('{')
		with self.assertRaises(ValueError):
			backups.state()
		with patch.object(db, 'archive_job', AsyncMock()), self.assertRaisesRegex(OSError, 'Missing download'):
			message = Row(document=Row(id=5), chat_id=1)
			bot = Row(get_messages=AsyncMock(return_value=message), download_media=AsyncMock(return_value=None))
			with patch.object(backups.utils, 'get_peer_id', return_value=1):
				await backups.get_file(bot, 'chat', dict(id=1, doc=5, digest='x'), self.root / 'x')
