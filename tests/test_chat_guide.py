from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon import TelegramClient, events, functions, types

from database import db, models
from handlers.common import guide as menu
from tests.support import Case
from utils import guide, localization as i18n, ui


def event(uid, action):
	return SimpleNamespace(sender_id=uid, is_private=True, data=b'guide:' + action.encode(),
		message_id=81, get_input_chat=AsyncMock(return_value=types.InputPeerSelf()), answer=AsyncMock())


class ChatGuide(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.object(ui, 'last_messages', {1: 81, 2: 81}))
		self.enterContext(patch.object(ui, 'send_or_edit', AsyncMock()))
		self.addCleanup(ui.set_state, 1, None)
		self.addCleanup(ui.set_state, 2, None)
		self.bot = AsyncMock()
		self.bot.build_reply_markup = TelegramClient.build_reply_markup

	async def test_read_edits_one_message_in_both_languages(self):
		for lang in ('ar', 'en'):
			self.enterContext(patch.object(i18n, 'english_users', {2} if lang == 'en' else set()))
			await menu.handle(event(2, 'open'), self.bot)
			request = self.bot.await_args.args[0]
			self.assertIsInstance(request, functions.messages.EditMessageRequest)
			self.assertEqual(request.id, 81)
			self.assertTrue(bytes(request))
			page = request.rich_message
			self.assertEqual(page.rtl, lang == 'ar')
			self.assertEqual(page.html.count('<details>'), len(guide.PUBLIC))
			self.assertIn('href="#stop"', page.html)
			self.assertIn('name="stop"', page.html)
			self.assertNotIn('name="advanced"', page.html)
			self.assertNotIn('.md)', page.html)
			self.assertNotIn('<details open>', page.html)
		self.bot.send_message.assert_not_called()

	async def test_owner_only(self):
		for action in ('manage', 'sections:ar', 'edit:ar:stop', 'restore:ar:stop', 'save:any'):
			await menu.handle(event(2, action), self.bot)
		self.bot.assert_not_awaited()
		ui.send_or_edit.assert_not_awaited()
		await menu.handle(event(1, 'open'), self.bot)
		self.assertIn('name="advanced"', self.bot.await_args.args[0].rich_message.html)

	async def test_preview_then_save_reset_and_replay(self):
		old = await guide.pages('en', False)
		await menu.handle(event(1, 'edit:en:stop'), self.bot)
		message = event(1, '')
		message.raw_text = 'Custom <b>text</b> with `stop`'
		with self.assertRaises(events.StopPropagation):
			await menu.receive(message, self.bot)
		self.assertIn('&lt;b&gt;text&lt;/b&gt;', self.bot.await_args.args[0].rich_message.html)
		self.assertEqual(old, await guide.pages('en', False))
		save = event(1, 'save:' + ui.get_data(1)['token'])
		await menu.handle(event(1, 'save:expired'), self.bot)
		self.assertEqual(old, await guide.pages('en', False))
		await menu.handle(save, self.bot)
		await db.init_db()
		self.assertEqual((await guide.pages('en', False))['stop'][1], message.raw_text)
		self.assertNotIn('Custom', (await guide.pages('ar', False))['stop'][1])
		await menu.handle(event(1, 'restore:en:stop'), self.bot)
		reset = event(1, 'save:' + ui.get_data(1)['token'])
		await menu.handle(reset, self.bot)
		await menu.handle(save, self.bot)
		self.assertEqual(old, await guide.pages('en', False))

	async def test_live_commands_and_escaping(self):
		for value in ('first', '<stop>&'):
			await models.update_commands(stop_keyword=value)
			await menu.handle(event(2, 'open'), self.bot)
			html = self.bot.await_args.args[0].rich_message.html
			self.assertIn('<code>' + ('first' if value == 'first' else '&lt;stop&gt;&amp;') + '</code>', html)
			self.assertNotIn('<stop>', html)

	async def test_old_database_and_overrides(self):
		await db.execute('DROP TABLE guide_overrides')
		before = await models.get_user(2)
		await db.init_db()
		self.assertEqual(before, await models.get_user(2))
		self.assertEqual(await guide.pages('ar', True), guide.originals('ar'))

	async def test_cancel_and_invalid_pages(self):
		await menu.handle(event(1, 'edit:ar:../file'), self.bot)
		self.assertIsNone(ui.get_state(1))
		await menu.handle(event(1, 'edit:ar:stop'), self.bot)
		await menu.handle(event(1, 'page:ar:stop'), self.bot)
		self.assertIsNone(ui.get_state(1))
		self.assertEqual(await guide.pages('ar', True), guide.originals('ar'))
