"""البنود 182 و183 و185: سؤال الحذف داخل المحادثة وحدوده، وسبب فشل الكتم."""
import asyncio
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, Mock, patch

from telethon import errors, events

from database import models
from handlers.user import confirmation, mute_cmd, redo
from handlers.user.delete import scan, scopes
from handlers.user.delete import tasks as deletion
from managers import access, command_router, limits, permissions, session_manager
from managers import process_manager as jobs
from tests.support import Case
from tests.test_chat_actions import CHAT, ME, OTHER, Actions, Chat, message
from utils import localization as i18n

QUESTION = deletion.confirmed


def data(button):
	return button.type.data


class Inline:
	"""البوت والحساب معًا: الاستعلام المضمّن يمر على المعالج الحقيقي."""
	def __init__(self, chat):
		self.chat = chat
		self.shown = []
		self.removed = []
		self.fail = None
		chat.inline_query = self.inline_query
		original = chat.delete_messages

		async def delete(where, ids):
			if ids == [900]:
				self.removed.append(900)
			else:
				await original(where, ids)
		chat.delete_messages = delete

	async def get_me(self):
		return Row(username='bunny_bot')

	async def inline_query(self, name, text):
		if self.fail:
			raise self.fail
		assert name == 'bunny_bot'
		event = Row(text=text, sender_id=ME, answer=AsyncMock(), builder=Row(article=self.article))
		await confirmation.offer(event)
		return [Row(click=self.click)] if event.answer.await_args.args[0] else []

	async def article(self, **values):
		self.pending = values
		return values

	async def click(self, chat, **options):
		self.shown.append((self.pending['text'], self.pending['buttons'], options))
		return Row(id=900)


