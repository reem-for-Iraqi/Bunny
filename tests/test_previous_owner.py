from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch

from telethon import errors, functions, types

from database import models
from handlers.user import block_transfer, previous_owner
from managers import session_manager
from tests.support import Case
from tests.test_events import notice
from tests.test_transfer_delete import Client


class Owner(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		await models.update_settings(2, block_transfer=1)
		self.msg = notice()
		self.msg.id = 9575
		self.msg.date = datetime.now(UTC)
		self.client = Client(self.msg)
		self.event = Record(client=self.client, message=self.msg, get_input_chat=AsyncMock(return_value=None))
		self.bot = AsyncMock()
		self.enterContext(patch.object(session_manager, 'bot_client', self.bot))
		self.user = types.User(9, first_name='Test', username='lab_test')
		rights = types.ChatAdminRights()
		self.before = types.ChannelParticipantSelf(2, 9, self.msg.date)
		self.former = types.ChannelParticipantCreator(9, rights)
		self.after = types.ChannelParticipantAdmin(9, 9, self.msg.date, rights)
		self.rows = [self.entry(self.before, self.client.owner), self.entry(self.former, self.after)]
		self.client.iter_admin_log = self.log

	def entry(self, before, after):
		action = types.ChannelAdminLogEventActionParticipantToggleAdmin(before, after)
		log = Record(date=self.msg.date, user_id=9, action=action)
		return Record(original=log, entities={9:self.user})

	async def log(self, *args, **kwargs):
		for item in self.rows:
			yield item

	async def run_notice(self):
		after = notice()
		after.date = self.msg.date
		after.id = self.msg.id
		after.message += '\n\u274c تم رفض النقل'
		after.reply_markup = None
		self.client.get_messages = AsyncMock(return_value=after)
		await block_transfer.check_block_transfer(self.event, 2)
		self.assertEqual(len(self.client.calls), 1)
		self.assertIsInstance(self.client.calls[0], functions.messages.GetBotCallbackAnswerRequest)

	async def test_9575(self):
		await self.run_notice()
		self.bot.send_message.assert_awaited_once()
		call = self.bot.send_message.await_args
		self.assertEqual(call.args[0], 2)
		self.assertEqual(call.args[1], 'تم رفض ملكية القناة «تجربة».')
		link, = call.kwargs['formatting_entities']
		self.assertEqual((link.offset, link.length, link.url), (21, 5, 'https://t.me/c/90/1'))
		button = call.kwargs['buttons'][0][0]
		self.assertEqual(button.type.url, 'https://t.me/lab_test')
		self.assertTrue(bytes(button))

	async def test_missing_username(self):
		self.user.username = None
		await self.run_notice()
		button = self.bot.send_message.await_args.kwargs['buttons'][0][0]
		self.assertEqual(button.type.user_id.user_id, 9)
		self.assertTrue(bytes(button))

	async def test_invalid_button(self):
		self.user.username = None
		self.bot.send_message.side_effect = [errors.BadRequestError(None, 'BUTTON_USER_INVALID'), None]
		await self.run_notice()
		self.assertEqual(self.bot.send_message.await_count, 2)
		self.assertEqual(self.bot.send_message.await_args.args[1], 'تم رفض ملكية القناة «تجربة».\nالمالك السابق: Test')
		self.assertEqual(len(self.bot.send_message.await_args.kwargs['buttons']), 1)

	def unnamed(self):
		# النتيجة تصل دائمًا، ودون زر إذا لم يُعرف المالك السابق.
		self.bot.send_message.assert_awaited_once()
		call = self.bot.send_message.await_args
		self.assertEqual((call.args[1], len(call.kwargs['buttons'])), ('تم رفض ملكية القناة «تجربة».', 1))

	async def test_unrelated(self):
		self.rows[1].original.date -= timedelta(seconds=1)
		await self.run_notice()
		self.unnamed()

	async def test_same_role(self):
		self.rows[0] = self.entry(self.client.owner, self.client.owner)
		await self.run_notice()
		self.unnamed()

	async def test_lost_access(self):
		with patch.object(previous_owner, 'search', AsyncMock(side_effect=PermissionError)):
			await self.run_notice()
		self.unnamed()

	async def test_search_before_press(self):
		original = previous_owner.search
		async def search(*args):
			self.assertFalse(self.client.calls)
			return await original(*args)
		with patch.object(previous_owner, 'search', search):
			await self.run_notice()
		self.bot.send_message.assert_awaited_once()

	async def test_lookup_none_still_rejects(self):
		with patch.object(previous_owner, 'lookup', AsyncMock(return_value=None)):
			await self.run_notice()
		self.unnamed()

	async def test_different_actor(self):
		self.rows[1].original.user_id = 42
		await self.run_notice()
		self.unnamed()
