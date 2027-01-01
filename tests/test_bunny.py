from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch

from telethon import errors, functions

from handlers.common import start
from handlers.user import kick_all
from managers import alerts, profile, session_manager
from tests.support import Case
from utils import ui


class Bunny(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.bot = AsyncMock()
		self.enterContext(patch.object(session_manager, 'bot_client', self.bot))
		self.enterContext(patch.dict(ui.recent, clear=True))
		self.enterContext(patch.dict(alerts.next_alert, clear=True))

	async def test_silent(self):
		await ui.send_notification(2, 'sample')
		self.assertTrue(self.bot.send_message.await_args.kwargs['silent'])
		await ui.send_notification(2, 'urgent', urgent=True)
		self.assertFalse(self.bot.send_message.await_args.kwargs['silent'])

	async def test_cooldown(self):
		await ui.send_notification(2, 'test', topic='tasks.busy')
		await ui.send_notification(2, 'test', topic='tasks.busy')
		await ui.send_notification(3, 'test', topic='tasks.busy')
		await ui.send_notification(2, 'test', topic='tasks.limit')
		self.assertEqual(self.bot.send_message.await_count, 3)
		for key in ui.recent:
			ui.recent[key] = 0
		await ui.send_notification(2, 'test', topic='tasks.busy')
		self.assertEqual(self.bot.send_message.await_count, 4)

	async def test_owner(self):
		await alerts.critical('owner.session_fault', 1)
		self.bot.send_message.assert_not_awaited()
		await alerts.critical('owner.session_fault', 2)
		await alerts.critical('owner.session_fault', 3)
		self.bot.send_message.assert_awaited_once()
		call = self.bot.send_message.await_args
		self.assertEqual(call.args[0], 1)
		self.assertFalse(call.kwargs['silent'])
		self.assertNotIn('2', call.args[1])

	async def test_refresh(self):
		with patch.dict(ui.last_messages, {2:33}):
			self.bot.edit_message.side_effect = errors.MessageNotModifiedError(None)
			click = Record(sender_id=2, answer=AsyncMock())
			await start.refresh_handler(click, self.bot)
			click.answer.assert_awaited_once_with()
			self.bot.send_message.assert_not_awaited()
			self.bot.delete_messages.assert_not_awaited()

	async def test_single_report(self):
		status = AsyncMock()
		await kick_all.finish(2, status, 'done')
		status.edit.assert_awaited_once()
		self.bot.send_message.assert_not_awaited()

	async def test_profile(self):
		self.bot.get_me.return_value = Record(bot=True)
		info = Record(name='Previous', about='Custom bio', description='Keep @handle')
		current = Record(name='Bunny', about='', description='')
		self.bot.side_effect = [info, True, Record(name=''), True, current]
		await profile.sync(self.bot)
		updates = [c.args[0] for c in self.bot.await_args_list if isinstance(c.args[0], functions.bots.SetBotInfoRequest)]
		self.assertEqual([u.lang_code for u in updates], ['', 'ar'])
		for update in updates:
			self.assertEqual(update.name, 'Bunny')
			self.assertIsNone(update.about)
			self.assertIsNone(update.description)

	async def test_user_profile_untouched(self):
		self.bot.get_me.return_value = Record(bot=False)
		await profile.sync(self.bot)
		self.bot.assert_not_awaited()