class Deletion(Actions):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.object(deletion, 'confirmed', QUESTION))
		self.enterContext(patch.object(confirmation, 'pending', {}))

	def connect(self, chat):
		bot = Inline(chat)
		self.enterContext(patch.object(session_manager, 'bot_client', bot))
		original = chat.get_messages

		async def get_messages(where, ids=None, limit=None, **options):
			return Row(total=len(chat.rows)) if limit == 0 else await original(where, ids=ids, **options)
		chat.get_messages = get_messages
		return bot

	async def answer(self, bot, choice, uid=ME):
		await self.reach(lambda: bot.shown)
		event = Row(sender_id=uid, data=data(bot.shown[-1][1][0][choice]), answer=AsyncMock())
		await confirmation.press(event)
		return event.answer.await_args

	async def ask(self, chat, text, choice=0, **options):
		bot = self.connect(chat)
		task = asyncio.create_task(self.command(chat, text, **options))
		await self.answer(bot, choice)
		await task
		return bot

	def question(self, count, excluded=0):
		return i18n.text(ME, 'delete.confirm', chat='Team', count=count, excluded=excluded)

	async def test_full_history_asks_then_deletes(self):
		chat = Chat(message(uid) for uid in range(1, 5))
		await models.toggle_excluded_messages(CHAT, [2])
		bot = await self.ask(chat, 'delete')
		text, [buttons], options = bot.shown[0]
		self.assertEqual(text, self.question(i18n.text(ME, 'delete.about', count=3), 1))
		self.assertEqual([button.text for button in buttons], ['كنس', 'إلغاء'])
		self.assertEqual(options, dict(reply_to=None, silent=True))
		self.assertEqual((chat.left, bot.removed), ([2], [900]))
		self.assertEqual(confirmation.pending, {})

	async def test_cancel_deletes_nothing_and_says_nothing(self):
		for command, options in (('delete', {}), ('delete 2', {}), ('delete', dict(reply=2))):
			chat = Chat(message(uid) for uid in range(1, 5))
			self.notices.clear()
			bot = await self.ask(chat, command, 1, **options)
			self.assertEqual((chat.left, bot.removed, self.notices), ([1, 2, 3, 4], [900], []))

	async def test_scope_is_counted_as_it_will_run(self):
		await models.toggle_excluded_messages(CHAT, [3])
		for command, options, count, excluded, left in (('delete 3', {}, 2, 1, [1, 2, 3]), ('delete', dict(reply=2), 3, 1, [1, 3]), ('delete 50', {}, 4, 1, [3])):
			chat = Chat(message(uid) for uid in range(1, 6))
			bot = await self.ask(chat, command, **options)
			self.assertEqual(bot.shown[0][0], self.question(count, excluded))
			self.assertEqual(chat.left, left)

	async def test_large_scopes_stop_counting_early(self):
		with patch.object(scan, 'PREVIEW_LIMIT', 50):
			for command, options, shown in (('delete 90', {}, i18n.text(ME, 'delete.about', count=90)), ('delete', dict(reply=1), i18n.text(ME, 'delete.more_than', count=50))):
				chat = Chat(message(uid) for uid in range(1, 100))
				bot = await self.ask(chat, command, 1, **options)
				self.assertEqual(bot.shown[0][0], self.question(shown))

	async def test_own_messages_and_empty_scope_do_not_ask(self):
		chat = Chat([message(1, ME), message(2)])
		bot = self.connect(chat)
		await self.command(chat, 'delme')
		self.assertEqual((chat.left, bot.shown), ([2], []))
		await self.command(Chat([]), 'delete')
		self.assertEqual(bot.shown, [])

	async def test_topic_question_stays_in_its_topic(self):
		chat = Chat([message(1, topic=5), message(2, topic=6)], forum=True)
		bot = await self.ask(chat, 'delete 9', topic=5)
		self.assertEqual(bot.shown[0][2]['reply_to'], 5)
		self.assertEqual(chat.left, [2])

	async def test_general_topic_question_is_not_a_reply(self):
		chat = Chat([message(1), message(2, topic=6)], forum=True)
		bot = await self.ask(chat, 'delete')
		self.assertEqual(bot.shown[0][0], self.question(1))
		self.assertIsNone(bot.shown[0][2]['reply_to'])
		self.assertEqual(chat.left, [2])

	async def test_person_question_names_the_person(self):
		chat = Chat([message(1), message(2, sender=7), message(3)])
		chat.rows[3].get_sender = AsyncMock(return_value=Row(first_name='Dana'))
		bot = await self.ask(chat, 'deluser', reply=3)
		self.assertEqual(bot.shown[0][0], i18n.text(ME, 'delete.confirm_user', chat='Team', count=2, excluded=0, person='Dana'))
		self.assertEqual(chat.left, [2])
		chat = Chat([message(1)])
		bot = await self.ask(chat, 'deluser', reply=1)
		self.assertIn(f'«{OTHER}»', bot.shown[0][0])

	async def test_only_the_requester_can_answer(self):
		chat = Chat([message(1)])
		bot = self.connect(chat)
		task = asyncio.create_task(self.command(chat, 'delete'))
		answer = await self.answer(bot, 0, OTHER)
		self.assertEqual((answer.args, answer.kwargs), ((i18n.text(OTHER, 'confirm.other'),), dict(alert=True)))
		self.assertEqual(chat.left, [1])
		old = data(bot.shown[0][1][0][0])
		await self.answer(bot, 0)
		await task
		self.assertEqual(chat.left, [])
		event = Row(sender_id=ME, data=old, answer=AsyncMock())
		await confirmation.press(event)
		event.answer.assert_awaited_once_with(i18n.text(ME, 'confirm.expired'), alert=True)

	async def test_bot_question_stays_only_when_approved_and_kept(self):
		for choice, keep, kept in (('yes', True, True), ('yes', False, False), ('no', True, False)):
			private = Row(delete=AsyncMock())
			bot = Row(send_message=AsyncMock(return_value=private))
			with patch.object(session_manager, 'bot_client', bot):
				task = asyncio.create_task(confirmation.in_bot(ME, 'x', keep))
				await self.reach(lambda: confirmation.pending)
				self.assertIs(task.asking, True)
				token = next(iter(confirmation.pending))
				event = Row(sender_id=ME, data=f'ask_{choice}_{token}'.encode(), answer=AsyncMock())
				await confirmation.press(event)
				event.answer.assert_awaited_once_with()
				result = await task
			self.assertIs(result, private if choice == 'yes' else None)
			self.assertEqual(private.delete.await_count, int(not kept))
			self.assertIs(task.asking, False)

	async def test_full_topic_is_counted_within_the_topic(self):
		for topic, options in ((None, {}), (5, dict(reply_to=5))):
			client = Row(get_messages=AsyncMock(return_value=Row(total=9)))
			self.assertEqual(await deletion.whole_total(client, CHAT, topic), 9)
			client.get_messages.assert_awaited_once_with(CHAT, limit=0, **options)

	async def test_redo_starts_with_the_original_permissions(self):
		async def offer():
			jobs.features_by_task[asyncio.current_task()] = ('delete_count', 'delete_all')
			return deletion.redo_rows(ME, CHAT, scopes.Scope(1, True), Row(seconds=0))
		with patch.object(redo, 'records', {}), patch.object(jobs, 'start', AsyncMock()) as start:
			await asyncio.create_task(offer())
			await next(iter(redo.records.values()))['run']('client')
			self.assertEqual(start.await_args.kwargs, dict(feature='delete_count'))
			with patch.object(jobs, 'tag') as tag, patch.object(deletion, 'get_chat_info', AsyncMock(side_effect=ValueError)):
				await start.await_args.args[3]
			tag.assert_called_once_with('delete_all')

	async def test_second_press_does_not_change_the_answer(self):
		question = confirmation.Question(ME, 'x')
		with patch.dict(confirmation.pending, {question.token: question}):
			for choice in ('yes', 'no'):
				await confirmation.press(Row(sender_id=ME, data=f'ask_{choice}_{question.token}'.encode(), answer=AsyncMock()))
		self.assertIs(question.answer.result(), True)

	async def test_blocked_inline_falls_back_to_the_bot(self):
		for failure in (errors.ChatSendInlineForbiddenError(None), errors.BotInlineDisabledError(None), TimeoutError()):
			chat = Chat([message(1)])
			bot = self.connect(chat)
			bot.fail = failure
			private = Row(delete=AsyncMock())
			bot.send_message = AsyncMock(return_value=private)
			task = asyncio.create_task(self.command(chat, 'delete'))
			await self.reach(lambda: bot.send_message.await_count)
			call = bot.send_message.await_args
			self.assertEqual((call.args, [mark.url for mark in call.kwargs["formatting_entities"]]), ((ME, self.question(i18n.text(ME, "delete.about", count=1))), ["https://t.me/c/5/1"]))
			await confirmation.press(Row(sender_id=ME, data=data(call.kwargs['buttons'][0][0]), answer=AsyncMock()))
			await task
			private.delete.assert_awaited_once_with()
			self.assertEqual(chat.left, [])

	async def test_unanswered_question_expires(self):
		chat = Chat([message(1)])
		bot = self.connect(chat)
		with patch.object(confirmation, 'TTL', .01):
			await self.command(chat, 'delete')
		self.assertEqual((chat.left, bot.removed, self.notices, confirmation.pending), ([1], [900], [], {}))

	async def test_stop_or_new_command_drops_the_question(self):
		chat = Chat(message(uid) for uid in (1, 2))
		bot = self.connect(chat)
		task = asyncio.create_task(self.command(chat, 'delete'))
		await self.reach(lambda: bot.shown)
		await jobs.stop(ME, CHAT)
		await asyncio.gather(task, return_exceptions=True)
		self.assertEqual((chat.left, bot.removed, self.notices), ([1, 2], [900], []))
		first = asyncio.create_task(self.command(chat, 'delete'))
		await self.reach(lambda: len(bot.shown) == 2)
		second = asyncio.create_task(self.command(chat, 'delete 1', uid=101))
		await self.reach(lambda: len(bot.shown) == 3)
		await self.answer(bot, 0)
		await asyncio.gather(first, second, return_exceptions=True)
		self.assertEqual((chat.left, bot.removed), ([1], [900] * 3))
		self.assertEqual(len(self.notices), 1)

	async def test_cleanup_failure_still_deletes(self):
		chat = Chat([message(1)])
		bot = self.connect(chat)
		original = chat.delete_messages

		async def delete(where, ids):
			if ids == [900]:
				raise OSError
			await original(where, ids)
		chat.delete_messages = delete
		task = asyncio.create_task(self.command(chat, 'delete'))
		with self.assertLogs(level='WARNING'):
			await self.answer(bot, 0)
			await task
		self.assertEqual(chat.left, [])

	async def test_private_full_history_is_disabled(self):
		event = Row(chat_id=OTHER, is_private=True, delete=AsyncMock(), message=Row(id=5, message='delete', reply_to_msg_id=None, reply_to=None))
		for is_private, started in ((True, 0), (False, 1)):
			event.is_private = is_private
			self.notices.clear()
			with patch.object(jobs, 'start', AsyncMock(side_effect=lambda *args, **_: args[3].close())) as start:
				await deletion_command(event)
			self.assertEqual(start.await_count, started)
			self.assertEqual(self.notices, [] if started else [i18n.text(ME, 'delete.private_full')])
		event.delete.assert_awaited_once_with()
		event.is_private = True
		event.message.message = 'delete 5'
		with patch.object(jobs, 'start', AsyncMock(side_effect=lambda *args, **_: args[3].close())) as start:
			await deletion_command(event)
		start.assert_awaited_once()

	async def test_long_wait_keeps_a_button_for_the_rest(self):
		chat = Chat((message(uid) for uid in range(1, 7)), failures=[None, errors.FloodWaitError(None, capture=5000)])
		bot = self.connect(chat)
		rows = []

		async def notify(uid, text, **options):
			self.notices.append(text)
			rows.append(options.get('rows'))
		with patch.object(redo, 'records', {}), patch('handlers.user.delete.engine.send_notification', notify), patch('config.DELETE_BATCH_SIZE', 2):
			task = asyncio.create_task(self.command(chat, 'delete 5'))
			await self.answer(bot, 0)
			await task
			self.assertEqual(chat.left, [1, 2, 3, 4])
			self.assertIn(i18n.text(ME, 'tasks.reason_wait', time='1 ساعة و24 دقيقة'), self.notices[-1])
			self.assertEqual(data(rows[0][0][0])[:5], b'redo_')
			chat.rows[200] = message(200)
			await next(iter(redo.records.values()))['run'](chat)
			await asyncio.gather(*jobs.active_processes.get(ME, {}).values())
		self.assertEqual(chat.left, [1, 200])
		self.assertEqual(len(bot.shown), 1)

	async def test_long_wait_while_reading(self):
		async def flooded(*args, **options):
			raise errors.FloodWaitError(None, capture=5000)
			yield
		chat = Chat([message(1)])
		bot = self.connect(chat)
		chat.iter_messages = flooded
		with patch.object(redo, 'records', {}):
			await self.command(chat, 'delete 1')
			self.assertEqual(len(redo.records), 1)
			self.assertIn(i18n.text(ME, 'delete.limit'), self.notices[-1])
			chat.get_entity = AsyncMock(side_effect=errors.FloodWaitError(None, capture=901))
			await self.command(chat, 'delete 1')
			self.assertEqual(len(redo.records), 1)
			self.assertEqual(len(self.notices), 2)
			await next(iter(redo.records.values()))['run'](chat)
			await asyncio.gather(*jobs.active_processes.get(ME, {}).values())
			self.assertEqual(len(redo.records), 2)
		self.assertEqual(bot.shown, [])

	async def test_long_wait_on_the_permission_read(self):
		chat = Chat([message(1)])
		self.connect(chat)
		chat.get_permissions = AsyncMock(side_effect=errors.FloodWaitError(None, capture=901))
		with patch.object(redo, 'records', {}):
			await self.command(chat, 'delete 1')
			self.assertEqual(redo.records, {})
		self.assertIn(i18n.text(ME, 'tasks.reason_wait', time='16 دقيقة'), self.notices[-1])

	async def test_fully_excluded_scope_does_not_ask(self):
		chat = Chat([message(1)])
		await models.toggle_excluded_messages(CHAT, [1])
		bot = self.connect(chat)
		await self.command(chat, 'delete 1')
		self.assertEqual((bot.shown, chat.left), ([], [1]))
		self.assertIn(i18n.text(ME, 'delete.excluded'), self.notices[-1])

	async def test_exclusions_of_missing_messages_never_skip_the_question(self):
		await models.toggle_excluded_messages(CHAT, [1, 50, 51, 52])
		chat = Chat(message(uid) for uid in range(1, 4))
		bot = await self.ask(chat, 'delete', 1)
		self.assertEqual(bot.shown[0][0], self.question(2, 1))
		self.assertEqual(chat.left, [1, 2, 3])

	async def test_redo_before_the_first_answer_still_asks(self):
		chat = Chat(message(uid) for uid in range(1, 4))
		bot = self.connect(chat)
		read = chat.iter_messages

		async def flooded(*args, **options):
			raise errors.FloodWaitError(None, capture=5000)
			yield
		for choice, left in ((1, [1, 2, 3]), (0, [1])):
			chat.iter_messages = flooded
			bot.shown.clear()
			with patch.object(redo, 'records', {}):
				await self.command(chat, 'delete 2')
				chat.iter_messages = read
				await next(iter(redo.records.values()))['run'](chat)
				await self.answer(bot, choice)
				await asyncio.gather(*jobs.active_processes.get(ME, {}).values())
			self.assertEqual((len(bot.shown), chat.left), (1, left))

	async def test_reading_resumes_after_a_short_wait(self):
		chat = Chat(message(uid) for uid in range(1, 6))
		read, calls = chat.iter_messages, []

		async def interrupted(where, **options):
			calls.append(dict(options))
			async for row in read(where, **options):
				yield row
				if row.id == 4 and len(calls) == 1:
					raise errors.FloodWaitError(None, capture=3)
		chat.iter_messages = interrupted
		with patch('managers.limits.asyncio.sleep', AsyncMock()) as pause:
			rows = [row.id async for row in scan.messages_in_range(chat, CHAT, 0, 0, None, False)]
		self.assertEqual(rows, [5, 4, 3, 2, 1])
		self.assertEqual([call['max_id'] for call in calls], [0, 4])
		pause.assert_awaited_once_with(4)

	async def test_redo_rechecks_every_permission_and_hides_errors(self):
		chat = Chat([message(1)])
		scope = scopes.Scope(1, False)
		with patch.object(permissions, 'restricted', {'delete_all'}):
			await deletion.resume(chat, CHAT, ME, scope, ('delete_all',))
		self.assertEqual(chat.left, [1])
		self.notices.clear()
		for failure, key, buttons in ((ValueError(), 'redo_failed', 1), (errors.ChannelPrivateError(None), 'redo_lost', 0)):
			chat.get_entity = AsyncMock(side_effect=failure)
			with patch.object(redo, 'records', {}), patch.object(redo, 'send_notification', AsyncMock()) as notice, self.assertLogs(level='WARNING'):
				await deletion.resume(chat, CHAT, ME, scope, ('delete_count',), name='Team')
				self.assertEqual(notice.await_args.args, (ME, i18n.text(ME, 'tasks.' + key, chat='Team')))
				self.assertEqual((len(redo.records), bool(notice.await_args.kwargs['rows'])), (buttons, bool(buttons)))
		self.assertEqual(self.notices, [])

	async def test_redo_stopped_while_working_keeps_its_button(self):
		chat = Chat([message(1)])
		for failure, text, buttons in ((limits.Stopped('wait', 5000), i18n.text(ME, 'tasks.reason_wait', time='1 ساعة و24 دقيقة'), 1), (ValueError(), i18n.text(ME, 'delete.failed'), 0)):
			self.notices.clear()
			with patch.object(redo, 'records', {}), patch.object(deletion, 'execute', AsyncMock(side_effect=failure)):
				await deletion.resume(chat, CHAT, ME, scopes.Scope(1, False))
				self.assertEqual(len(redo.records), buttons)
			self.assertIn(text, self.notices[-1])

	async def test_redo_button_carries_the_chat_reference(self):
		chat = Chat((message(uid) for uid in range(1, 7)), failures=[None, errors.FloodWaitError(None, capture=5000)])
		with patch.object(redo, 'records', {}), patch('config.DELETE_BATCH_SIZE', 2):
			bot = self.connect(chat)
			task = asyncio.create_task(self.command(chat, 'delete 5'))
			await self.answer(bot, 0)
			await task
			self.assertIs(next(iter(redo.records.values()))['chat'], chat.entity)


