"""Exact rules of access, routing, reminders, permissions and shutdown that broad tests can miss."""
import asyncio
import json
import os
import sqlite3
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, Mock, patch

from telethon import errors, events, functions, types

import config
import main
from database import db, models
from handlers.user import kick_all, mute_incoming, reply_target
from managers import (
	access,
	alerts,
	backups,
	button_features,
	client_events,
	command_router,
	event_info,
	health,
	keep_online,
	keywords,
	linking,
	list_notices,
	media_cache,
	ownership,
	ownership_check,
	ownership_notice,
	ownership_store,
	permissions,
	recovery,
)
from managers import process_manager as jobs
from managers import session_manager as sessions
from tests.support import Case
from tests.test_transfer_guard import START
from utils import localization as i18n
from utils import ui


class Access(Case):
	def bot(self):
		with chdir(self.root):
			return access.OrderedBot(None, 1, 'x')

	async def test_new_updates_are_refused_while_closing_or_restoring(self):
		bot = self.bot()
		callback = AsyncMock()
		self.assertEqual((bot.generation, bot.closing, bot.members._value), (0, False, 16))
		for closing, maintenance in ((True, False), (False, True)):
			bot.closing = closing
			bot.gate = Mock(side_effect=AssertionError('A closed bot must not queue work'))
			with patch.object(recovery, 'maintenance', maintenance):
				await bot.ordered(2, callback, 'x')
		callback.assert_not_awaited()

	async def test_members_share_slots_and_owner_does_not_wait(self):
		bot = self.bot()
		bot.members = asyncio.Semaphore(1)
		release, seen = asyncio.Event(), []

		async def work(update):
			seen.append(update)
			await release.wait()
		waiting = [asyncio.create_task(bot.ordered(uid, work, uid)) for uid in (2, 3, 1)]
		await self.reach(lambda: len(seen) == 2)
		self.assertEqual(seen, [2, 1])
		release.set()
		await asyncio.gather(*waiting)
		self.assertEqual(seen, [2, 1, 3])

	async def test_restore_invalidates_only_waiting_updates(self):
		bot = self.bot()
		bot.active[1] = asyncio.current_task()
		await bot.drain_members(0)
		self.assertEqual(bot.generation, 1)
		callback = AsyncMock()
		await bot.deliver(2, callback, 'x', 0)
		callback.assert_not_awaited()
		await bot.deliver(2, callback, 'x', 1)
		callback.assert_awaited_once_with('x')
		stuck = asyncio.create_task(asyncio.Event().wait())
		bot.active[2] = stuck
		with self.assertRaises(TimeoutError):
			await bot.drain_members(0)
		stuck.cancel()

	async def test_membership_read_is_retried_briefly(self):
		for failures, waits in ((1, [.1]), (2, [.1, .3])):
			with patch.object(models, 'get_user', AsyncMock(side_effect=[OSError] * failures + ['user'])), patch.object(access.asyncio, 'sleep', AsyncMock()) as pause:
				self.assertEqual(await access.membership(2), 'user')
			self.assertEqual([call.args[0] for call in pause.await_args_list], waits)
		event = Record(is_private=True, sender_id=2, respond=AsyncMock())
		with patch.object(models, 'get_user', AsyncMock(side_effect=OSError)), patch.object(access.asyncio, 'sleep', AsyncMock()), \
				self.assertRaises(events.StopPropagation):
			await access.authorize(event)
		event.respond.assert_awaited_once_with(i18n.text(2, 'start.access_retry'))


