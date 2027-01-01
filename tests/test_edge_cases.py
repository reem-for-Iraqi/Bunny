"""Rare branches: late cancellation, replaced work, damaged files and refused reads."""
import asyncio
import sqlite3
from contextlib import chdir, contextmanager
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, Mock, patch

from database import db, migration, models, restore, snapshots, vault
from handlers.owner import member_accounts
from handlers.user import auth, client_events, interaction_reply, list_albums, list_cycle, list_editor, monitor, monitor_notices, mute_incoming, start_cmd
from handlers.user.delete import progress as deletion
from handlers.user.delete import replies, scan
from managers import linking, permissions, profile, recovery, session_link
from managers import process_manager as jobs
from managers import session_manager as sessions
from tests import test_setup_env
from tests.support import Case
from utils import install_storage, setup_env, ui
from utils import localization as i18n


class Edges(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(chdir(self.root))
		self.enterContext(patch.multiple(permissions, restricted=set(), member_restricted=set()))
		self.enterContext(patch.multiple(ui, user_states={}, user_data={}, touched={}, last_messages={}, last_owners={}))

	async def test_bot_name_is_changed_only_when_different(self):
		names = iter(('Bunny', 'Old', 'Bunny'))
		bot = AsyncMock(side_effect=lambda request: Record(name=next(names)) if type(request).__name__ == 'GetBotInfoRequest' else None)
		bot.get_me = AsyncMock(return_value=Record(bot=False))
		await profile.sync(bot)
		bot.assert_not_awaited()
		bot.get_me.return_value.bot = True
		await profile.sync(bot)
		requests = [(type(call.args[0]).__name__, call.args[0].lang_code) for call in bot.await_args_list]
		self.assertEqual(requests, [('GetBotInfoRequest', ''), ('GetBotInfoRequest', 'ar'), ('SetBotInfoRequest', 'ar'), ('GetBotInfoRequest', 'en')])
		self.assertEqual(bot.await_args_list[2].args[0].name, 'Bunny')
		bot.get_me.side_effect = OSError
		with self.assertLogs(level='WARNING'):
			await profile.sync(bot)

	async def test_album_parts_are_joined_before_any_decision(self):
		def part(mid):
			return Record(id=mid, chat_id=5, message=Record(id=mid), client='client', delete=AsyncMock())
		client_events.owner_hooks or client_events.refresh_hooks()
		with patch.object(client_events, 'ALBUM_DELAY', 0), patch.object(client_events, 'albums', {}), patch.object(client_events, 'route_message', AsyncMock()) as route, \
				patch.object(sessions, 'clients', {2: 'client'}):
			parts = [part(9), part(7)]
			for item in parts:
				await client_events.buffer_album(item, 2, 50)
			await self.reach(lambda: route.await_count)
			album, uid, hooks = route.await_args.args
			self.assertEqual(([item.id for item in album.parts], album.message.id, uid), ([7, 9], 7, 2))
			self.assertIs(hooks, client_events.member_hooks)
			self.assertFalse(client_events.albums)
			await client_events.flush_album((2, 5, 50))
			route.assert_awaited_once()
			# حساب أُوقف أو استُبدل عميله أثناء التجميع لا يعالج ألبومه.
			for change in (lambda: sessions.clients.update({2: 'other'}), lambda: (sessions.clients.clear(), jobs.blocked.add(2))):
				change()
				client_events.albums[2, 5, 51] = [part(1)]
				await client_events.flush_album((2, 5, 51))
			route.assert_awaited_once()
			client_events.albums[1, 5, 51] = [part(1)]
			await client_events.flush_album((1, 5, 51))
			self.assertIs(route.await_args.args[2], client_events.owner_hooks)
			for number in range(1025):
				client_events.albums[2, 0, number] = []
			await client_events.buffer_album(part(1), 2, 999)
			self.assertNotIn((2, 0, 0), client_events.albums)
			self.assertEqual(len(client_events.albums), 1025)
			client_events.albums.clear()
			await self.reach(lambda: len(asyncio.all_tasks()) == 1)

	async def test_worker_ends_when_there_is_nothing_to_run(self):
		for settings, session, active in ((None, 'x', True), (dict(is_active=0), 'x', True), (dict(is_active=1), None, True), (dict(is_active=1), 'x', False)):
			client = AsyncMock()
			with patch.object(sessions, 'read_settings', AsyncMock(return_value=settings)), patch.object(session_link, 'read_session', AsyncMock(return_value=session)), \
					patch.object(session_link, 'make_client', return_value=client) as make, patch.object(sessions, 'activate', AsyncMock(return_value=active)):
				await asyncio.wait_for(sessions.watch(2), 5)
			self.assertEqual(make.call_count, int(session is not None and bool(settings and settings['is_active'])))

	async def test_failed_start_after_linking_is_not_called_ready(self):
		event, client = Record(sender_id=2), AsyncMock()
		client.get_me.return_value = Record(id=2, bot=False)
		client.session = Record(save=lambda: 'saved')
		for start, ready in ((AsyncMock(side_effect=OSError), True), (AsyncMock(return_value=True), False), (AsyncMock(return_value=False), True)):
			await db.execute('DELETE FROM sessions')
			with patch.object(auth, 'screen', AsyncMock()) as shown, patch.object(linking, 'cancel', AsyncMock()) as cancel, patch.object(auth.logging, 'warning'), \
					patch.object(sessions, 'start_session', start), patch.object(session_link, 'wait_ready', AsyncMock(return_value=ready)):
				await auth.complete(event, 'bot', dict(client=client))
			client.log_out.assert_not_awaited()
			self.assertEqual((await models.get_session(2), (await models.get_settings(2))['is_active']), ('saved', 1))
			cancel.assert_awaited_once_with(2)
			shown.assert_awaited_once_with(event, 'bot', i18n.text(2, 'auth.linked_not_ready'), 'settings.return')

	async def test_reply_in_another_chat_or_topic_is_not_a_target(self):
		def event(answer, topic=None):
			command = Record(id=9, reply_to_msg_id=5, reply_to=Record(reply_to_msg_id=5, reply_to_top_id=topic, forum_topic=bool(topic), quote=False))
			return Record(message=command, chat_id=1, client=AsyncMock(), get_reply_message=AsyncMock(side_effect=[answer]))
		self.assertIs(await replies.reply_sender(Record(message=Record(reply_to=None), chat_id=1)), replies.UNRESOLVED)
		for answer in (OSError(), None, Record(id=6, chat_id=1, sender_id=7), Record(id=5, chat_id=2, sender_id=7)):
			self.assertIs(await replies.reply_sender(event(answer)), replies.UNRESOLVED)
		self.assertEqual(await replies.reply_sender(event(Record(id=5, chat_id=1, sender_id=7, grouped_id=None))), 7)

	async def test_message_topic(self):
		for reply, expected in ((None, None), (Record(reply_to_top_id=3, reply_to_msg_id=4, forum_topic=True), 3), (Record(reply_to_top_id=None, reply_to_msg_id=4, forum_topic=True), 4),
				(Record(reply_to_top_id=None, reply_to_msg_id=4, forum_topic=False), None), (Record(reply_to_top_id=3, reply_to_msg_id=4), None), (Record(), None)):
			self.assertEqual(scan.message_topic(Record(reply_to=reply)), expected)
		self.assertIsNone(scan.message_topic(Record()))

	async def test_range_filter_limits(self):
		def allowed(mid, chat=1, sender=None, high=9, author=7):
			return scan.matches(Record(id=mid, chat_id=chat, sender_id=author), 1, 5, high, 7, sender)
		self.assertEqual([allowed(mid) for mid in (4, 5, 7, 8, 9)], [False, True, False, True, False])
		self.assertTrue(allowed(90, high=0))
		self.assertFalse(allowed(5, chat=2))
		self.assertEqual([allowed(5, sender=value) for value in ('me', 7, 8)], [True, True, False])

	async def test_deletion_units_count_albums_once(self):
		state = deletion.Progress('x', 1)
		state.begin([1, 2, 3], {1: 'album', 2: 'album'})
		self.assertEqual(state.unknown, 2)
		self.assertTrue(state.clear(99))
		self.assertFalse(state.clear(1))
		self.assertTrue(state.clear(2))
		self.assertTrue(state.clear(2))
		state = deletion.Progress('x', 1)
		state.reason = 'delete.refused'
		state.deleted = 3
		self.assertEqual(state.summary(user_id=2), i18n.text(2, 'delete.refused'))

	async def test_monitor_target_forms(self):
		screen = self.enterContext(patch.object(monitor, 'send_or_edit', AsyncMock()))
		client = AsyncMock()
		client.get_entity.side_effect = ValueError
		for text, target in ((' @name ', 'name'), ('123', 123), ('-100123', -100123), ('-x', '-x')):
			ui.set_state(2, 'monitor_add')
			event = Record(sender_id=2, message=Record(text=text), delete=AsyncMock())
			await monitor.add_monitor_process(event, client)
			client.get_entity.assert_awaited_with(target)
			event.delete.assert_awaited_once_with()
		self.assertEqual(screen.await_count, 4)
		ui.set_state(2, None)
		event = Record(sender_id=2, message=Record(text='1'), delete=AsyncMock())
		await monitor.add_monitor_process(event, client)
		event.delete.assert_not_awaited()

	async def test_monitor_notice_passes_cancellation_on(self):
		with patch.object(models, 'get_monitored_user', AsyncMock(side_effect=OSError)), self.assertLogs(level='WARNING'):
			await monitor_notices.check_and_notify_monitored_message(Record(message=Record(), is_group=True, sender_id=5, out=False), 2)

	async def test_confirmed_mute_reply_failure_and_cancellation(self):
		record = dict(client=AsyncMock(), chat_id=5, message_id=7, user_id=2, target_id=9, settings=dict(mute_reply=1, active_list_id=3))
		seen = []

		async def reply(event, key, settings, target):
			seen.append((event.chat_id, event.message.id, key, target, next(iter(mute_incoming.pending)).target_id))
			raise OSError
		with patch.object(mute_incoming, 'pending', {}), patch.object(mute_incoming, 'reply', reply):
			with self.assertLogs(level='WARNING'):
				await mute_incoming.confirm_group(record)
			self.assertEqual(seen, [(5, 7, (2, 5, 3), 9, 9)])
			self.assertFalse(mute_incoming.pending)
			with patch.object(mute_incoming, 'reply', AsyncMock(side_effect=asyncio.CancelledError)):
				await mute_incoming.confirm_group(record)
			waiting = asyncio.Event()

			async def slow(*args):
				waiting.set()
				await asyncio.Event().wait()
			with patch.object(mute_incoming, 'reply', slow):
				task = asyncio.create_task(mute_incoming.confirm_group(record))
				await waiting.wait()
				task.cancel()
				await asyncio.gather(task, return_exceptions=True)
			self.assertTrue(task.cancelled())
			await asyncio.gather(*mute_incoming.pending, return_exceptions=True)
			record['client'].delete_messages.assert_awaited_with(5, [7])
			for change in (dict(settings=None), dict(settings=dict(mute_reply=0, active_list_id=3)), dict(settings=dict(mute_reply=1, active_list_id=None))):
				await mute_incoming.confirm_group(record | change)
			jobs.blocked.add(2)
			await mute_incoming.confirm_group(record)
			record['client'].delete_messages.side_effect = OSError
			jobs.blocked.clear()
			with self.assertLogs(level='WARNING'):
				await mute_incoming.confirm_group(record)
			self.assertEqual(len(seen), 1)

	async def test_cycle_ends_without_settings_list_or_permission(self):
		cycle = list_cycle.ListCycle(['a'], list_id=1)
		cycle.preferences = AsyncMock(return_value=None)
		cycle.refresh = AsyncMock(return_value=True)
		self.assertIs(await cycle.advance(2, 'c'), False)
		cycle.preferences.return_value = dict(random_send=0)
		cycle.refresh.return_value = False
		self.assertIs(await cycle.advance(2, 'c'), False)
		cycle.refresh.return_value = True
		permissions.member_restricted.add((2, 'repeat_list'))
		self.assertIs(await cycle.advance(2, 'c'), False)

	async def test_start_word_without_a_known_target(self):
		event = Record(message=Record(reply_to_msg_id=5), delete=AsyncMock(), chat_id=1)
		with patch.object(start_cmd.reply_target, 'sender', AsyncMock(return_value=None)):
			self.assertTrue(await start_cmd.process_start_command(event, 2, 'go', 'go', 'go', '-', '/', {}))
		event.delete.assert_not_awaited()
		event.message.reply_to_msg_id = None
		event.delete.side_effect = OSError
		self.assertTrue(await start_cmd.process_start_command(event, 2, 'go', 'go', 'go', '-', '/', dict(active_list_id=None)))
		self.assertFalse(await start_cmd.process_start_command(event, 2, 'gone', 'gone', 'go', '-', '/', {}))

	async def test_start_text_around_each_item(self):
		await models.add_list(2, 'x', ['a'])
		key = (await models.get_lists(2))[0]['list_id']
		event = Record(message=Record(reply_to_msg_id=None), delete=AsyncMock(), chat_id=1)
		settings = dict(active_list_id=key, reply_status='continuous')
		for text, prefix, suffix in (('go', '', ''), ('Go-hi', 'hi', ''), ('go- hi', 'hi ', ''), ('go-a/b', 'a', 'b'), ('go/b ', '', ' b'), ('go-a//b/c', 'a/b', 'c'), ('go-http://x/y', 'http://x/y', '')):
			with patch.object(start_cmd, 'start_sending_task', AsyncMock()) as start:
				self.assertTrue(await start_cmd.process_start_command(event, 2, text.strip(), text, 'go', '-', '/', settings))
			start.assert_awaited_once_with(event, None, 2, settings, ['a'], prefix, suffix, fallback_mention_id=None)
		await db.execute("UPDATE lists SET content='[]'")
		models._versions.clear()
		with patch.object(start_cmd, 'start_sending_task', AsyncMock()) as start:
			self.assertTrue(await start_cmd.process_start_command(event, 2, 'go', 'go', 'go', '-', '/', settings))
			start.assert_not_awaited()

	async def test_replaced_interaction_state_sends_nothing(self):
		state = interaction_reply.InteractionState(['a'], '', '', None, 1, 2, 0, 0)
		with patch.object(interaction_reply.process_manager, 'process_for', side_effect=[state, None]), patch.object(interaction_reply, 'deliver', AsyncMock()) as deliver:
			self.assertTrue(await interaction_reply.process_interaction_reply(Record(chat_id=1, sender_id=5), 2))
		deliver.assert_not_awaited()

	async def test_list_album_release_belongs_to_its_task(self):
		with patch.object(list_albums, 'bot_albums', dict(k=dict(task='new'))), patch.object(list_albums, 'BOT_ALBUM_DELAY', 0):
			list_albums.release_album('k', 'old')
			self.assertIn('k', list_albums.bot_albums)
			list_albums.release_album('k', 'new')
			self.assertFalse(list_albums.bot_albums)
			self.assertIsNone(await list_albums.flush_album('k'))
			done, running = asyncio.create_task(asyncio.sleep(0)), asyncio.create_task(asyncio.Event().wait())
			await done
			list_albums.bot_albums.update(a=dict(task=done), b=dict(task=running))
			list_albums.drop_album('a')
			list_albums.drop_album('b')
			await asyncio.gather(running, return_exceptions=True)
			self.assertEqual((done.cancelled(), running.cancelled()), (False, True))

	async def test_draft_replaced_during_save_is_not_written(self):
		first, second = dict(save_button=b's', items=['a'], name='x'), {}
		ui.set_state(2, 'list_ask_content', first)

		async def finish(data):
			ui.user_data[2] = second
		event = Record(sender_id=2, data=b's', answer=AsyncMock())
		with patch.object(list_editor.draft_downloads, 'finish', finish), patch.object(list_albums, 'flush_pending', AsyncMock()):
			await list_editor.save_list(event, AsyncMock())
		self.assertFalse(await models.get_lists(2))
		self.assertIs(ui.get_data(2), second)

	async def test_restricted_member_purge_waits_for_reminder_cleanup(self):
		with patch('managers.ownership.forget', AsyncMock(return_value=False)), patch.object(sessions, 'logout_client', AsyncMock()):
			self.assertIs(await member_accounts.purge_member(2), False)
		self.assertTrue(await models.get_user(2))


class Storage(Case):
	async def test_closed_cached_connection_is_opened_again(self):
		await db.cached('SELECT 1')
		self.assertEqual((await db.cached('SELECT 5'))[0], 5)
		if db.pool is None:
			await asyncio.to_thread(db.connect)
		self.addAsyncCleanup(db.close_pool)
		db.pool.close()
		self.assertEqual((await db.cached('SELECT 6'))[0], 6)
		with self.assertRaises(sqlite3.OperationalError):
			await db.cached('SELECT * FROM missing')

	async def test_cache_is_bounded(self):
		await db.cached('SELECT 1')
		if db.pool is None:
			await asyncio.to_thread(db.connect)
		self.addAsyncCleanup(db.close_pool)
		for number in range(4100):
			db.cache['x', number] = number
		await db.cached('SELECT 7')
		self.assertNotIn(('x', 0), db.cache)

	async def test_empty_updates_change_nothing(self):
		with patch.object(db, 'execute', AsyncMock()) as execute:
			await models.update_settings(2)
			await models.update_commands()
		execute.assert_not_awaited()

	async def test_upgrade_report_failure_is_logged(self):
		with patch.object(migration.Path, 'write_text', side_effect=OSError), self.assertLogs(level='ERROR'):
			migration.report({}, {})

	async def test_only_empty_placeholders_are_replaced(self):
		target, staged = self.root / 'target', self.root / 'staged'
		staged.write_bytes(b'new')
		actions = []

		@contextmanager
		def rollback():
			yield Record(callback=lambda function, **options: actions.append((function, options)))
		with rollback() as undo:
			restore.prepare_target(target, staged, undo)
			self.assertFalse(actions)
			target.touch()
			restore.prepare_target(target, staged, undo)
			self.assertFalse(target.exists())
			actions[0][0](**actions[0][1])
			self.assertEqual(target.read_bytes(), b'')
			target.write_bytes(b'new')
			restore.prepare_target(target, staged, undo)
			target.write_bytes(b'old')
			with self.assertRaisesRegex(ValueError, 'conflict'):
				restore.prepare_target(target, staged, undo)
		self.assertEqual((target.read_bytes(), len(actions)), (b'old', 1))

	async def test_damaged_snapshot_is_never_returned(self):
		trial = Mock()
		trial.execute.return_value.fetchone.return_value = ('damaged',)
		with patch.object(snapshots.sqlite3, 'connect', return_value=trial), self.assertRaisesRegex(ValueError, 'Invalid snapshot'):
			snapshots.serialize(Mock())
		trial.serialize.assert_not_called()

	async def test_leftover_restore_files_only_mark_cleanup(self):
		pending = dict(token='t', path=self.root / 'x', digest='d', expires=1e12)
		with patch.object(recovery, 'pending', pending), patch.object(recovery, 'rescue', True), patch.object(recovery, 'discard', side_effect=OSError), \
				patch.object(db, 'archive_job', AsyncMock(return_value=True)), patch.object(recovery, 'reopen', AsyncMock()) as reopen, self.assertLogs(level='WARNING'):
			self.assertIs(await recovery.install(), False)
		reopen.assert_not_awaited()


class Setup(test_setup_env.SetupTests):
	"""Uses the prepared folder and prompts of test_setup_env."""

	def test_failures_are_explained_without_a_traceback(self):
		self.read.return_value = '1'
		with patch.object(setup_env, 'collect', side_effect=EOFError), self.assertRaisesRegex(SystemExit, 'Setup cancelled'):
			setup_env.interactive(False, b'', set())
		with patch.object(setup_env, 'collect', return_value={}), patch.object(setup_env, 'save', side_effect=OSError(28, 'full')), self.assertRaisesRegex(SystemExit, r'\(28\)'):
			setup_env.interactive(False, b'', set())

	def test_unreadable_old_database_never_gets_a_new_key(self):
		path = test_setup_env.Path('old.db')
		with patch('sqlite3.connect', side_effect=sqlite3.OperationalError), self.assertRaisesRegex(SystemExit, 'cannot be opened'):
			install_storage.verify_legacy(path)
		conn = Mock()
		for answers, message in ((sqlite3.DatabaseError(), 'not readable'), ([Mock(), Mock(fetchone=lambda: ('bad',))], 'integrity check')):
			conn.execute.side_effect = answers
			with patch('sqlite3.connect', return_value=conn), self.assertRaisesRegex(SystemExit, message):
				install_storage.verify_legacy(path)
		self.assertFalse(vault.key_path().exists())


for name in [name for name in dir(test_setup_env.SetupTests) if name.startswith('test_')]:
	setattr(Setup, name, None)