async def deletion_command(event):
	from handlers.user.delete import commands
	return await commands.process_delete_command(event, ME, {}, True)


class Access(Case):
	async def test_inline_results_are_private_to_the_question(self):
		question = confirmation.Question(ME, 'نص')
		article = AsyncMock(return_value='article')
		with patch.dict(confirmation.pending, {question.token: question}):
			for text, uid, expected in ((question.token, OTHER, []), ('hello', ME, []), ('', ME, []), (question.token, ME, ['article'])):
				event = Row(text=confirmation.PREFIX + text, sender_id=uid, answer=AsyncMock(), builder=Row(article=article))
				await confirmation.offer(event)
				event.answer.assert_awaited_once_with(expected, cache_time=0, private=True)
		article.assert_awaited_once_with(title='Bunny', text='نص', parse_mode=None, buttons=question.buttons())

	async def test_inline_press_passes_without_messaging_strangers(self):
		respond = AsyncMock()
		event = Row(via_inline=True, data=b'ask_yes_1', sender_id=99, is_private=False, respond=respond)
		self.assertIsNone(await access.authorize(event))
		event.data = b'member_add'
		with self.assertRaises(events.StopPropagation):
			await access.authorize(event)
		respond.assert_not_awaited()

	async def test_routes(self):
		bot = Mock()
		confirmation.register(bot)
		redo.register(bot)
		handlers = {call.args[0]: call.args[1] for call in bot.add_event_handler.call_args_list}
		self.assertIsInstance(handlers[confirmation.offer], events.InlineQuery)
		token = 'a' * 24
		for handler, good, bad in ((confirmation.press, f'ask_no_{token}', f'ask_maybe_{token}'), (redo.press, f'redo_{token}', f'redo_{token}0')):
			self.assertTrue(handlers[handler].match(good.encode()))
			self.assertFalse(handlers[handler].match(bad.encode()))

	async def test_sweep_button_belongs_to_deletion_only(self):
		self.assertEqual(confirmation.Question(ME, 'x').buttons()[0][0].text, 'تنفيذ')
		bot = AsyncMock()
		with patch.object(session_manager, 'bot_client', bot), patch.object(confirmation, 'TTL', .01):
			await confirmation.in_chat(ME, Row(inline_query=AsyncMock(side_effect=OSError)), 7, 'x', yes='confirm.sweep')
		self.assertEqual(bot.send_message.await_args.kwargs['buttons'][0][0].text, 'كنس')

	async def test_missing_inline_message_is_a_failure(self):
		client = Row(inline_query=AsyncMock(return_value=[Row(click=AsyncMock(return_value=None))]))
		with patch.object(session_manager, 'bot_client', Row(get_me=AsyncMock(return_value=Row(username='b')))), self.assertRaises(ValueError):
			await confirmation.post_inline(confirmation.Question(ME, 'x'), client, 7, None)