class Routing(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(permissions, restricted=set(), member_restricted=set()))
		self.enterContext(patch.object(client_events, 'seen', client_events.OrderedDict()))
		self.enterContext(patch.object(client_events, 'albums', {}))
		client_events.refresh_hooks()
		self.addCleanup(client_events.refresh_hooks)

	def event(self, mid=5, sender=7, chat=20, out=False, text='hi', **values):
		return Record(message=Record(id=mid, message=text, reply_to_msg_id=None, grouped_id=None, fwd_from=None), chat_id=chat, sender_id=sender, out=out,
			client='client', delete=AsyncMock(), **values)

	async def test_repeated_event_window(self):
		clock = Record(monotonic=lambda: clock.now, now=1000.0)
		with patch.object(client_events, 'time', clock):
			event = self.event()
			self.assertIs(client_events.duplicate(event, 2), False)
			self.assertIs(client_events.duplicate(event, 3), False)
			clock.now += 599
			self.assertIs(client_events.duplicate(event, 2), True)
			clock.now += 1
			self.assertIs(client_events.duplicate(event, 2), False)
			# التجديد ينقل المعرّف لآخر الصف، فلا يُسقط قبل الأقدم منه.
			self.assertEqual([key[0] for key in client_events.seen], [3, 2])
			self.assertIs(client_events.duplicate(self.event(mid=None), 2), False)
			self.assertIs(client_events.duplicate(self.event(mid=None), 2), False)
			client_events.seen.clear()
			for number in range(1, 8194):
				client_events.duplicate(self.event(mid=number), 2)
			self.assertEqual((len(client_events.seen), next(iter(client_events.seen))[2]), (8192, 2))
			clock.now = 0
			client_events.seen.clear()
			self.assertIs(client_events.duplicate(event, 2), False)

	async def test_session_event_needs_membership_and_a_new_id(self):
		with patch.object(sessions, 'clients', {2: 'client'}), patch.object(client_events, '_handle_message', AsyncMock()) as handle, \
				patch.object(models, 'allowed', AsyncMock(return_value=False)) as allowed:
			await client_events.handle_session_event(self.event(), 2)
			handle.assert_not_awaited()
			allowed.return_value = True
			for _ in range(2):
				await client_events.handle_session_event(self.event(), 2)
			handle.assert_awaited_once()

	async def test_restricted_features_leave_the_member_table_only(self):
		permissions.restricted.update({'mute', 'mute_reply'})
		client_events.refresh_hooks()
		self.assertEqual(set(client_events.member_hooks), {'transfer', 'monitor'})
		self.assertEqual(set(client_events.owner_hooks), {'transfer', 'monitor', 'mute'})
		permissions.restricted.remove('mute')
		client_events.refresh_hooks()
		self.assertEqual(client_events.member_hooks['mute'].keywords, dict(reply_enabled=False))
		permissions.restricted.clear()
		client_events.refresh_hooks()
		self.assertIs(client_events.member_hooks['mute'], mute_incoming.process_mute_incoming)
		permissions.member_restricted.add((2, 'mute_reply'))
		self.assertEqual(client_events.mute_hook(2, client_events.member_hooks).keywords, dict(reply_enabled=False))
		self.assertIs(client_events.mute_hook(1, client_events.owner_hooks), client_events.owner_hooks['mute'])

	def test_event_summary_defaults(self):
		plain = event_info.classify(Record(chat_id=1, message=Record()))
		self.assertEqual((plain.sender_id, plain.identity, plain.outgoing, plain.forwarded, plain.grouped_id, plain.is_group, plain.bot, plain.album),
			(None, None, False, False, None, False, False, False))
		full = event_info.classify(Record(chat_id=1, sender_id=None, sender_chat=Record(id=8), out=True, is_group=True, parts=[1], chat=Record(bot=True),
			message=Record(fwd_from=object(), grouped_id=3)))
		self.assertEqual((full.identity, full.outgoing, full.forwarded, full.grouped_id, full.is_group, full.bot, full.album), (8, True, True, 3, True, True, True))

	async def route(self, event, uid=2, **answers):
		calls = []

		def hook(name):
			async def run(*args, **kwargs):
				calls.append(name)
				return answers.get(name, False)
			return run
		hooks = {name: hook(name) for name in ('transfer', 'monitor', 'mute')}
		with patch.object(command_router, 'outgoing', AsyncMock(side_effect=lambda *args: calls.append('outgoing'))):
			await client_events.route_message(event, uid, hooks)
		return calls

	async def test_order_of_features_for_one_message(self):
		self.assertEqual(await self.route(self.event()), ['transfer', 'monitor', 'mute'])
		self.assertEqual(await self.route(self.event(), transfer=True), ['transfer'])
		self.assertEqual(await self.route(self.event(out=True)), ['transfer', 'monitor', 'outgoing'])
		self.assertEqual(await self.route(self.event(sender=2)), ['transfer', 'monitor', 'outgoing'])
		forwarded = self.event()
		forwarded.message.fwd_from = object()
		self.assertEqual(await self.route(forwarded), ['mute'])
		forwarded.out = True
		self.assertEqual(await self.route(forwarded), [])
		with patch.object(command_router, 'outgoing', AsyncMock()) as outgoing:
			await client_events.route_message(self.event(), 2, {})
			outgoing.assert_not_awaited()

	async def test_reply_references_are_recorded_from_each_message(self):
		with patch.object(reply_target, 'arrived') as arrived, patch.object(reply_target, 'remember') as remember:
			await self.route(self.event(mid=9))
			arrived.assert_called_once_with(2, 20, 7, 9)
			remember.assert_called_once_with(2, 20, 9, 7)
			forwarded = self.event()
			forwarded.message.fwd_from = object()
			await self.route(forwarded)
			arrived.assert_called_once()

	async def test_message_table_and_album_limits(self):
		client_events.member_hooks.clear()
		client_events.owner_hooks.clear()
		with patch.object(client_events, 'route_message', AsyncMock()) as route, patch.object(client_events.asyncio, 'sleep', AsyncMock()) as pause:
			await client_events._handle_message(self.event(), 2)
			self.assertIs(route.await_args.args[2], client_events.member_hooks)
			self.assertTrue(client_events.member_hooks)
			await client_events._handle_message(self.event(), 1)
			self.assertIs(route.await_args.args[2], client_events.owner_hooks)
			client_events.owner_hooks.clear()
			client_events.member_hooks.clear()
			client_events.albums[2, 5, 1] = [Record(id=None, client='c', message='m'), Record(id=4, client='c', message='n')]
			with patch.object(sessions, 'clients', {}):
				await client_events.flush_album((2, 5, 1))
			pause.assert_awaited_once_with(.4)
			self.assertTrue(client_events.owner_hooks)
			self.assertEqual([part.id for part in route.await_args.args[0].parts], [None, 4])
			client_events.albums.update({(2, 0, number): [] for number in range(1024)})
			with patch.object(client_events, 'flush_album', AsyncMock()):
				await client_events.buffer_album(self.event(), 2, 7)
				self.assertEqual(len(client_events.albums), 1025)
				await client_events.buffer_album(self.event(), 2, 8)
			self.assertEqual(len(client_events.albums), 1025)
			self.assertNotIn((2, 0, 0), client_events.albums)

	async def test_outgoing_words(self):
		commands = await models.get_commands()
		mute, unmute, kick = (commands[name] for name in ('mute_keyword', 'unmute_keyword', 'kickall_keyword'))
		with patch.object(jobs, 'dispatch', AsyncMock()) as dispatch, patch.object(jobs, 'start', AsyncMock()) as start:
			for word, feature in ((mute, 'mute'), (unmute, 'unmute')):
				event = self.event(out=True, text=word)
				await command_router.outgoing(event, 2)
				self.assertEqual(dispatch.await_args.args[:2], (2, feature))
				dispatch.reset_mock()
			replying = self.event(out=True, text='other words')
			replying.message.reply_to_msg_id = 3
			await command_router.outgoing(replying, 2)
			dispatch.assert_not_awaited()
			start.assert_not_awaited()
			with patch.object(kick_all, 'handle_kickall', AsyncMock()) as kickall:
				event = self.event(out=True, text=kick)
				event.delete.side_effect = OSError
				await command_router.outgoing(event, 2)
				self.assertEqual(start.await_args.args[:3], (2, 20, 'kick'))
				with self.assertLogs(level='WARNING'):
					await start.await_args.args[3]
				kickall.assert_awaited_once_with(event, 2)

	async def test_conflicting_word_stays_off_without_a_member_notice(self):
		commands = await models.get_commands()
		await models.update_commands(repeat_keyword=commands['mention_keyword'])
		with patch.object(ui, 'send_notification', AsyncMock()) as notice, patch.object(jobs, 'start', AsyncMock()) as start:
			await command_router.outgoing(self.event(out=True, text=commands['mention_keyword']), 2)
		notice.assert_not_awaited()
		start.assert_not_awaited()

	async def test_new_kick_closes_an_open_question(self):
		commands = await models.get_commands()
		with patch('handlers.user.confirmation.supersede', AsyncMock()) as supersede, patch.object(jobs, 'start', AsyncMock()) as start:
			await command_router.outgoing(self.event(out=True, text=commands['kickall_keyword']), 2)
			start.await_args.args[3].close()
		supersede.assert_awaited_once_with(2, 20)

	async def test_missing_command_row_reads_as_none(self):
		await db.execute('DELETE FROM commands')
		self.assertIsNone(await models.get_commands())

	async def test_start_word_names_its_feature_before_sending(self):
		commands = await models.get_commands()
		await models.update_settings(2, reply_status='continuous')
		with patch.object(jobs, 'tag') as tag, patch('handlers.user.start_cmd.process_start_command', AsyncMock()) as start:
			await command_router.prepare_send(self.event(), 2, 'start_keyword', commands, 'x', '  x')
			tag.assert_called_once_with('send', replace=True)
			self.assertEqual(start.await_args.args[3], 'x')
			await models.update_settings(2, reply_status='interaction')
			await command_router.prepare_send(self.event(), 2, 'start_keyword', commands, 'x', 'x')
			tag.assert_called_with('interaction', replace=True)

	async def test_only_an_official_upgrade_moves_records(self):
		def update(action, peer=types.PeerChat(5)):
			return Record(message=Record(action=action, peer_id=peer))
		with patch('handlers.user.mute.migrate_muted_chat', AsyncMock()) as move:
			for item in (update(types.MessageActionChatMigrateTo(None)), update(Record(channel_id=5)), update(None), update(types.MessageActionChatMigrateTo(7), None), Record()):
				await client_events.migration_handler(item, 2)
			move.assert_not_awaited()
			await client_events.migration_handler(update(types.MessageActionChatMigrateTo(7)), 2)
			move.assert_awaited_once_with(2, -5, -1000000000007)


