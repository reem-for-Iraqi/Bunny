"""Guard changes of identity, membership and authorization in offline flows."""

from datetime import timedelta
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, patch

from telethon import Button, errors, events, types

from database import db, models
from handlers.user import auth, previous_owner
from handlers.user import transfer_checks as checks
from handlers.user import transfer_delete as decision
from handlers.user.report import REPORT_LINKS, REPORT_REASON, flow, targets, task
from managers import linking
from managers import session_manager as sessions
from tests.support import Case
from tests.test_events import notice
from tests.test_report_group import message
from tests.test_transfer_delete import Client
from utils import localization as lang
from utils import ui


class Ownership(Case):
	def test_ambiguous_notices_do_not_trigger_action(self):
		for title in ('⚠ تم نقل قناة: تجربة', '⚠ Channel Transferred to You:'):
			self.assertIsNone(checks.classify(notice(title)))
		for buttons in (
			[],
			[Button.url('help', 'https://example.org')],
			[Button.inline('a', b'a'), Button.inline('b', b'b')],
		):
			msg = notice()
			msg.reply_markup.rows[0].buttons = buttons
			self.assertIsNone(checks.classify(msg))
		msg = notice()
		msg.get_entities_text = lambda: [
			(types.MessageEntityBold(0, 1), 'text'),
			(types.MessageEntityUrl(0, 1), 'https://example.org'),
		]
		self.assertIsNone(checks.classify(msg))
		msg = notice()
		msg.reply_markup = None
		self.assertIsNone(checks.classify(msg))
		msg = notice()
		msg.message += '\n❌ Transfer rejected'
		self.assertIsNone(checks.classify(msg))
		msg.reply_markup = None
		self.assertIsNone(checks.classify(msg)[2])

	async def test_only_one_matching_owned_channel(self):
		msg = notice()
		c = Client(msg)
		name = c.chat.title
		self.assertFalse(decision.matches(types.User(7), 'channel', name, set()))
		self.assertFalse(decision.matches(c.chat, 'group', name, set()))
		self.assertFalse(decision.matches(c.chat, 'channel', 'other', set()))
		for field in ('left', 'min', 'creator'):
			with patch.object(c.chat, field, field != 'creator'):
				self.assertEqual(await decision.candidates(c, msg, 'channel', name), [])
		c.chat.broadcast = False
		self.assertEqual(await decision.candidates(c, msg, 'group', name), [])
		c.chat.broadcast = True
		mention = types.MessageEntityMention(0, 5)
		msg.get_entities_text = lambda: [(mention, '@one'), (mention, '@two')]
		self.assertEqual(await decision.candidates(c, msg, 'channel', name), [])
		msg.get_entities_text = lambda: [(mention, '@one')]
		self.assertEqual(await decision.candidates(c, msg, 'channel', name), [])
		c.chat.username = 'ONE'
		self.assertEqual(await decision.candidates(c, msg, 'channel', name), [c.chat])
		self.assertEqual(c.calls, [])

	async def test_admin_log_must_match_owner_and_time(self):
		msg = notice()
		for offset in (-30, 30):
			c = Client(msg)
			c.log.date += timedelta(seconds=offset)
			self.assertIsNone(await decision.identify(c, c.chat, 2, msg.date))
		c = Client(msg)
		c.log.action = None
		self.assertIsNone(await decision.identify(c, c.chat, 2, msg.date))
		c = Client(msg)
		c.log.action.prev_participant.user_id = 7
		self.assertIsNone(await decision.identify(c, c.chat, 2, msg.date))
		c = Client(msg)
		c.former.date += timedelta(seconds=4)
		c.former.action.new_participant.user_id = 9
		self.assertIsNone(await decision.identify(c, c.chat, 2, msg.date))

	async def test_notice_changed_during_confirmation(self):
		msg = notice()
		c = Client(msg)
		match = checks.classify(msg)
		await models.update_settings(2, block_transfer=1)
		for attr, value in [('out', True), ('sender_id', 123), ('id', 11), ('message', 'changed')]:
			current = notice()
			current.date = msg.date
			setattr(current, attr, value)
			c.msg = current
			self.assertFalse(await decision.confirm_transfer(c, None, msg, 2, match, c.chat, None))
		current = notice()
		current.date = msg.date
		current.message += '\n❌ Transfer rejected'
		current.reply_markup = None
		c.msg = current
		self.assertTrue(await decision.confirm_transfer(c, None, msg, 2, match, c.chat, None))
		self.assertFalse(c.calls)
		msg.date -= timedelta(minutes=3)
		self.assertFalse(await decision.resolve_transfer(c, None, msg, 2, match))
		self.assertIsNone(await previous_owner.lookup(c, msg, 2, match))

	async def test_count_never_exceeds_three_attempts_in_total(self):
		# 117–118: ثلاث قراءات للعملية كلها بما فيها التأكيد، ثم الاحتواء دون حذف.
		msg = notice()
		c = Client(msg)
		await models.update_settings(2, block_transfer=1)
		calls = []

		async def unknown(chat, limit=None, filter=None):
			if limit != 0:
				return []
			calls.append(limit)
			return Row(total=5) if len(calls) == 1 else Row()

		c.get_participants = unknown
		match = checks.classify(msg)
		with patch.object(decision.asyncio, 'sleep', AsyncMock()):
			self.assertEqual(await decision.resolve_transfer(c, None, msg, 2, match), decision.CONTAINED)
		self.assertEqual(len(calls), 3)
		self.assertNotIn('DeleteChannelRequest', [type(call).__name__ for call in c.calls])

	async def test_contact_fallback_and_opt_out(self):
		c = AsyncMock()
		bot = AsyncMock()
		for flag in ('deleted', 'bot'):
			user = types.User(9, **{flag: True})
			text, button = await previous_owner.contact(c, 9, user, 2)
			self.assertIsNone(button)
			self.assertEqual(text, '')
		c.get_entity.side_effect = OSError
		text, button = await previous_owner.contact(c, 9, None, 2)
		self.assertEqual(text, '')
		self.assertIsNotNone(button)
		await models.update_settings(2, block_transfer=0)
		await previous_owner.notify(bot, c, 2, ('channel', 'x', b''), (None, (9, None)))
		bot.send_message.assert_not_awaited()
		await models.update_settings(2, block_transfer=1)
		bot.send_message.side_effect = OSError
		with self.assertLogs(level='WARNING'):
			await previous_owner.notify(bot, c, 2, ('channel', 'x', b''), (None, (9, None)))