class MuteFailure(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.notice = self.enterContext(patch.object(mute_cmd, 'send_notification', AsyncMock()))
		self.rights = AsyncMock(return_value=Row(is_creator=False, delete_messages=True))

	def event(self, reply=5, sender=7, private=False):
		return Row(chat_id=OTHER if private else CHAT, client=Row(get_permissions=self.rights), delete=AsyncMock(), is_private=private, is_group=not private,
			chat=Row(first_name='Sam') if private else Row(title='Team'), message=Row(id=60, reply_to_msg_id=reply, date=None),
			get_reply_message=AsyncMock(return_value=Row(sender_id=sender, id=5, sender=None) if sender else None))

	async def send(self, event, word='mute'):
		await mute_cmd.process_mute_command(event, ME, word, 'mute', 'unmute')
		event.delete.assert_awaited_once_with()
		muted = await models.is_user_muted(ME, event.chat_id, 7)
		text = self.notice.await_args.args[1] if self.notice.await_count else None
		self.notice.reset_mock()
		return muted, text

	def reason(self, name, key='failed', chat='Team'):
		return i18n.text(ME, 'mute.' + key, chat=chat, reason=i18n.text(ME, 'mute.' + name))

	async def test_each_failure_names_its_reason(self):
		self.assertEqual(await self.send(self.event(reply=None)), (False, self.reason('no_reply')))
		self.assertEqual(await self.send(self.event(sender=None)), (False, self.reason('unknown')))
		broken = self.event()
		broken.get_reply_message.side_effect = OSError
		self.assertEqual(await self.send(broken), (False, self.reason('unknown')))
		self.rights.return_value.delete_messages = False
		self.assertEqual(await self.send(self.event()), (False, self.reason('no_rights')))
		self.rights.side_effect = errors.ChatAdminRequiredError(None)
		self.assertEqual(await self.send(self.event()), (False, self.reason('no_rights')))
		self.assertEqual(await self.send(self.event(reply=None, private=True)), (False, self.reason('no_reply', chat=i18n.text(ME, 'mute.private'))))

	async def test_success_is_silent_and_unmute_needs_no_right(self):
		self.assertEqual(await self.send(self.event()), (True, None))
		self.rights.return_value.delete_messages = False
		self.assertEqual(await self.send(self.event(), 'unmute'), (False, None))
		self.assertEqual(await self.send(self.event(reply=None), 'unmute'), (False, self.reason('no_reply', 'unmute_failed')))

	async def test_unreadable_rights_or_private_chat_do_not_block(self):
		self.rights.side_effect = OSError
		self.assertEqual(await self.send(self.event()), (True, None))
		self.rights.reset_mock()
		self.assertEqual(await self.send(self.event(private=True)), (True, None))
		self.rights.assert_not_awaited()
		self.rights.side_effect = None
		self.rights.return_value = Row(is_creator=True, delete_messages=False)
		self.assertIs(await mute_cmd.missing_right(self.event()), False)

	async def test_denied_feature_still_removes_the_command(self):
		event = self.event(reply=None)
		event.message.message = 'mute'
		event.out = True
		with patch.object(permissions, 'restricted', {'mute'}), patch.object(permissions.ui, 'send_notification', AsyncMock()) as denied:
			await command_router.outgoing(event, ME)
		event.delete.assert_awaited_once_with()
		denied.assert_awaited_once()
		self.notice.assert_not_awaited()