class Policy(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(permissions, restricted=set(), member_restricted=set(), loaded_store=None))

	async def test_store_folder_and_files_are_private(self):
		path = self.root / 'new/deep/members.db'
		with patch.object(config, 'MEMBER_PERMISSIONS', str(path)):
			permissions.store_connect().close()
			marker = path.with_name('members.db.initialized')
			if os.name != 'nt':
				self.assertEqual(path.parent.stat().st_mode & 0o077, 0)
				self.assertEqual(marker.stat().st_mode & 0o177, 0)
			permissions.store_connect().close()
			marker.unlink()
			permissions.store_connect().close()
			if os.name != 'nt':
				self.assertEqual(marker.stat().st_mode & 0o177, 0)

	async def test_damaged_store_is_closed_and_refused(self):
		path = permissions.store_path()
		permissions.store_connect().close()
		for value, answer in (("('1',)", None), ('wrong', ('0',))):
			conn = Mock()
			conn.execute.return_value.fetchone.return_value = answer or ('1',)
			if answer is None:
				conn.execute.side_effect = [Mock(fetchone=lambda: ('1',)), sqlite3.OperationalError(value)]
			with patch.object(permissions.sqlite3, 'connect', return_value=conn) as connect, self.assertRaises(sqlite3.Error):
				permissions.store_connect()
			connect.assert_called_once_with(path.as_uri() + '?mode=rw', uri=True)
			conn.close.assert_called_once_with()

	async def test_loading_refreshes_running_features(self):
		await db.execute("INSERT INTO restricted_features(feature) VALUES ('monitor')")
		self.addCleanup(client_events.refresh_hooks)
		client_events.refresh_hooks()
		self.assertIn('monitor', client_events.member_hooks)
		await permissions.load()
		self.assertEqual(permissions.restricted, {'monitor'})
		self.assertNotIn('monitor', client_events.member_hooks)

	async def test_unknown_individual_feature_is_refused(self):
		with self.assertRaisesRegex(ValueError, 'Unknown feature'):
			await permissions.set_member(2, 'other', True)
		self.assertFalse(permissions.member_restricted)
		self.assertFalse(permissions.store_read())

	async def test_denial_message_and_answer(self):
		permissions.member_restricted.add((2, 'send'))
		with patch.object(ui, 'send_notification', AsyncMock()) as notice:
			self.assertIs(await permissions.require(2, 'send'), False)
		notice.assert_awaited_once_with(2, i18n.text(2, 'permissions.denied', name=i18n.text(2, 'permissions.send')), topic='permission.send', contact=True, group='work')
		self.assertIs(await permissions.require(1, 'send'), True)

	async def test_form_states_map_to_features(self):
		with patch.multiple(ui, user_states={}, user_data={}, touched={}):
			for state, data, feature in (('list_ask_name', {}, 'create_list'), ('list_ask_content', {}, 'create_list'), ('list_ask_content', dict(is_append=True), None),
					('monitor_add', {}, 'monitor'), ('settings_interval', {}, None), (None, {}, None)):
				ui.set_state(2, state, data)
				self.assertEqual(button_features.state_feature(2, state), feature, (state, data))

	async def test_central_range_ban_keeps_the_owner_range(self):
		from handlers.user.delete.commands import forget, range_starts, remember
		for uid in (1, 2, 3):
			remember((uid, 5), 9)
			self.addCleanup(forget, (uid, 5))
		await permissions.set_member(2, 'delete_range', True)
		self.assertEqual({key[0] for key in range_starts}, {1, 3})
		await permissions.toggle('delete_range')
		self.assertEqual({key[0] for key in range_starts}, {1})

	async def test_clearing_counts_only_that_member(self):
		for uid, feature in ((2, 'send'), (2, 'kick'), (3, 'send')):
			await permissions.set_member(uid, feature, True)
		self.assertEqual(await permissions.clear_member(2), 2)
		self.assertEqual(permissions.member_restricted, {(3, 'send')})
		self.assertEqual(permissions.store_read(), {(3, 'send')})


