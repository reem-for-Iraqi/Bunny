import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, Mock, patch

from telethon import Button, errors, types

import config
from database import db, models
from handlers.user import block_transfer as transfers
from handlers.user import client_events
from handlers.user.report import REPORT_COMMENT, flow
from managers import event_info, process_manager, session_link
from managers import session_manager as sessions
from tests.support import Case
from utils import localization as i18n
from utils import ui


def notice(title='\u26a0\ufe0f تم نقل قناة: تجربة إليك.', label='رفض نقل القناة', size=46):
	button = Button.inline(label, b'x' * size)
	url = types.MessageEntityTextUrl(0, 1, 'https://t.me/TelegramTipsAR/45')
	return Record(date=datetime.now(UTC), chat_id=777000, sender_id=777000, out=False, fwd_from=None, message=title + '\nنقل',
		get_entities_text=lambda: [(url, 'نقل')], id=10, reply_markup=types.ReplyInlineMarkup([types.KeyboardButtonRow([button])]))

class Events(Case):
	async def test_templates(self):
		for title, label in [('\u26a0\ufe0f تم نقل مجموعة: تجربة إليك.', 'رفض نقل المجموعة'),
			('\u26a0\ufe0f Channel Transferred to You: A', 'Reject Channel Transfer'),
			('\u26a0\ufe0f Group Transferred to You: A', 'Reject Group Transfer')]:
			self.assertTrue(transfers.classify(notice(title, label)))
		for msg in [notice(label='إنهاء الجلسة'), notice(size=59), notice(label='رفض نقل المجموعة'),
			notice(title='\u26a0\ufe0f تم رفض نقل قناة: تجربة'), notice(title='تم نقل قناة: تجربة إليك.')]:
			self.assertIsNone(transfers.classify(msg))
		msg = notice()
		msg.fwd_from = True
		self.assertFalse(transfers.original(msg))

	async def test_classify_reads_the_event_once(self):
		# البند 92: تصنيف واحد للحدث يحمل الهوية والمحادثة والتحويل والبوت والألبوم.
		msg = notice()
		msg.grouped_id = 71
		msg.fwd_from = object()
		event = Record(message=msg, chat_id=7, sender_id=5, out=False, is_group=True)
		inbound = event_info.classify(event)
		self.assertEqual((inbound.sender_id, inbound.chat_id), (5, 7))
		self.assertTrue(inbound.forwarded)
		self.assertEqual(inbound.grouped_id, 71)
		self.assertTrue(inbound.is_group)
		self.assertFalse(inbound.outgoing)
		self.assertFalse(inbound.bot)

	async def test_process_for_reads_through_manager(self):
		# البند 127: حالة العملية تُقرأ من مدير العمليات نفسه، وسلوك القراءة كما كان.
		from handlers.user.interaction_reply import InteractionState
		state = InteractionState([], '', '', None, 1)
		process_manager.active_processes.setdefault(2, {})[7] = state
		self.addCleanup(process_manager.active_processes.pop, 2, None)
		self.assertIs(process_manager.process_for(2, 7), state)
		self.assertIsNone(process_manager.process_for(2, 8))
		self.assertIsNone(process_manager.process_for(3, 7))

	async def test_unclassified_alert(self):
		from handlers.user import transfer_checks as checks
		from utils import localization
		localization.load_messages()
		with patch.object(checks, 'send_notification', AsyncMock()) as send, self.assertLogs(level='WARNING') as logs:
			self.assertIsNone(checks.classify(notice(size=47)))
			await asyncio.sleep(0)
		send.assert_awaited_once()
		self.assertEqual(send.await_args.args[0], config.OWNER_ID)
		# رقم الرسالة للمبرمج في السجل، وليس في الإشعار.
		self.assertIn(' 10,', logs.output[0])
		self.assertNotRegex(send.await_args.args[1], r'\d')

	async def test_rejection(self):
		await models.update_settings(2, block_transfer=1)
		client = AsyncMock()
		client.iter_dialogs = lambda: AsyncMock()
		msg = notice()
		after = notice()
		after.date = msg.date
		after.reply_markup = None
		after.message += '\n\u274c تم رفض النقل'
		client.get_messages.side_effect = [after]
		event = Record(message=msg, client=client, get_input_chat=AsyncMock(return_value=types.InputPeerSelf()))
		with patch.object(transfers, 'send_notification', AsyncMock()) as notify:
			await transfers.check_block_transfer(event, 2)
			await transfers.check_block_transfer(event, 2)
			notify.assert_not_awaited()
		client.assert_awaited_once()

	async def test_logout(self):
		await models.save_session(2, 'demo')
		with patch.object(session_link, 'make_client', return_value=AsyncMock(side_effect=TimeoutError)):
			self.assertFalse(await sessions.logout_client(2))
		self.assertTrue(await db.fetchone('SELECT 1 FROM sessions WHERE logout_pending=1'))
		with patch.object(session_link, 'make_client', return_value=AsyncMock(side_effect=errors.AuthKeyUnregisteredError(None))):
			self.assertTrue(await sessions.logout_client(2))
		self.assertFalse(await db.fetchone('SELECT 1 FROM sessions'))

	async def test_reconnect(self):
		await models.save_session(2, 'demo')
		first = AsyncMock()
		first.connect.side_effect = OSError
		second = AsyncMock()
		second.add_event_handler = Mock()
		second._bunny_bound = False
		second.disconnected = asyncio.get_running_loop().create_future()
		second.disconnected.set_result(None)
		async def pause(delay):
			if second.add_event_handler.called:
				await models.update_settings(2, is_active=0)
		with patch.object(session_link, 'make_client', side_effect=[first, second]), patch.object(asyncio, 'sleep', pause):
			await sessions.watch(2)
		client_events.register_user_client_handlers(second, 2)
		# البند 87: حدث الترقية ينقل سجلات الكتم. البند 98: حدث الحذف يُبطل مرجع الرد.
		self.assertEqual(second.add_event_handler.call_count, 3)
		self.assertFalse(sessions.clients)
		self.assertEqual(await models.get_session(2), 'demo')

	async def test_report(self):
		self.addCleanup(ui.set_state, 2, None)
		event = Record(sender_id=2, data=b'report_123456789012_skip', answer=AsyncMock())
		ui.set_state(2, REPORT_COMMENT, {'token':'other'})
		await flow.choose(event, None)
		event.answer.assert_awaited_once()
		self.assertEqual(ui.get_state(2), REPORT_COMMENT)
		client = AsyncMock(side_effect=[types.ReportResultReported(), TimeoutError,
			errors.ChatAdminRequiredError(None), errors.FloodWaitError(None, capture=30)])
		stopped = lambda reason: i18n.text(2, 'report.stopped', msgs=1, done=0, sent=1, unknown=1,
			total=config.REPORT_MAX_COUNT, error=reason)
		data = {'peer': types.InputPeerChannel(22, 42), 'ids': [1], 'token': 'a' * 12}
		with patch.object(sessions, 'get_client', AsyncMock(return_value=client)), \
				patch.object(flow, 'screen', AsyncMock()) as screen, patch.object(flow, 'launch', AsyncMock()) as launch:
			await flow.probe_report_options(event, None, client, data)
			# R08: التأكيد النهائي المبكر ينهي النتيجة بلا عامل جديد ولا إرسال آخر.
			launch.assert_not_awaited()
			from handlers.user.report.task import summary
			self.assertEqual(screen.await_args.args[2], summary(2, 'report.done',
				{'done': 1, 'total': max(1, config.REPORT_MAX_COUNT), 'msgs': 1, 'sent': 1, 'unknown': 0}))
			for expected in (stopped(i18n.text(2, 'report.unknown')),
					stopped(i18n.text(2, 'report.rejected')),
					stopped(i18n.text(2, 'report.wait', seconds=30))):
				await flow.probe_report_options(event, None, client, dict(data))
				self.assertEqual(screen.await_args.args[2], expected)
			self.assertEqual(client.await_count, 4)

	async def test_identity(self):
		self.assertEqual(event_info.identity(Record(sender_id=9)), 9)
		self.assertEqual(event_info.identity(Record(sender_id=None, sender_chat=Record(id=-1001234))), -1001234)
		self.assertIsNone(event_info.identity(Record(sender_id=None, sender_chat=None)))

	async def test_forwarded(self):
		await models.add_muted_user(2, 4, 'test', 9, 'sender')
		event = Record(chat_id=4, sender_id=9, out=False, delete=AsyncMock(), message=Record(fwd_from=True))
		await client_events._handle_message(event, 2)
		event.delete.assert_awaited_once()

	async def test_unresolved(self):
		await models.update_settings(2, block_transfer=1)
		client = AsyncMock()
		msg = notice()
		client.iter_dialogs = Mock(return_value=AsyncMock())
		client.get_messages.return_value = msg
		event = Record(message=msg, client=client, get_input_chat=AsyncMock(return_value=types.InputPeerSelf()))
		with patch.object(transfers, 'send_notification', AsyncMock()) as notify:
			for number in (12, 10, 12):
				msg.id = number
				await transfers.check_block_transfer(event, 2)
			self.assertEqual(notify.await_count, 2)
			self.assertEqual(client.await_count, 2)
