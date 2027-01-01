import asyncio
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch

from telethon import errors, events, types

import config
from handlers.user.report import REPORT_COMMENT, REPORT_LINKS, REPORT_REASON, REPORT_STATES, flow, task
from managers import button_features, process_manager, session_manager
from tests.support import Case
from utils import localization as i18n
from utils import ui


def option(text, value):
	return types.MessageReportOption(text=text, option=value)


def channel(uid=123456789):
	return types.InputPeerChannel(uid, 42)


def message(text=None, data=None, sender=2):
	return Record(sender_id=sender, raw_text=text or '', data=data,
		message=Record(text=text or ''), delete=AsyncMock(), answer=AsyncMock())


class Report(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.addCleanup(ui.set_state, 2, None)
		self.screen = self.enterContext(patch.object(flow, 'send_or_edit', AsyncMock(return_value=Record(id=99))))
		self.client = AsyncMock()
		self.client.get_input_entity.return_value = channel()
		self.enterContext(patch.object(session_manager, 'get_client', AsyncMock(return_value=self.client)))

	async def links(self, text, reset=True):
		if reset:
			ui.set_state(2, REPORT_LINKS, {'links': []})
		with self.assertRaises(events.StopPropagation):
			await flow.handle_links_input(message(text), None)

	async def options(self, optional=True):
		self.client.side_effect = [
			types.ReportResultChooseOption('اختر السبب', [option('سبام', b'spam')]),
			types.ReportResultAddComment(b'spam', optional=optional),
		]
		await self.links('https://t.me/c/123456789/55')
		await flow.choose(message(data=f'report_opt_{ui.get_data(2)["token"]}_0'.encode()), None)

	async def test_confirmed_probe_skips_resend(self):
		# البند 42: تأكيد نهائي مبكر في مرحلة الاختيار لا يُتبعه إرسال آخر.
		data = {'peer': types.InputPeerChannel(22, 42), 'ids': [55], 'token': 'a' * 12, 'options': [b'spam']}
		ui.set_state(2, REPORT_REASON, data)
		event = AsyncMock()
		event.sender_id = 2
		event.data = ('report_opt_' + 'a' * 12 + '_0').encode()
		client = AsyncMock()
		with patch.object(session_manager, 'get_client', AsyncMock(return_value=client)), \
			patch.object(flow, 'launch', AsyncMock()) as launch:
			await flow.advance_report(event, None, data, types.ReportResultReported())
			self.assertEqual(data['confirmed_ids'], [55])
			launch.assert_not_awaited()
		client.assert_not_awaited()

	async def test_grouped_links(self):
		self.client.side_effect = [types.ReportResultChooseOption('اختر السبب',
			[option('سبام', b'spam'), option('إزعاج', b'abuse')])]
		await self.links('https://t.me/c/123456789/55\n\n  https://t.me/example/56  \nhttps://t.me/c/123456789/55')
		data = ui.get_data(2)
		self.assertEqual(data['ids'], [55, 56])
		self.assertEqual(ui.get_state(2), REPORT_REASON)
		self.assertEqual(self.client.await_args.args[0].id, [55])
		rows = self.screen.await_args.kwargs['buttons']
		self.assertEqual([row[0].text for row in rows[:2]], ['سبام', 'إزعاج'])
		self.assertEqual(self.screen.await_args.args[2], i18n.text(2, 'report.choose_type'))

	async def test_mixed_channels(self):
		self.client.get_input_entity.side_effect = [channel(111), channel(222)]
		await self.links('https://t.me/c/111/5\nhttps://t.me/c/222/6')
		self.assertEqual(self.screen.await_args.args[2], i18n.text(2, 'report.mixed'))
		self.assertEqual(ui.get_data(2)['links'], [])
		self.client.assert_not_awaited()

	async def test_invalid_then_corrected(self):
		await self.links('https://t.me/c/123456789/55\nليست رابطًا')
		self.assertIn('ليست رابطًا', self.screen.await_args.args[2])
		self.assertEqual(ui.get_state(2), REPORT_LINKS)
		self.assertEqual(ui.get_data(2)['links'], [('c/123456789', 55)])
		self.client.assert_not_awaited()
		self.client.side_effect = [types.ReportResultReported()]
		with patch.object(flow, 'launch', AsyncMock()) as launch:
			await self.links('https://t.me/c/123456789/56', reset=False)
			# R08: التأكيد يخص ما أُرسل فعلاً (55) وحده، والباقي (56) يكمل بمساره المصرّح.
			self.assertEqual(launch.await_args.args[2]['ids'], [56])
			self.assertEqual(launch.await_args.args[2]['confirmed_ids'], [55])
		self.assertIsNone(ui.get_state(2))

	async def test_missing_link(self):
		self.client.get_input_entity.side_effect = [channel(), RuntimeError()]
		await self.links('https://t.me/c/123456789/55\nhttps://t.me/c/123456789/56')
		self.assertIn('https://t.me/c/123456789/56', self.screen.await_args.args[2])
		self.assertEqual(ui.get_data(2)['links'], [('c/123456789', 55)])
		self.client.assert_not_awaited()

	async def test_platform_limit(self):
		with patch.object(config, 'REPORT_MAX_LINKS', 2):
			await self.links('\n'.join(f'https://t.me/c/123456789/{n}' for n in (5, 6, 7)))
		self.assertEqual(self.screen.await_args.args[2], i18n.text(2, 'report.many', max=2))
		self.assertEqual(ui.get_data(2)['links'], [])
		self.client.assert_not_awaited()

	async def test_comment_launches(self):
		await self.options()
		self.assertEqual(ui.get_state(2), REPORT_COMMENT)
		token = ui.get_data(2)['token']
		again = message(data=f'report_opt_{token}_0'.encode())
		await flow.choose(again, None)
		again.answer.assert_awaited_once_with(i18n.text(2, 'report.expired'))
		with patch.object(flow, 'launch', AsyncMock()) as launch:
			with self.assertRaises(events.StopPropagation):
				await flow.comment(message('تعليق المراجع'), None)
			data = launch.await_args.args[2]
		self.assertIsNone(ui.get_state(2))
		self.assertEqual(data['comment'], 'تعليق المراجع')
		self.assertEqual(data['ids'], [55])
		self.assertEqual(data['path'], [b'spam'])
		self.assertEqual(data['final'], b'spam')
		with patch.object(flow, 'launch', AsyncMock()) as launch:
			await flow.comment(message('تعليق ثاني'), None)
			launch.assert_not_awaited()

	async def test_skip_launches(self):
		await self.options()
		token = ui.get_data(2)['token']
		e = message(data=f'report_skip_{token}'.encode())
		with patch.object(flow, 'launch', AsyncMock()) as launch:
			await flow.skip(e, None)
			data = launch.await_args.args[2]
		e.answer.assert_awaited_once()
		self.assertIsNone(ui.get_state(2))
		self.assertEqual(data['comment'], '')

	async def test_skip_requires_optional(self):
		await self.options(optional=False)
		token = ui.get_data(2)['token']
		e = message(data=f'report_skip_{token}'.encode())
		with patch.object(flow, 'launch', AsyncMock()) as launch:
			await flow.skip(e, None)
			launch.assert_not_awaited()
		e.answer.assert_awaited_once_with(i18n.text(2, 'report.expired'))
		self.assertEqual(ui.get_state(2), REPORT_COMMENT)

	async def test_probe_reported_finishes_without_worker(self):
		# R08: تأكيد نهائي مبكر ولا عمل متبقٍ => نتيجة نهائية بلا عامل جديد ولا إرسال آخر.
		self.client.side_effect = [types.ReportResultReported()]
		with patch.object(flow, 'launch', AsyncMock()) as launch:
			await self.links('https://t.me/c/123456789/55')
			launch.assert_not_awaited()
		self.assertEqual(self.client.await_count, 1)
		self.assertIsNone(ui.get_state(2))

	async def test_local_error_before_send_is_not_counted_as_sent(self):
		# R08: خطأ محلي قبل الإرسال لا يُعدّ طلباً مُرسلاً، ويبقى غير معروف.
		self.client.side_effect = [ConnectionError('offline')]
		with patch.object(flow, 'screen', AsyncMock()) as screen:
			await self.links('https://t.me/c/123456789/55')
		text = screen.await_args.args[2]
		self.assertEqual(text, i18n.text(2, 'report.stopped', msgs=1, done=0, sent=0, unknown=1,
			total=config.REPORT_MAX_COUNT, error=i18n.text(2, 'report.unknown')))
		self.client.side_effect = [errors.ChatAdminRequiredError(None)]
		with patch.object(flow, 'screen', AsyncMock()) as screen:
			await self.links('https://t.me/c/123456789/55')
		self.assertEqual(screen.await_args.args[2], i18n.text(2, 'report.stopped', msgs=1, done=0, sent=1,
			unknown=1, total=config.REPORT_MAX_COUNT, error=i18n.text(2, 'report.rejected')))

	async def test_partial_confirmation_survives_worker(self):
		bot = AsyncMock()
		self.client.side_effect = [types.ReportResultReported(), types.ReportResultReported()]
		data = dict(peer=channel(), ids=[55, 56], submitted=[55])
		with patch.object(config, 'REPORT_MAX_COUNT', 1):
			await flow.advance_report(message(), bot, data, types.ReportResultReported())
			await process_manager.active_processes[2][flow.REPORT_PROCESS_KEY]
		self.assertEqual([call.args[0].id for call in self.client.await_args_list], [[56], [56]])
		self.assertEqual(bot.edit_message.await_args.args[2],
			i18n.text(2, 'report.done', msgs=2, done=2, total=2, sent=2, unknown=0))

	async def test_launch_starts_task(self):
		bot = AsyncMock()
		self.client.side_effect = [types.ReportResultReported(), types.ReportResultReported()]
		data = {'peer': channel(), 'ids': [55, 56], 'path': [b'spam'], 'final': b'spam', 'comment': 'تعليق'}
		with patch.object(config, 'REPORT_MAX_COUNT', 1):
			await flow.launch(message(), bot, data)
			job = process_manager.active_processes[2][flow.REPORT_PROCESS_KEY]
			await job
		self.assertFalse(process_manager.is_running(2, flow.REPORT_PROCESS_KEY))
		self.assertEqual(bot.edit_message.await_args.args[2],
			i18n.text(2, 'report.done', msgs=2, done=1, total=1, sent=1, unknown=0))

	async def test_busy(self):
		with patch.object(process_manager, 'unavailable', return_value='tasks.busy'), \
				patch.object(process_manager, 'start', AsyncMock()) as start:
			await flow.launch(message(), AsyncMock(), {'peer': channel(), 'ids': [55]})
			start.assert_not_awaited()
		self.assertEqual(self.screen.await_args.args[2], i18n.text(2, 'tasks.busy'))

	async def test_stop(self):
		e = message(data=b'report_stop')
		with patch.object(process_manager, 'stop', AsyncMock()) as stop:
			await flow.stop(e, None)
			stop.assert_awaited_once_with(2, flow.REPORT_PROCESS_KEY)
		e.answer.assert_awaited_once()

	async def test_task_rounds_group_ids(self):
		bot = AsyncMock()
		self.client.side_effect = [types.ReportResultReported()] * 6
		data = {'peer': channel(), 'ids': [55, 56], 'path': [b'spam'], 'final': b'spam', 'comment': 'تعليق'}
		with patch.object(config, 'REPORT_MAX_COUNT', 3), patch.object(task.asyncio, 'sleep', AsyncMock()):
			await task.run_report_task(bot, 2, data, 99)
		calls = [call.args[0] for call in self.client.await_args_list]
		self.assertEqual(len(calls), 6)
		for call in calls:
			self.assertEqual(call.id, [55, 56])
		self.assertEqual([call.option for call in calls], [b'', b'spam'] * 3)
		texts = [call.args[2] for call in bot.edit_message.await_args_list]
		self.assertEqual(texts[-1], i18n.text(2, 'report.done', msgs=2, done=3, total=3, sent=3, unknown=0))
		for done, text in enumerate(texts[:-1], 1):
			self.assertEqual(text, i18n.text(2, 'report.progress', msgs=2, done=done, total=3,
				bar=task.bar(done, 3)))

	async def test_task_flood_wait(self):
		bot = AsyncMock()
		self.client.side_effect = errors.FloodWaitError(None, capture=45)
		data = {'peer': channel(), 'ids': [55], 'path': [], 'comment': ''}
		await task.run_report_task(bot, 2, data, 99)
		text = bot.edit_message.await_args.args[2]
		self.assertEqual(text, i18n.text(2, 'report.stopped', msgs=1, done=0, sent=0, unknown=0,
			total=config.REPORT_MAX_COUNT, error=i18n.text(2, 'report.wait', seconds=45)))
		self.assertNotIn('Done!', text)

	async def test_task_unconfirmed(self):
		bot = AsyncMock()
		self.client.side_effect = [types.ReportResultReported(),
			types.ReportResultAddComment(b'spam', optional=False)]
		data = {'peer': channel(), 'ids': [55], 'path': [b'spam'], 'comment': ''}
		await task.run_report_task(bot, 2, data, 99)
		text = bot.edit_message.await_args.args[2]
		self.assertEqual(text, i18n.text(2, 'report.stopped', msgs=1, done=0, sent=1, unknown=1,
			total=config.REPORT_MAX_COUNT, error=i18n.text(2, 'report.unknown')))
		self.assertNotIn('Done!', text)

	async def test_task_offline(self):
		bot = AsyncMock()
		with patch.object(session_manager, 'get_client', AsyncMock(return_value=None)):
			await task.run_report_task(bot, 2, {'peer': channel(), 'ids': [55]}, 99)
		self.assertEqual(bot.edit_message.await_args.args[2], i18n.text(2, 'report.stopped', msgs=1,
			done=0, sent=0, unknown=0, total=config.REPORT_MAX_COUNT, error=i18n.text(2, 'report.no_session')))

	async def test_task_stop_cancels(self):
		bot = AsyncMock()
		self.client.side_effect = errors.FloodWaitError(None, capture=1)
		data = {'peer': channel(), 'ids': [55], 'path': [], 'comment': ''}
		with patch.object(task, 'report_once', AsyncMock(side_effect=asyncio.CancelledError)):
			await task.run_report_task(bot, 2, data, 99)
		self.assertEqual(bot.edit_message.await_args.args[2], i18n.text(2, 'report.cancelled'))

	def test_permission_states(self):
		for state in REPORT_STATES:
			self.assertEqual(button_features.state_feature(2, state), 'report')
