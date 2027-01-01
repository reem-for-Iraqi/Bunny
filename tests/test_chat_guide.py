from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon import TelegramClient, events, functions, types

from database import db, models
from handlers.common import guide as menu
from tests.support import Case
from utils import guide, ui
from utils import localization as i18n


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
			self.assertEqual(page.html.count('<details>'), len(guide.PUBLIC) + len(guide.directory(lang, False)))
			self.assertIn('href="#account"', page.html)
			self.assertIn('name="account"', page.html)
			self.assertNotIn('name="admin"', page.html)
			self.assertNotIn('.md)', page.html)
			self.assertNotIn('<details open>', page.html)
		self.bot.send_message.assert_not_called()

	async def test_owner_only(self):
		for action in ('manage', 'sections:ar', 'group:ar:admin', 'edit:ar:stop', 'restore:ar:stop', 'save:any'):
			await menu.handle(event(2, action), self.bot)
		self.bot.assert_not_awaited()
		ui.send_or_edit.assert_not_awaited()
		await menu.handle(event(1, 'open'), self.bot)
		self.assertIn('name="admin"', self.bot.await_args.args[0].rich_message.html)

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

	async def test_reader_nested_sections_and_visibility(self):
		from xml.etree import ElementTree
		for lang in ('ar', 'en'):
			for owner in (False, True):
				html = await guide.render(lang, owner, i18n.messages[lang]['guide'])
				tree = ElementTree.fromstring('<root>' + html + '</root>')
				groups = tree.findall('details')
				self.assertEqual(len(groups), 5 if owner else 4)
				features = tree.findall('details/details')
				self.assertEqual(len(features), 26 if owner else 19)
				self.assertTrue(all(f.find('p') is not None for f in features))
				names = [f.findtext('summary') for f in features]
				self.assertEqual(i18n.messages[lang]['lists']['create_ready'] in names, owner)
				self.assertIn(i18n.messages[lang]['settings']['keep_online'], names)
				self.assertEqual({link.get('href')[1:] for link in tree.iter('a') if link.get('href')},
					{a.get('name') for a in tree.iter('a') if a.get('name')})

	async def test_editor_uses_selected_language_and_returns_to_group(self):
		await menu.handle(event(1, 'sections:en'), self.bot)
		rows = ui.send_or_edit.await_args.args[3]
		self.assertEqual(rows[0][0].text, i18n.messages['en']['start']['settings_btn'])
		await menu.handle(event(1, 'group:en:lists'), self.bot)
		rows = ui.send_or_edit.await_args.args[3]
		self.assertIn(i18n.messages['en']['lists']['create_ready'], [r[0].text for r in rows])
		await menu.handle(event(1, 'page:en:edit'), self.bot)
		self.assertEqual(ui.send_or_edit.await_args.args[3][-1][0].type.data, b'guide:group:en:lists')
		await menu.handle(event(1, 'edit:en:edit'), self.bot)
		message = event(1, '')
		message.raw_text = 'Revised'
		with self.assertRaises(events.StopPropagation):
			await menu.receive(message, self.bot)
		await menu.handle(event(1, 'save:' + ui.get_data(1)['token']), self.bot)
		self.assertEqual(ui.send_or_edit.await_args.args[2], i18n.messages['en']['start']['lists_btn'])
		pages = await guide.pages('en', True)
		self.assertEqual(pages['edit'][1], 'Revised')
		self.assertEqual(pages['remove_list'], guide.originals('en')['remove_list'])
		self.assertEqual((await guide.pages('ar', True))['edit'], guide.originals('ar')['edit'])

	async def test_catalog_titles_do_not_replace_saved_text(self):
		await guide.save('ar', 'online', 'Existing text')
		with patch.dict(i18n.messages['ar']['settings'], keep_online='Changed'), \
				patch.dict(i18n.messages['ar']['start'], settings_btn='Group'):
			html = await guide.render('ar', False, i18n.messages['ar']['guide'])
			self.assertIn('<summary>Group</summary>', html)
			self.assertIn('<summary>Changed</summary>', html)
			self.assertIn('Existing text', html)
		await menu.handle(event(1, 'group:ar:invalid'), self.bot)
		ui.send_or_edit.assert_not_awaited()