class Reminders(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(ownership_store, users={}, views={}, loaded=None, writable=True))
		self.enterContext(patch.multiple(ownership, tasks={}, wakes={}, CONFIRM_SECONDS=0))
		self.enterContext(patch.multiple(ownership_check, quiet={}))
		self.enterContext(patch.multiple(ownership_notice, no_profile=set(), working=set()))
		self.enterContext(patch.multiple(permissions, restricted=set(), member_restricted=set()))
		self.bot = AsyncMock()
		self.bot.send_message.side_effect = lambda *args, **kwargs: Record(id=self.bot.send_message.await_count)
		self.enterContext(patch.object(sessions, 'bot_client', self.bot))

	async def item(self, number=501, uid=2, **values):
		chat = types.Channel(number, f'chat {number}', types.ChatPhotoEmpty(), None, creator=True, access_hash=number, broadcast=True)
		token = await ownership.add(uid, chat, 9, None, START)
		ownership_store.users[uid]['items'][token].update(values)
		return token

	def stored(self):
		return json.loads(Path(config.TRANSFER_REMINDERS).read_text(encoding='utf-8'))['users']

	async def restart(self):
		"""What a new process sees: only the file."""
		for store in (ownership_store.users, ownership.tasks, ownership.wakes, ownership_store.views):
			store.clear()
		ownership_notice.working.clear()
		ownership_store.loaded = None

	async def test_every_entry_reads_the_file_first(self):
		self.enterContext(patch.object(ownership, 'start'))
		await self.item()
		await self.restart()
		await ownership.resume_members()
		ownership.start.assert_called_once_with(2)
		await self.restart()
		await ownership.resume(2)
		self.assertIn(2, ownership_store.users)
		await self.restart()
		await db.execute('UPDATE users SET is_approved=0 WHERE user_id=2')
		await ownership.suspend(2)
		self.assertTrue(next(iter(self.stored()['2']['items'].values()))['hold'])
		await self.restart()
		self.assertIs(await ownership.forget(2), True)
		self.assertEqual(self.stored(), {})

	async def test_pressed_button_after_restart(self):
		tokens = [await self.item(501), await self.item(502)]
		ownership_store.users[2]['notice'] = 70
		await ownership_store.save()
		await self.restart()
		event = Record(sender_id=2, message_id=66, data=f'transfer_ok_{tokens[0]}'.encode(), answer=AsyncMock())
		with patch.object(ownership.asyncio, 'sleep', AsyncMock()) as pause:
			await ownership.acknowledge(event, self.bot)
			await asyncio.gather(*ownership.confirmations)
			pause.assert_awaited_once_with(0)
		event.answer.assert_awaited_once_with()
		self.assertEqual(list(self.stored()['2']['items']), [tokens[1]])
		self.assertEqual(self.bot.edit_message.await_args.args[:2], (2, 70))
		# زر من إشعار أقدم يُزال وحده، ثم تُزال رسالة التأكيد.
		self.assertEqual(self.bot.delete_messages.await_args_list[0].args, (2, 66))
		self.assertIs(self.bot.send_message.await_args.kwargs.get('silent'), True)

	async def test_file_from_another_place_replaces_old_memory(self):
		ownership_store.users[7] = dict(notice=None, items={})
		ownership_store.views[7] = {}
		await ownership_store.ready()
		self.assertEqual((ownership_store.users, ownership_store.views), ({}, {}))

	async def test_unwritable_store_keeps_memory_and_says_so(self):
		await self.item()
		with patch.object(ownership_store.snapshots, 'atomic', side_effect=OSError), self.assertLogs(level='ERROR'):
			self.assertIs(await ownership_store.save(), False)
			self.assertIs(await ownership.forget(2), False)
		self.assertIn(2, ownership_store.users)
		with patch.object(ownership_store, 'writable', False), patch.object(ownership_store.snapshots, 'atomic') as write:
			self.assertIs(await ownership_store.save(), False)
			write.assert_not_called()
			ownership_store.users.clear()
			self.assertIs(await ownership.forget(2), False)

	async def test_result_of_protection_is_saved_and_wakes_the_task(self):
		token = await self.item()
		with patch.object(ownership, 'start') as start:
			await ownership.settle(2, token, True, False)
			start.assert_called_once_with(2, now=True)
		saved = self.stored()['2']['items'][token]
		self.assertEqual((saved['acted'], saved['complete'], len(token)), (True, False, 16))
		self.assertNotIn(token, ownership_notice.working)

	async def test_pause_tells_a_new_incident_from_a_period(self):
		ownership.wakes[2] = asyncio.Event()
		with patch.object(ownership, 'PERIOD', 0):
			self.assertIs(await ownership.pause(2), False)
		ownership.wakes[2].set()
		self.assertIs(await ownership.pause(2), True)
		self.assertFalse(ownership.wakes[2].is_set())

	async def test_stopping_waits_and_clears_everything_of_that_account(self):
		await models.save_session(2, 'x')
		await models.update_settings(2, block_transfer=1)
		token = await self.item()
		ownership_notice.working.discard(token)
		released = []

		async def pause(uid):
			try:
				await asyncio.Event().wait()
			finally:
				released.append(uid)
		with patch.object(ownership, 'pause', pause):
			ownership.start(2)
			await asyncio.sleep(0)
			task = ownership.tasks[2]
			ownership_notice.no_profile.update((2, 3))
			ownership_store.views.update({2: {}, 3: {}})
			await ownership.halt(2)
			self.assertEqual((released, task.done()), ([2], True))
			self.assertEqual((ownership.tasks, ownership.wakes, ownership_store.views, ownership_notice.no_profile), ({}, {}, {3: {}}, {3}))
			await ownership.halt(2)
			ownership.start(2)
			task = ownership.tasks[2]
			await asyncio.sleep(0)
			await ownership.forget(2)
			self.assertTrue(task.done())
		ownership.tasks[4], ownership.wakes[4] = task, 'wake'
		ownership.finished(4, 'older task')
		self.assertIn(4, ownership.tasks)
		ownership.finished(4, task)
		self.assertEqual((ownership.tasks, ownership.wakes), ({}, {}))

	async def test_eligibility_is_false_not_missing(self):
		permissions.member_restricted.add((2, 'transfer'))
		self.assertIs(await ownership.eligible(2), False)
		permissions.member_restricted.clear()
		jobs.blocked.add(2)
		self.assertIs(await ownership.eligible(2), False)

	async def test_telegram_wait_is_respected_exactly(self):
		clock = Record(monotonic=lambda: clock.now, now=0.0)
		client = AsyncMock(side_effect=[errors.FloodWaitError(None, capture=5), 'ok', 'ok'])
		with patch.object(ownership_check, 'time', clock):
			self.assertIsNone(await ownership_check.ask(2, client, 'x'))
			clock.now = 5.9
			self.assertIsNone(await ownership_check.ask(2, client, 'x'))
			client.assert_awaited_once()
			self.assertEqual(await ownership_check.ask(3, client, 'x'), 'ok')
			clock.now = 6
			self.assertEqual(await ownership_check.ask(2, client, 'x'), 'ok')

	async def test_one_refused_chat_does_not_hide_the_rest(self):
		items = [dict(chat=number, hash=1) for number in (5, 6, 7)]

		async def client(request):
			ids = [item.channel_id for item in request.id]
			if 6 in ids:
				raise errors.ChannelPrivateError(None)
			return Record(chats=[Record(id=number) for number in ids])
		found = await ownership_check.fetch(2, client, items)
		self.assertEqual((set(found), found[6], found[5].id), ({5, 6, 7}, None, 5))
		self.assertEqual(set(await ownership_check.fetch(2, client, items[:2])), {5, 6})
		self.assertEqual(await ownership_check.fetch(2, AsyncMock(side_effect=errors.BadRequestError(None, 'x')), items[:1]), {})
		with self.assertLogs(level='WARNING'):
			self.assertEqual(await ownership_check.fetch(2, AsyncMock(side_effect=OSError), items), {})

	async def test_refusal_proof(self):
		item = dict(chat=5, hash=6)
		for answer, proven in ((errors.ChannelPrivateError(None), True), (errors.UserNotParticipantError(None), True), (errors.BadRequestError(None, 'x'), False), (None, False)):
			client = AsyncMock(side_effect=answer)
			self.assertIs(await ownership_check.excluded(2, client, item), proven)
			request = client.await_args.args[0]
			self.assertIsInstance(request, functions.channels.GetParticipantRequest)
			self.assertEqual((request.channel.channel_id, request.channel.access_hash), (5, 6))

	async def test_checked_state_is_saved_only_when_it_changes(self):
		kept, gone, unknown = await self.item(501, hold=False), await self.item(502), await self.item(503)
		items = dict(ownership_store.users[2]['items'])

		def chat(title):
			return {501: types.Channel(501, title, types.ChatPhotoEmpty(), None, creator=True, username='open')}
		with patch.object(ownership_store, 'save', AsyncMock()) as save:
			await ownership_check.apply_verdicts(2, items, {kept: True, unknown: None}, chat('chat 501'), {9: types.User(9, first_name='Sam', username='former')})
			save.assert_not_awaited()
			self.assertEqual(ownership_store.views[2][kept], dict(link='open', former='former', person='Sam'))
			await ownership_check.apply_verdicts(2, items, {kept: True}, chat('renamed'), {})
			save.assert_awaited_once_with()
			self.assertEqual(ownership_store.users[2]['items'][kept]['name'], 'renamed')
			items[kept]['hold'] = True
			await ownership_check.apply_verdicts(2, items, {kept: True}, chat('renamed'), {})
			self.assertEqual((save.await_count, items[kept]['hold']), (2, False))
			await ownership_check.apply_verdicts(2, items, {gone: False, 'closed': False}, {}, {})
			self.assertEqual((save.await_count, set(ownership_store.users[2]['items'])), (3, {kept, unknown}))

	async def test_texts_and_buttons(self):
		self.assertEqual(ownership_notice.title(dict(name=' a  b ' + 'x' * 200)), 'a b ' + 'x' * 124)
		view = dict(link=None, former=None, person='Sam')
		item = dict(former=9)
		button = ownership_notice.former_button(item, view, 'label', True)
		self.assertEqual((button.type.user_id.user_id, button.type.user_id.access_hash, button.text), (9, 0, 'label'))
		self.assertIsNone(ownership_notice.former_button(item, view, 'label', False))
		self.assertIsNone(ownership_notice.former_button(dict(former=None), view, 'label', True))
		self.assertEqual(ownership_notice.former_button(item, dict(former='name'), 'label', False).type.url, 'https://t.me/name')
		tokens = [await self.item(501, acted=True, complete=True), await self.item(502, acted=False, complete=False)]
		ownership_notice.working.clear()
		ownership_store.views[2] = {tokens[0]: view}
		text, rows = ownership_notice.render(2, profile=False)
		blocks = text.split('\n\n')

		def say(key, **values):
			return i18n.text(2, 'block_transfer.' + key, **values)
		self.assertEqual(blocks[2].split('\n'), ['1. «chat 501»', say('protected_one'), say('yours_one'), say('previous', name='Sam')])
		self.assertEqual(blocks[3].split('\n'), ['2. «chat 502»', say('incomplete'), say('unverified_one')])
		self.assertEqual([row[0].text[:4] for row in rows], ['1 · '] * 2 + ['2 · '] * 2)
		self.assertNotIn(say('previous', name='Sam'), ownership_notice.render(2)[0])
		self.assertEqual([mark[2] for mark in text.marks], ['https://t.me/c/501/1', 'https://t.me/c/502/1'])
		self.assertEqual(ownership_notice.render(2, buttons=False)[0].marks, ())

	async def test_dropped_account_leaves_no_view(self):
		token = await self.item()
		ownership_notice.working.discard(token)
		self.assertIs(await ownership_notice.deliver(2), True)
		await ownership_notice.drop(2)
		self.assertEqual((ownership_store.users, ownership_store.views, self.stored()), ({}, {}, {}))
		self.bot.delete_messages.assert_awaited_once_with(2, 1)
		self.assertIs(await ownership_notice.deliver(2), False)
		with patch.object(sessions, 'bot_client', None):
			self.assertIsNone(await ownership_notice.erase(2, 5))
		await ownership_notice.erase(2, None)
		self.bot.delete_messages.assert_awaited_once()

	async def test_refused_profile_button_is_remembered(self):
		token = await self.item()
		ownership_notice.working.discard(token)
		self.bot.send_message.side_effect = [errors.BadRequestError(None, 'x'), Record(id=5)]
		with self.assertLogs(level='WARNING'):
			await ownership_notice.deliver(2)
		first, second = [call.kwargs for call in self.bot.send_message.await_args_list]
		self.assertEqual((len(first['buttons']), len(second['buttons'])), (3, 2))
		self.assertEqual((len(second['formatting_entities']), second['link_preview'], second['silent']), (1, False, False))
		self.bot.send_message.side_effect = [Record(id=6)]
		await ownership_notice.deliver(2)
		self.assertEqual(self.bot.send_message.await_count, 3)


