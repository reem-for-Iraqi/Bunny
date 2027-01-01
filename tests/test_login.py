from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch
from telethon import TelegramClient, errors, events
from database import db, models, vault
from handlers.common import start
from handlers.user import auth
from managers import linking, session_manager
from managers import session_link
from tests.support import Case
from utils import localization as i18n, ui
import config

phone = '+9647700000000'
code = '5 6 3 3 3'

def fake_client(account=2):
	client = create_autospec(TelegramClient, instance=True)
	client.session = MagicMock()
	client.session.save.return_value = 'simulated-session'
	client.disconnect = AsyncMock()
	client.get_me.return_value = SimpleNamespace(id=account, bot=False)
	client.send_code_request.return_value = SimpleNamespace(phone_code_hash='hash')
	return client

def message(text):
	return SimpleNamespace(sender_id=2, raw_text=text, delete=AsyncMock())

REAL_WAIT_READY = session_link.wait_ready


class Login(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.object(linking, 'attempts', {}))
		self.enterContext(patch.object(i18n, 'english_users', set()))
		self.enterContext(patch.dict(ui.user_states, clear=True))
		self.enterContext(patch.dict(ui.user_data, clear=True))
		self.screen = self.enterContext(patch.object(auth, 'send_or_edit', AsyncMock()))
		self.begin = self.enterContext(patch.object(session_manager, 'start_session', AsyncMock()))
		# R14: الجهوزية تُقاس بإشارة التفعيل لا بجدولة العامل.
		self.ready = self.enterContext(patch.object(session_link, 'wait_ready', AsyncMock(return_value=True)))

	async def asyncTearDown(self):
		await linking.close()
		await super().asyncTearDown()

	def shown(self, key, **values):
		self.assertEqual(self.screen.await_args.args[2], i18n.text(2, key, **values))

	async def press(self):
		await auth.auth_start(SimpleNamespace(sender_id=2, answer=AsyncMock()), None)

	async def send(self, text):
		event = message(text)
		with self.assertRaises(events.StopPropagation):
			await auth.auth_input(event, None)
		event.delete.assert_awaited_once()

	async def run_flow(self, client, *inputs):
		with patch.object(linking, 'make_client', return_value=client):
			await self.press()
			for text in inputs:
				await self.send(text)

	async def assert_not_linked(self):
		self.assertIsNone(await models.get_session(2))
		self.begin.assert_not_awaited()

	async def test_steps(self):
		client = fake_client()
		with patch.object(linking, 'make_client', return_value=client):
			await self.press()
			self.shown('auth.ask_phone')
			await self.send('+964 770 000 0000')
			self.shown('auth.ask_code')
			client.send_code_request.assert_awaited_once_with(phone)
			await self.send(code)
			self.shown('auth.success')
		client.sign_in.assert_awaited_once_with(phone, '56333', phone_code_hash='hash')
		self.assertEqual(await models.get_session(2), 'simulated-session')
		stored = await db.fetchone('SELECT session_string FROM sessions WHERE user_id = 2')
		self.assertTrue(stored[0].startswith(vault.prefix))
		self.begin.assert_awaited_once_with(2)
		client.log_out.assert_not_awaited()
		self.assertFalse(linking.attempts)
		self.assertIsNone(ui.get_state(2))

	async def test_linked_but_not_ready(self):
		# البند 39: نجاح الربط لا يعني جاهزية الاتصال.
		client = fake_client()
		self.begin.return_value = False
		await self.run_flow(client, phone, code)
		self.shown('auth.linked_not_ready')
		self.assertEqual(await models.get_session(2), 'simulated-session')

	async def test_wait_ready_needs_activation(self):
		# R14: العامل المجدول وحده ليس دليلاً على اتصال جاهز؛ الإشارة تُكملها التفعيل.
		import asyncio
		from managers import session_manager
		from managers import session_link
		self.enterContext(patch.multiple(session_link, ready={}))
		self.enterContext(patch.multiple(session_manager, clients={}))
		self.enterContext(patch.object(session_link, 'wait_ready', REAL_WAIT_READY))
		self.assertFalse(await session_link.wait_ready(2, 0.01))
		session_link.ready[2] = asyncio.Event()
		self.assertFalse(await session_link.wait_ready(2, 0.01))
		session_link.mark_ready(2)
		self.assertTrue(await session_link.wait_ready(2, 0.01))

	async def test_ready_timeout_shows_linked_not_ready(self):
		# R14: انتهاء مهلة الجهوزية لا يلغي بدء الجلسة، ويُعرض «مرتبط غير جاهز».
		client = fake_client()
		self.ready.return_value = False
		await self.run_flow(client, phone, code)
		self.shown('auth.linked_not_ready')
		self.begin.assert_awaited_once_with(2)
		self.ready.assert_awaited_once_with(2)
		self.assertEqual(await models.get_session(2), 'simulated-session')

	async def test_input_deleted_before_use_and_not_logged(self):
		# البند 40: الحذف فور القراءة (يتحقق منه send) ولا تظهر القيمة في السجلات.
		client = fake_client()
		client.sign_in.side_effect = OSError()
		with patch.object(linking, 'make_client', return_value=client), self.assertLogs(level='WARNING') as logs:
			await self.press()
			await self.send('+964 770 000 0000')
			await self.send('1 2 3 4 5')
		self.assertNotIn('12345', '\n'.join(logs.output))
		self.assertNotIn('9647700000000', '\n'.join(logs.output))

	async def test_two_step(self):
		client = fake_client()
		client.sign_in.side_effect = [errors.SessionPasswordNeededError(None), errors.PasswordHashInvalidError(None), None]
		await self.run_flow(client, phone, code)
		self.shown('auth.ask_two_step')
		await self.send('wrong')
		self.shown('errors.auth_two_step_invalid')
		entry = ' right one '
		await self.send(entry)
		self.shown('auth.success')
		client.sign_in.assert_awaited_with(password=entry)
		self.assertEqual(await models.get_session(2), 'simulated-session')

	async def test_wrong_code(self):
		client = fake_client()
		client.sign_in.side_effect = [errors.PhoneCodeInvalidError(None), None]
		await self.run_flow(client, phone, '1 1 1 1 1')
		self.shown('errors.auth_code_invalid')
		await self.send('٥ ٦ ٣ ٣ ٣')
		self.assertEqual(client.sign_in.await_args.args, (phone, '56333'))
		self.shown('auth.success')

	async def test_expired_code(self):
		client = fake_client()
		client.sign_in.side_effect = errors.PhoneCodeExpiredError(None)
		await self.run_flow(client, phone, code)
		self.shown('auth.code_expired')
		self.assertFalse(linking.attempts)
		await self.assert_not_linked()

	async def test_bad_phone(self):
		client = fake_client()
		await self.run_flow(client, '0770')
		self.shown('errors.auth_phone_invalid')
		self.assertEqual(ui.get_state(2), 'auth_phone')
		client.send_code_request.assert_not_awaited()
		client.send_code_request.side_effect = errors.PhoneNumberInvalidError(None)
		with patch.object(linking, 'make_client', return_value=client):
			await self.send(phone)
		self.shown('errors.auth_phone_invalid')
		self.assertFalse(linking.attempts)

	async def test_other_account(self):
		client = fake_client(account=999)
		await self.run_flow(client, phone, code)
		self.shown('auth.mismatch')
		client.log_out.assert_awaited_once()
		await self.assert_not_linked()

	async def test_flood_wait(self):
		client = fake_client()
		client.send_code_request.side_effect = errors.FloodWaitError(None, capture=30)
		await self.run_flow(client, phone)
		self.shown('auth.wait', seconds=30)
		self.assertFalse(linking.attempts)

	async def test_network_failure(self):
		client = fake_client()
		client.connect.side_effect = TimeoutError
		with self.assertLogs(level='WARNING'):
			await self.run_flow(client, phone)
		self.shown('errors.auth_generic', error='TimeoutError')
		self.assertFalse(linking.attempts)

	async def test_cancelled_by_menu_and_stop(self):
		for leave in (
			lambda: start.start_handler(SimpleNamespace(sender_id=2), None),
			lambda: session_manager.stop_session(2),
		):
			client = fake_client()
			await self.run_flow(client, phone)
			with patch.object(start, 'send_or_edit', AsyncMock()):
				await leave()
			self.assertFalse(linking.attempts)
			self.assertIsNone(ui.get_state(2))
			client.disconnect.assert_awaited()

	async def test_start_command_is_not_input(self):
		await self.press()
		event = message('/start')
		await auth.auth_input(event, None)
		event.delete.assert_not_awaited()

	async def test_button_follows_session(self):
		async def buttons():
			with patch.object(start, 'send_or_edit', AsyncMock()) as screen:
				await start.start_handler(SimpleNamespace(sender_id=2), None)
			return [button.text for row in screen.await_args.args[3] for button in row]
		self.assertIn('إضافة جلسة', await buttons())
		await self.run_flow(fake_client(), phone, code)
		labels = await buttons()
		self.assertIn('إنهاء جلسة', labels)
		self.assertNotIn('إضافة جلسة', labels)
		await self.press()
		self.shown('auth.already')

	async def test_handlers_include_message_input(self):
		bot = MagicMock()
		auth.register_auth_handlers(bot)
		builders = [call.args[1] for call in bot.add_event_handler.call_args_list]
		self.assertEqual(sum(isinstance(item, events.NewMessage) for item in builders), 1)

	async def test_real_client_options(self):
		with patch.multiple(config, API_ID=1, API_HASH='test'):
			self.assertIsInstance(linking.make_client(), TelegramClient)

	async def test_rejected_logout_order(self):
		client = fake_client(account=999)
		trace = []
		client.log_out.side_effect = lambda: trace.append('logout') or False
		client.disconnect.side_effect = lambda: trace.append('disconnect')
		await self.run_flow(client, phone, code)
		self.assertEqual(trace[:2], ['logout', 'disconnect'])
		self.shown('start.unconfirmed')
		await self.assert_not_linked()
