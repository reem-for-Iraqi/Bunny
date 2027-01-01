"""البندان 197 و198: إشعار واحد لكل عملية، وحذف القديم بالجلسة عند تجاوز حد البوت."""
import asyncio
import json
import os
import time
from datetime import UTC, datetime
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, Mock, patch

import config
from database import models
from handlers.user import monitor_notices
from managers import command_check, notices, recovery
from managers import session_manager as sessions
from tests.support import Case
from utils import localization as i18n
from utils import ui


class Bot:
	"""محادثة خاصة وهمية: يبقى فيها ما لم يُحذف فقط."""
	def __init__(self):
		self.shown = {}
		self.fail = None
		self.last = 100

	async def send_message(self, uid, text, **options):
		self.last += 1
		message = Row(id=self.last, message=text, date=datetime.now(UTC))
		self.shown[message.id] = text
		return message

	async def delete_messages(self, uid, ids):
		if self.fail:
			raise self.fail
		for mid in ids:
			self.shown.pop(mid, None)

	async def get_me(self):
		return Row(username='bunny_bot')

	@property
	def texts(self):
		return list(self.shown.values())


class Setup(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.bot = Bot()
		self.enterContext(patch.object(sessions, 'bot_client', self.bot))
		self.enterContext(patch.object(sessions, 'clients', {}))

	async def send(self, text, group='delete', uid=2, **options):
		return await ui.send_notification(uid, text, group=group, **options)


class Replacing(Setup):
	async def test_new_notice_replaces_only_its_own_operation_and_account(self):
		await self.send('a')
		await self.send('kick', 'kick')
		await self.send('other', uid=3)
		await self.send('free', None)
		await self.send('b')
		self.assertEqual(self.bot.texts, ['kick', 'other', 'free', 'b'])

	async def test_redo_notice_waits_for_its_own_chat(self):
		rows = [['button']]
		await self.send('first')
		await self.send('redo 7', chat_id=7, rows=rows)
		self.assertEqual(self.bot.texts, ['redo 7'])
		await self.send('redo 8', chat_id=8, rows=rows)
		await self.send('done 9', chat_id=9)
		await self.send('hint')
		self.assertEqual(self.bot.texts, ['redo 7', 'redo 8', 'hint'])
		await self.send('done 7', chat_id=7)
		self.assertEqual(self.bot.texts, ['redo 8', 'done 7'])
		await self.send('redo 8 again', chat_id=8, rows=rows)
		self.assertEqual(self.bot.texts, ['redo 8 again'])

	async def test_failed_send_keeps_the_old_notice(self):
		await self.send('a')
		with patch.object(self.bot, 'send_message', AsyncMock(side_effect=OSError)), self.assertLogs(level='ERROR'):
			await self.send('b')
		self.assertEqual(self.bot.texts, ['a'])
		await self.send('c')
		self.assertEqual(self.bot.texts, ['c'])

	async def test_failed_delete_is_contained(self):
		await self.send('a')
		self.bot.fail = OSError()
		with self.assertLogs(level='WARNING'):
			self.assertIsNotNone(await self.send('b'))

	async def test_edited_message_is_not_deleted_by_itself(self):
		message = await self.send('question', 'kick')
		await notices.replace(self.bot, 2, 'kick', message, 'question', 7)
		self.assertEqual(self.bot.texts, ['question'])
		notices.retitle(2, message.id, 'result')
		notices.retitle(2, 1, 'other')
		self.assertEqual(notices.entries[2]['kick']['mark'], notices.mark('result'))

	async def test_closed_notice_is_forgotten(self):
		from handlers.common import start
		message = await self.send('a')
		await start.close_notif_handler(Row(sender_id=2, message_id=message.id, delete=AsyncMock()), None)
		self.assertEqual(notices.entries[2], {})
		notices.forget(2, 5)
		notices.forget(9, 5)

	async def test_memory_is_bounded(self):
		for number in range(notices.LIMIT + 2):
			await notices.replace(self.bot, 2, f'monitor:{number}', Row(id=number + 1), 'x')
		self.assertEqual(len(notices.entries[2]), notices.LIMIT)
		self.assertNotIn('monitor:1', notices.entries[2])


class OldNotices(Setup):
	def session(self, *rows, connected=True):
		client = Mock(is_connected=Mock(return_value=connected), delete_messages=AsyncMock())

		async def history(peer, offset_date, limit):
			self.request = peer, offset_date, limit
			for row in rows:
				yield row
		client.iter_messages = history
		sessions.clients[2] = client
		return client

	def row(self, mid, at, text, out=False):
		return Row(id=mid, date=datetime.fromtimestamp(at, UTC), message=text, out=out)

	async def test_session_deletes_only_an_exact_match(self):
		at = int(time.time()) - notices.BOT_LIMIT - 10
		item = dict(id=5, at=at, mark=notices.mark('النص'))
		client = self.session(self.row(80, at, 'غيره'), self.row(81, at, 'النص', True), self.row(82, at, ' النص '), self.row(83, at, 'النص'))
		await notices.remove(self.bot, 2, item)
		client.delete_messages.assert_awaited_once_with('bunny_bot', [82])
		self.assertEqual(self.request, ('bunny_bot', at + 1, 20))
		for rows in ((), (self.row(80, at - 1, 'النص'), self.row(81, at, 'النص')), (self.row(80, at, None),)):
			client = self.session(*rows)
			await notices.remove(self.bot, 2, item)
			client.delete_messages.assert_not_awaited()

	async def test_offline_or_missing_session_leaves_it(self):
		item = dict(id=5, at=0, mark='x')
		client = self.session(self.row(80, 0, 'x'), connected=False)
		with self.assertNoLogs(level='WARNING'):
			await notices.remove(self.bot, 2, item)
			client.delete_messages.assert_not_awaited()
			sessions.clients.clear()
			await notices.remove(self.bot, 2, item)

	async def test_age_decides_who_deletes(self):
		now = time.time()
		for age, by_bot in ((notices.BOT_LIMIT - 1, True), (notices.BOT_LIMIT, False)):
			with patch.object(notices, 'time', Row(time=lambda: now)), patch.object(notices, 'remove_by_session', AsyncMock()) as session, patch.object(self.bot, 'delete_messages', AsyncMock()) as bot:
				await notices.remove(self.bot, 2, dict(id=5, at=now - age, mark='x'))
			self.assertEqual((bot.await_count, session.await_count), (int(by_bot), int(not by_bot)))


class Saved(Setup):
	async def test_state_survives_a_restart_without_the_text(self):
		await self.send('سر العضو')
		await notices.close()
		raw = notices.store_path().read_text(encoding='utf-8')
		self.assertNotIn('سر', raw)
		self.assertNotIn('\\u', raw)
		saved = dict(notices.entries)
		await notices.load()
		self.assertEqual(notices.entries, saved)
		await self.send('b')
		self.assertEqual(self.bot.texts, ['b'])

	async def test_close_writes_are_joined(self):
		with patch.object(notices, 'SAVE_DELAY', 0), patch.object(notices, 'write') as write:
			for number in range(3):
				await self.send(str(number))
			await self.reach(lambda: write.call_count)
			await self.reach(lambda: notices.state['writer'] is None)
			self.assertEqual(len(json.loads(write.call_args.args[0])), 1)
		with patch.object(notices, 'save', AsyncMock()) as save:
			await notices.close()
			save.assert_not_awaited()

	async def test_every_change_is_saved_and_nothing_else(self):
		message = await self.send('a')
		with patch.object(notices, 'changed') as changed:
			for work, expected in ((lambda: notices.retitle(2, message.id, 'b'), 1), (lambda: notices.retitle(2, 1, 'b'), 1),
					(lambda: notices.forget(2, message.id), 2), (lambda: notices.forget(2, message.id), 2), (lambda: notices.drop(2), 3), (lambda: notices.drop(2), 3)):
				work()
				self.assertEqual(changed.call_count, expected)

	async def test_writing_waits_then_finishes_with_the_bot(self):
		with patch.object(notices, 'SAVE_DELAY', 60), patch.object(notices, 'write') as write:
			await self.send('a')
			writer = notices.state['writer']
			await asyncio.sleep(.05)
			write.assert_not_called()
			await notices.close()
			write.assert_called_once()
			self.assertTrue(writer.done())

	async def test_first_write_makes_a_private_folder(self):
		with patch.object(config, 'NOTICES', str(self.root / 'new' / 'deep' / 'notices.json')):
			for raw in ('{}', '{"2": {}}'):
				notices.write(raw)
				self.assertEqual(notices.store_path().read_text(encoding='utf-8'), raw)
			if os.name != 'nt':
				self.assertEqual(notices.store_path().parent.stat().st_mode & 0o777, 0o700)

	async def test_loading_replaces_what_was_in_memory(self):
		notices.entries[9] = {}
		await notices.load()
		self.assertEqual(notices.entries, {})
		self.assertEqual(len(notices.mark('x')), 24)

	async def test_damaged_or_unwritable_state_does_not_stop_the_bot(self):
		for raw in ('{', '[]', '{"2": {"delete": {"id": 1}}}', '{"x": {}}', '{"2": 5}'):
			notices.store_path().write_text(raw, encoding='utf-8')
			with self.assertLogs(level='WARNING'):
				await notices.load()
			self.assertEqual(notices.entries, {})
		notices.store_path().unlink()
		await notices.load()
		with patch.object(notices, 'write', side_effect=OSError), self.assertLogs(level='WARNING'):
			await notices.save()

	async def test_purge_erases_the_account_only(self):
		await self.send('a')
		await self.send('b', uid=3)
		notices.drop(2)
		notices.drop(2)
		self.assertEqual(set(notices.entries), {3})


class Monitoring(Setup):
	async def test_closing_a_notice_forgets_it(self):
		message = await self.send('a', 'monitor:1:2')
		event = Row(sender_id=2, message_id=message.id, delete=AsyncMock())
		await monitor_notices.delete_notification(event, None)
		self.assertEqual(notices.entries[2], {})
		event.delete.assert_awaited_once_with()

	async def test_memory_keeps_the_most_recent(self):
		store = {}
		for number in range(4096):
			monitor_notices.note(store, number, number)
		self.assertEqual(len(store), 4096)
		monitor_notices.note(store, 0, 'again')
		monitor_notices.note(store, 'new', 1)
		self.assertEqual((len(store), 1 in store, store[0]), (4096, False, 'again'))

	async def test_only_fast_messages_wait(self):
		key = 2, 7, 50
		with patch.object(monitor_notices, 'NOTICE_GAP', 5), patch.object(monitor_notices, 'time', Row(monotonic=lambda: 100)), \
				patch.object(monitor_notices.asyncio, 'sleep', AsyncMock()) as sleep:
			self.assertTrue(await monitor_notices.hold(key, object()))
			monitor_notices.last_sent[key] = 95
			self.assertTrue(await monitor_notices.hold(key, object()))
			sleep.assert_not_awaited()
			monitor_notices.last_sent[key] = 98
			self.assertTrue(await monitor_notices.hold(key, object()))
			sleep.assert_awaited_once_with(3)


class Conflicts(Case):
	async def test_owner_gets_one_notice_with_every_name(self):
		with patch.object(command_check, 'send_notification', AsyncMock()) as sent:
			await command_check.report()
			sent.assert_not_awaited()
			await models.update_commands(mute_keyword='same', unmute_keyword='same', repeat_keyword='')
			await command_check.report()
			sent.assert_awaited_once_with(1, i18n.text(1, 'owner.command_conflict', commands='«-»، «same»'), urgent=True, group='commands')
			sent.reset_mock()
			with patch.object(config, 'OWNER_ID', 0):
				await command_check.report()
			sent.assert_not_awaited()

	async def test_restore_checks_again_only_when_committed(self):
		for committed, expected in ((True, 1), (False, 0)):
			with patch.object(recovery, 'load_state', AsyncMock()), patch.object(recovery, 'resume', AsyncMock()), \
					patch.object(recovery.db, 'archive_job', AsyncMock(return_value='none')), patch.object(command_check, 'report', AsyncMock()) as report:
				await recovery.reopen(committed)
			self.assertEqual(report.await_count, expected)


class References(Case):
	async def test_background_work_is_held_until_done(self):
		from handlers.owner import restore_screen
		from handlers.user import client_events
		with patch.object(recovery, 'load_state', AsyncMock(side_effect=OSError)), patch.object(recovery.db, 'archive_job', AsyncMock(return_value='none')), \
				patch.object(sessions, 'bot_client', Row(disconnect=AsyncMock())):
			with self.assertRaises(OSError):
				await recovery.reopen(False)
			self.assertEqual(len(recovery.restarting), 1)
			await asyncio.gather(*recovery.restarting)
		with patch.object(client_events, 'ALBUM_DELAY', 0):
			await client_events.buffer_album(Row(chat_id=7), 2, 5)
			self.assertEqual(len(client_events.flushing), 1)
			with patch.object(client_events, 'route_message', AsyncMock()):
				client_events.albums.clear()
				await asyncio.gather(*client_events.flushing)
		await asyncio.sleep(0)
		self.assertEqual((recovery.restarting, client_events.flushing, restore_screen.closing), (set(), set(), set()))