class Upkeep(Case):
	async def test_process_starts_with_private_files(self):
		# Windows keeps only part of the mask, so the request itself is checked.
		with patch.object(main.os, 'umask') as mask, patch.object(main, 'recovery_mode', side_effect=SystemExit), self.assertRaises(SystemExit):
			await main.main()
		mask.assert_called_once_with(0o077)

	async def test_existing_database_is_not_recovery_mode(self):
		with patch.dict(os.environ, BACKUP_PASSWORD='x'):
			self.assertIs(main.recovery_mode(), False)
			with patch.object(config, 'DB_PATH', str(self.root / 'none')):
				self.assertIs(main.recovery_mode(), True)

	async def test_failed_startup_exit_code(self):
		self.addCleanup(os.umask, os.umask(0o077))
		with patch.object(main.startup, 'initialize', AsyncMock(return_value=None)), self.assertRaises(SystemExit) as stopped:
			await main.main()
		self.assertEqual(stopped.exception.code, 1)

	async def test_shutdown_time_is_divided_in_order(self):
		clock = Record(now=100.0)
		phases, waits = [], []
		late = {asyncio.create_task(asyncio.Event().wait(), name='stubborn')}
		self.addCleanup(lambda: [task.cancel() for task in late])

		async def phase(name, work, deadline):
			work.close() if asyncio.iscoroutine(work) else None
			phases.append((name, round(deadline - 100, 3)))

		async def wait(tasks, timeout):
			waits.append(round(timeout, 3))
			return set(), set(tasks)
		loop = Record(time=lambda: clock.now)
		drain = AsyncMock(return_value=late)
		fake = Record(get_running_loop=lambda: loop, wait=wait, gather=AsyncMock())

		async def nothing():
			pass
		with patch.object(main, 'phase', phase), patch.object(main, 'drain', drain), patch.object(main, 'asyncio', fake), patch.object(main, 'cleanup_sessions', nothing), \
				patch.object(main.db, 'close_pool', nothing), self.assertLogs(level='ERROR') as log:
			await main.shutdown(Record(disconnect=nothing), [], grace=15, budget=10)
			self.assertEqual([round(value - offset, 3) for value, offset in zip(drain.await_args.args[2:], (0, 100), strict=True)], [2, 3])
			clock.now = 120.0
			await main.shutdown(Record(disconnect=nothing), [], grace=1, budget=100)
			self.assertEqual(drain.await_args.args[2], 1)
		self.assertEqual(phases[:3], [('sessions', 7), ('notices', 7.5), ('disconnect', 8)])
		self.assertEqual(waits, [9, 2, 90, 2])
		self.assertIn('stubborn', log.output[0])

	async def test_shutdown_never_waits_a_negative_time(self):
		moments = iter([0.0] + [500.0] * 5)
		waits = []

		async def wait(tasks, timeout):
			waits.append(timeout)
			return set(tasks), set()
		fake = Record(get_running_loop=lambda: Record(time=lambda: next(moments)), wait=wait, gather=AsyncMock())

		async def nothing(*args):
			for item in args:
				item.close() if asyncio.iscoroutine(item) else None
		with patch.object(main, 'phase', nothing), patch.object(main, 'drain', AsyncMock(return_value={'late'})), patch.object(main, 'asyncio', fake), \
				patch.object(main, 'cleanup_sessions', nothing), patch.object(main.db, 'close_pool', nothing):
			await main.shutdown(Record(disconnect=nothing), [], budget=1)
		self.assertEqual(waits, [0, 0])
		fake.gather.assert_awaited_once_with('late', return_exceptions=True)

	async def test_failed_job_is_collected_during_drain(self):
		async def fail():
			raise OSError
		job = asyncio.create_task(fail())
		await asyncio.sleep(0)
		handler = Mock()
		asyncio.get_running_loop().set_exception_handler(handler)
		self.assertEqual(await main.drain(Record(active={}), [job], 0, 0), set())
		del job
		import gc
		gc.collect()
		handler.assert_not_called()

	async def test_measurements(self):
		with patch.object(health.psutil, 'Process', return_value=Record(memory_info=lambda: Record(rss=int(1048576 * 512.34)))):
			self.assertEqual(health.memory_mb(), 512.3)
		with patch.object(health.psutil, 'Process', return_value=Record(memory_info=lambda: Record(rss=786432))):
			self.assertEqual(health.memory_mb(), .8)
		clock = Record(monotonic=lambda: 100.0, process_time=lambda: 7.0001234)
		with patch.object(health, 'time', clock), patch.multiple(health, previous=(100.0, 7.0), started=40.0):
			self.assertEqual(health.measure()[:2], (60, 12.3))
			self.assertEqual(health.previous, (100.0, 7.0001234))
		with patch.object(health, 'time', Record(time=lambda: 1000.0)), patch.object(health, 'faults', {2: (940.0, 'x')}):
			self.assertEqual(health.last_fault(2), 'x · 1m')
		with patch.object(sessions, 'stopped', dict.fromkeys(range(10, 17), 'why')), patch.object(health, 'faults', {}):
			disconnected, stopped = health.session_status(1)
			self.assertEqual((disconnected, stopped.count(',')), ('-', 4))
			self.assertTrue(stopped.startswith('12 · why'))

	async def test_presence_interval_and_disconnected_account(self):
		waits = []

		async def pause(seconds):
			waits.append(seconds)
			raise asyncio.CancelledError
		client = AsyncMock()
		client.is_connected = Mock(return_value=False)
		with patch.object(keep_online, 'asyncio', Record(sleep=pause, CancelledError=asyncio.CancelledError, current_task=asyncio.current_task)), \
				patch.object(sessions, 'clients', {2: client}):
			await asyncio.gather(keep_online._keep_online_loop(2), return_exceptions=True)
			client.assert_not_awaited()
			client.is_connected.return_value = True
			flood = errors.FloodWaitError(None, capture=5)
			interval = config.KEEP_ONLINE_INTERVAL_MINUTES * 60
			for seconds in (None, 5, interval + 7):
				flood.seconds = seconds
				client.side_effect = flood
				with self.assertLogs(level='WARNING'):
					await asyncio.gather(keep_online._keep_online_loop(2), return_exceptions=True)
		self.assertEqual(waits, [interval, interval, interval, interval + 7 + keep_online.MARGIN])

	def test_word_edges(self):
		self.assertIsNone(keywords.parse_count_arg('other', 'delete'))
		self.assertIsNone(keywords.parse_count_arg(' 5', ''))
		self.assertEqual(keywords.find_symbol('http://a/b c/d', '/'), 12)
		base = dict(start_keyword='go', prefix_symbol='-', suffix_symbol='/')
		self.assertEqual(keywords.conflicts(base | dict(mute_keyword='go-1')), {'go', 'go-1'})

	def test_link_client_never_retries_or_sleeps(self):
		with patch.object(linking, 'TelegramClient') as client, patch.object(linking, 'StringSession', return_value='memory'):
			linking.make_client()
		client.assert_called_once_with('memory', config.API_ID, config.API_HASH, device_model='Bunny', connection_retries=1, request_retries=1, flood_sleep_threshold=0)

	async def test_notice_close_survives_failures(self):
		async def fail():
			raise OSError
		task = asyncio.create_task(fail())
		with patch.object(list_notices, 'pending', {task}):
			await list_notices.close()
		self.assertTrue(task.done())

	def test_media_without_key_is_not_cached(self):
		photo = types.Photo(1, 2, b'r', None, [], 1)
		message = Record(media=types.MessageMediaPhoto(photo=photo))
		with patch.object(media_cache, '_entries', media_cache.OrderedDict() if hasattr(media_cache, 'OrderedDict') else {}), patch.object(media_cache, '_size', 0):
			media_cache.remember(None, message)
			media_cache.remember(('c', b'k'), Record(media='text'))
			self.assertFalse(media_cache._entries)

	async def test_oldest_complete_backup_goes_when_a_newer_complete_one_exists(self):
		backups.directory().mkdir()
		data = dict(entries=[dict(id=number, doc=number, partial=number > 2) for number in range(1, 6)], next=0)
		await backups.rotate(AsyncMock(get_messages=AsyncMock(return_value=None)), 'c', data)
		self.assertEqual([item['id'] for item in data['entries']], [2, 3, 4, 5])

	async def test_backup_retention_and_schedule_details(self):
		entries = [dict(id=number, doc=number, partial=number > 1) for number in range(1, 6)]
		backups.directory().mkdir()
		gone = AsyncMock(get_messages=AsyncMock(return_value=None))
		data = dict(entries=entries, next=0)
		await backups.rotate(gone, 'c', data)
		# النسخة الكاملة الوحيدة تبقى ولو كانت الأقدم.
		self.assertEqual([item['id'] for item in data['entries']], [1, 3, 4, 5])
		data['entries'] = [dict(id=9)]
		with patch.object(backups, 'critical', AsyncMock()) as alert, patch.object(backups, 'store') as store:
			await backups.notify_partial(data)
			alert.assert_not_awaited()
			store.assert_not_called()
		waits = []

		async def pause(seconds):
			waits.append(seconds)
			if len(waits) == 8:
				raise asyncio.CancelledError
		state = Mock(side_effect=[OSError, {}, OSError, OSError, OSError])
		with patch.object(backups, 'asyncio', Record(sleep=pause)), patch.object(backups, 'state', state), patch.object(backups, 'critical', AsyncMock()) as alert, \
				self.assertLogs(level='WARNING'), self.assertRaises(asyncio.CancelledError):
			await backups.scheduler(Record(closing=False))
		self.assertEqual(waits, [30, 300, 30, 30, 300, 30, 300, 30])
		self.assertEqual(alert.await_args_list[0].args, ('owner.backup_fault', None))
		self.assertEqual(alert.await_count, 2)

	async def test_scheduled_backup_ignores_a_bot_without_state(self):
		with self.assertRaisesRegex(RuntimeError, 'Closing'):
			await backups.save(Record(closing=True))
		backups.directory().mkdir()
		backups.store(dict(entries=[dict(partial=True)], next=0))
		for bot in (Record(), Record(closing=False)):
			with patch.object(backups, 'target', AsyncMock()), patch.object(backups, 'upload', AsyncMock()), patch.object(backups, 'notify_partial', AsyncMock()), \
					patch.object(backups, 'rotate', AsyncMock()):
				self.assertIs(await backups.save(bot), True)

	async def test_alert_first_sent_at_the_start_of_the_clock(self):
		with patch.multiple(alerts, next_alert={}, affected_accounts={}, messages={}, time=Record(monotonic=lambda: 0.0)), \
				patch.object(alerts, 'send_notification', AsyncMock(return_value=None)) as send:
			await alerts.critical('owner.outage', None)
		send.assert_awaited_once()

	async def test_real_database_answers_from_its_indexes(self):
		"""test_query_plans builds its own indexes. This one asks the database that the bot creates."""
		for query, index in (('SELECT * FROM lists WHERE user_id = ? AND is_ready = 0', 'lists_owner'),
				('SELECT id FROM monitored_users WHERE db_user_id = ? AND target_id = 5', 'unique_monitor'),
				('SELECT id FROM muted_users WHERE db_user_id = ? AND chat_id = 5 AND target_user_id = 6', 'unique_mute')):
			plan = await db.fetchall('EXPLAIN QUERY PLAN ' + query, (3,))
			self.assertIn(index, ' '.join(row[3] for row in plan))