class PrivateForms(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(ui, user_states={}, user_data={}, touched={}, last_messages={}))
		self.enterContext(patch.object(linking, 'attempts', {}))
		self.enterContext(patch.object(sessions, 'clients', {}))
		self.bot = AsyncMock()
		self.bot.send_message.return_value = Row(id=33)
		self.bot.edit_message.return_value = Row(id=33)

	async def test_expired_input_after_disconnect(self):
		event = message('expired')
		event.delete.side_effect = OSError
		ui.set_state(2, 'auth_code')
		with self.assertRaises(events.StopPropagation), self.assertLogs(level='WARNING'):
			await auth.auth_input(event, self.bot)
		self.assertIsNone(ui.get_state(2))
		self.assertEqual(self.bot.send_message.await_args.args[1], lang.text(2, 'auth.timed_out'))
		await auth.send_code(event, self.bot, '?')
		self.assertEqual(self.bot.edit_message.await_args.args[2], lang.text(2, 'errors.auth_code_invalid'))
		await auth.send_password(event, self.bot, '')
		self.assertEqual(self.bot.edit_message.await_args.args[2], lang.text(2, 'auth.ask_two_step'))
		self.assertIsNone(await models.get_session(2))

	async def test_revocation_during_link_never_stores_session(self):
		await db.execute('UPDATE users SET is_paused=1 WHERE user_id=2')
		client = AsyncMock()
		client.get_me.return_value = Row(id=2, bot=False)
		for problem in (None, OSError()):
			client.log_out.side_effect = problem
			client.log_out.return_value = True
			await auth.complete(message(), self.bot, {'client': client})
			self.assertIsNone(await models.get_session(2))
		self.assertEqual(client.log_out.await_count, 2)
		self.assertEqual(self.bot.edit_message.await_args.args[2], lang.text(2, 'start.unconfirmed'))

	async def test_logout_error_not_announced_as_success(self):
		with (
			patch.object(sessions, 'logout_client', side_effect=OSError),
			patch.object(auth, 'send_notification') as notify,
		):
			await auth.logout_handler(message(), self.bot)
		notify.assert_awaited_once_with(2, lang.text(2, 'start.unconfirmed'), urgent=True, group='account')

	async def test_report_input_empty_invalid_or_offline(self):
		for link in ['https://t.me/c/0/12', 'https://t.me/test/0', 'https://t.me/test/2147483648']:
			self.assertIsNone(targets.parse_link(link))
		self.assertTrue(flow.preview(list('abcdefghijk')).endswith('…'))
		event = message(' ')
		event.delete.side_effect = OSError
		await flow.handle_links_input(event, self.bot)
		event.delete.assert_not_awaited()
		ui.set_state(2, REPORT_LINKS, {'links': []})
		with self.assertRaises(events.StopPropagation):
			await flow.handle_links_input(event, self.bot)
		self.assertEqual(self.bot.send_message.await_args.args[1], lang.text(2, 'report.ask_links'))
		with self.assertRaises(events.StopPropagation):
			await flow.handle_links_input(message('https://t.me/example/4'), self.bot)
		self.assertIsNone(ui.get_state(2))
		self.assertEqual(self.bot.edit_message.await_args.args[2], lang.text(2, 'report.no_session'))

	async def test_report_reason_disconnect_and_stale_ui(self):
		key = 'a' * 12
		ui.set_state(2, REPORT_REASON, dict(token=key, options=[b'fixture']))
		e = message(data=f'report_opt_{key}_0'.encode())
		await flow.choose(e, self.bot)
		self.assertEqual(self.bot.send_message.await_args.args[1], lang.text(2, 'report.no_session'))
		await flow.advance_report(e, self.bot, {}, None)
		self.assertEqual(self.bot.edit_message.await_args.args[2], lang.text(2, 'report.unknown'))
		with (
			patch.object(flow, 'send_or_edit', return_value=None),
			patch.object(flow.process_manager, 'start') as start,
		):
			await flow.launch(e, self.bot, dict(ids=[4]))
			start.assert_not_awaited()

	async def test_task_lost_session_and_rejected_request(self):
		data = dict(ids=[5])
		await task.run_report_task(self.bot, 2, data, 33)
		self.assertIn(lang.text(2, 'report.no_session'), self.bot.edit_message.await_args.args[2])
		with patch.object(task, 'rounds', side_effect=errors.BadRequestError(None, 'denied')):
			await task.run_report_task(self.bot, 2, data, 33)
		self.assertIn(lang.text(2, 'report.rejected'), self.bot.edit_message.await_args.args[2])
		self.bot.edit_message.side_effect = OSError
		with self.assertLogs(level='WARNING'):
			await task.edit(self.bot, 2, 33, 'offline', [])
