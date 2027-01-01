"""Exercise real handlers against temporary SQLite and an in-memory chat."""
import asyncio
import json
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch

from telethon import types

from database import db, models
from handlers.common import start
from handlers.owner import commands, member_accounts, members
from handlers.user import list_editor as editor
from handlers.user import lists, settings
from managers import list_notices, permissions
from managers import session_manager as sessions
from tests.support import Case
from utils import localization as i18n
from utils import ui


def event(uid=2, data=b'', text=''):
	return Record(sender_id=uid, data=data, answer=AsyncMock(), delete=AsyncMock(),
		message=Record(text=text, media=None))


class ScreenCase(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(chdir(self.root))
		self.enterContext(patch.multiple(ui, user_states={}, user_data={}, touched={}, last_messages={}))
		self.enterContext(patch.object(i18n, 'english_users', set()))
		self.enterContext(patch.object(permissions, 'restricted', set()))
		self.bot = AsyncMock()
		self.bot.send_message.return_value = Record(id=123)
		self.bot.edit_message.return_value = Record(id=123)
		self.start = self.enterContext(patch.object(sessions, 'start_session'))
		self.stop = self.enterContext(patch.object(sessions, 'stop_session'))
		await models.add_user(1, 'owner')

	def buttons(self):
		call = next(c for c in reversed(self.bot.mock_calls) if c[0] in ('edit_message', 'send_message'))
		return {b.type.data: b.text for row in call.kwargs['buttons'] for b in row}


class Screens(ScreenCase):
	async def test_f01_roles(self):
		admin = {b'owner_commands', b'owner_members', b'advanced_menu'}
		for uid in (1, 2):
			self.bot.reset_mock()
			await start.start_handler(event(uid), self.bot)
			buttons = self.buttons()
			self.assertEqual(admin.intersection(buttons), admin if uid == 1 else set())
			self.assertIn(b'guide:open', buttons)

	async def test_f06_pause_resume_keeps_data(self):
		await models.add_list(2, 'old', ['a'])
		await models.save_session(2, 'stub')
		await models.update_settings(2, is_active=1)
		for active, label in [(0, 'start.toggle_on_btn'), (1, 'start.toggle_off_btn')]:
			await start.toggle_script_handler(event(), self.bot)
			self.assertEqual((await models.get_settings(2))['is_active'], active)
			self.assertEqual(self.buttons()[b'toggle_script'], i18n.text(2, label))
			self.assertEqual(await models.get_session(2), 'stub')
			self.assertEqual((await models.get_lists(2))[0]['name'], 'old')
		self.start.assert_awaited_once_with(2)
		self.stop.assert_awaited_once_with(2)

	async def test_f09_refresh_reads_current_selection_and_language(self):
		await start.start_handler(event(), self.bot)
		await models.add_list(2, 'latest', ['a'])
		key = (await models.get_lists(2))[0]['list_id']
		await models.update_settings(2, active_list_id=key, language='en')
		await i18n.load_preferences()
		await start.refresh_handler(event(), self.bot)
		self.assertIn('latest', self.buttons()[b'user_lists'])
		self.assertEqual(self.buttons()[b'user_settings'], i18n.messages['en']['start']['settings_btn'])
		self.bot.edit_message.assert_awaited_once()
		self.bot.send_message.assert_awaited_once()

	async def test_f33_language_preserves_other_preferences(self):
		before = await models.get_settings(2)
		for lang in ('en', 'ar'):
			await settings.select_language(event(data=f'language_{lang}'.encode()), self.bot)
			self.assertEqual(await models.get_settings(2), dict(before, language=lang))
			self.assertEqual(i18n.language(1), 'ar')

	async def test_f34_interval_entry_and_cancel(self):
		await settings.ask_interval(event(), self.bot)
		for value in ('abc', '-50', '0', '9' * 30):
			before = await models.get_settings(2)
			await settings.set_interval(event(text=value), self.bot)
			self.assertEqual(await models.get_settings(2), before)
		original = before['interval_ms']
		await settings.set_interval(event(text='500'), self.bot)
		await settings.settings_dashboard(event(), self.bot)
		label = i18n.text(2, 'settings.interval').rstrip(':')
		self.assertEqual(self.buttons()[b'settings_interval'], f'{label}: 500ms')
		for leave in (settings.settings_dashboard, start.start_handler):
			await settings.ask_interval(event(), self.bot)
			await leave(event(), self.bot)
			await settings.set_interval(event(text='800'), self.bot)
			self.assertEqual((await models.get_settings(2))['interval_ms'], 500)
		await settings.ask_interval(event(), self.bot)
		await settings.set_interval(event(text=str(original)), self.bot)
		self.assertEqual(await models.get_settings(2), before)
		self.assertEqual(self.buttons()[b'settings_interval'], f'{label}: {original}ms')

	async def check_toggle(self, action, field, value):
		await settings.settings_dashboard(event(), self.bot)
		old = self.buttons()[action]
		before = await models.get_settings(2)
		owner = await models.get_settings(1)
		await settings.settings_toggle(event(data=action), self.bot)
		self.assertNotEqual(self.buttons()[action], old)
		db.invalidate()
		self.assertEqual(await models.get_settings(2), dict(before, **{field: value}))
		await settings.settings_toggle(event(data=action), self.bot)
		self.assertEqual(self.buttons()[action], old)
		self.assertEqual(await models.get_settings(2), before)
		self.assertEqual(await models.get_settings(1), owner)
		self.assertEqual(self.bot.edit_message.await_count, 2)
		self.bot.send_message.assert_awaited_once()

	async def test_f35_order(self):
		await models.update_settings(2, random_send=0)
		await self.check_toggle(b'settings_random', 'random_send', 1)

	async def test_repeat_list_toggle_and_order(self):
		await self.check_toggle(b'settings_repeat_list', 'repeat_list', 1)
		keys = list(self.buttons())
		self.assertEqual(keys.index(b'settings_repeat_list'), keys.index(b'settings_random') + 1)

	async def test_f36_reply_mode(self):
		await models.update_settings(2, reply_status='continuous')
		await self.check_toggle(b'settings_status', 'reply_status', 'interaction')

	async def test_f37_mute_mode(self):
		await models.update_settings(2, mute_reply=0)
		await self.check_toggle(b'settings_mute_reply', 'mute_reply', 1)

	async def check_command(self, action, updates):
		before = await models.get_commands()
		ask = event(1, f'cmd_ask_{action}'.encode())
		await commands.commands_ask(ask, self.bot)
		await commands.commands_process(event(1, text='\n'.join(updates.values())), self.bot)
		self.assertEqual(await models.get_commands(), {**before, **updates})
		await commands.commands_ask(ask, self.bot)
		for value in updates.values():
			self.assertIn(value, self.bot.edit_message.await_args.args[2])
		await commands.commands_process(event(1, text='\n'.join(before[k] for k in updates)), self.bot)
		self.assertEqual(await models.get_commands(), before)

	async def test_f38_stop_keyword_only(self):
		before = await models.get_commands()
		await self.check_command('lists', {'start_keyword': before['start_keyword'], 'stop_keyword': 'local_stop'})

	async def test_single_command(self):
		await self.check_command('delme', {'delete_me_keyword': 'local_one'})

	async def test_f39_command_pair(self):
		await self.check_command('lists', {'start_keyword': 'local_first', 'stop_keyword': 'local_second'})

	async def test_f40_conflict_is_atomic(self):
		before = await models.get_commands()
		await commands.commands_ask(event(1, b'cmd_ask_lists'), self.bot)
		for pair in ('same\nsame', 'unique\n' + before['mute_keyword']):
			await commands.commands_process(event(1, text=pair), self.bot)
			self.assertEqual(await models.get_commands(), before)
			self.assertEqual(self.bot.edit_message.await_args.args[2], i18n.text(1, 'owner.conflict'))


class Membership(ScreenCase):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.bot.get_entity.return_value = types.User(id=2, first_name='member')
		await models.add_list(2, 'kept', ['a'])
		await models.update_settings(2, language='en')

	async def manage(self, action, target=2):
		await members.member_manage(event(1, f'member_{action}_{target}'.encode()), self.bot)

	async def add(self, text):
		await members.add_member_start(event(1), self.bot)
		await members.add_member_process(event(1, text=text), self.bot)

	async def assert_preserved(self):
		self.assertEqual([r['name'] for r in await models.get_lists(2)], ['kept'])
		self.assertEqual((await models.get_settings(2))['language'], 'en')

	async def test_f10_reapprove(self):
		await self.manage('remove')
		self.assertFalse(await models.allowed(2))
		await self.add('2')
		self.assertTrue(await models.allowed(2))
		self.start.assert_awaited_once_with(2)
		await self.assert_preserved()

	async def test_f11_duplicate(self):
		for identifier, expected in [('2', 2), ('@member', '@member')]:
			self.bot.get_entity.reset_mock()
			await self.add(identifier)
			self.bot.get_entity.assert_awaited_once_with(expected)
			self.assertEqual(self.bot.edit_message.await_args.args[2], i18n.text(1, 'owner.member_exists'))
			self.assertEqual(set(self.buttons()), {b'member_add'})
			self.assertIsNone(ui.get_state(1))
			self.assertEqual(len(await models.get_all_users()), 1)
		self.start.assert_not_awaited()
		await self.assert_preserved()

	async def test_f12_pause_blocks_readd_until_resume(self):
		await self.manage('pause')
		self.stop.assert_awaited_once_with(2)
		await self.add('2')
		self.assertFalse(await models.allowed(2))
		await self.manage('resume')
		self.assertTrue(await models.allowed(2))
		await self.assert_preserved()

	async def test_f13_remove_retains_data(self):
		await self.manage('remove')
		self.stop.assert_awaited_once_with(2)
		self.assertFalse(await models.allowed(2))
		self.assertFalse(await models.get_all_users())
		await self.assert_preserved()

	async def test_f14_cancel_purge(self):
		await self.manage('purge')
		old = next(key for key in self.buttons() if key.startswith(b'member_confirm_2_'))
		self.assertEqual(set(self.buttons()), {old, b'member_show_2'})
		await self.manage('show')
		await members.member_manage(event(1, old), self.bot)
		self.assertIn(b'owner_members', self.buttons())
		await members.members_dashboard(event(1), self.bot)
		self.assertTrue(await models.allowed(2))
		await self.assert_preserved()

	async def test_purge_requires_latest_unexpired_confirmation(self):
		self.bot.gate = lambda target: asyncio.Lock()
		async def request():
			await self.manage('purge')
			return next(key for key in self.buttons() if key.startswith(b'member_confirm_2_'))
		first = await request()
		current = await request()
		with patch.object(member_accounts, 'purge_member', return_value=True) as purge:
			for key in (b'member_confirm_2', first):
				await members.member_manage(event(1, key), self.bot)
			ui.get_data(1)['expires'] = 0
			await members.member_manage(event(1, current), self.bot)
			purge.assert_not_awaited()
			valid = await request()
			for _ in range(2):
				await members.member_manage(event(1, valid), self.bot)
			purge.assert_awaited_once_with(2)

	async def test_f15_purge_only_member_data(self):
		await models.add_list(1, 'public', ['b'], is_ready=True)
		await models.add_list(1, 'own', ['c'])
		with patch.object(sessions, 'logout_client', return_value=False):
			self.assertTrue(await member_accounts.purge_member(2))
		self.assertIsNone(await models.get_user(2))
		self.assertIsNone(await models.get_settings(2))
		self.assertFalse(await models.get_lists(2))
		await self.add('2')
		self.assertEqual((await models.get_settings(2))['language'], 'ar')
		self.assertEqual((await models.get_lists(1))[0]['name'], 'own')
		self.assertEqual((await models.get_lists(2, True))[0]['name'], 'public')

	async def test_f17_owner_excluded(self):
		await members.members_dashboard(event(1), self.bot)
		self.assertNotIn(b'member_show_1', self.buttons())
		self.assertIn(b'member_show_2', self.buttons())
		for action in ('pause', 'remove', 'confirm'):
			await self.manage(action, 1)
			self.assertTrue(await models.allowed(1))
		self.stop.assert_not_awaited()


class Lists(ScreenCase):
	async def begin(self, uid=2, name='demo', shared=False):
		key = b'lists_create_ready' if shared else b'lists_custom_create'
		await editor.create_list_start(event(uid, key), self.bot)
		await editor.create_list_process(event(uid, text=name), self.bot)

	async def create(self, text='a', uid=2, shared=False):
		await self.begin(uid, shared=shared)
		await editor.create_list_process(event(uid, text=text), self.bot)
		await editor.save_list(event(uid, ui.get_data(uid)['save_button']), self.bot)
		rows = await models.get_lists(uid, shared)
		return max(r['list_id'] for r in rows)

	async def active(self):
		return (await models.get_settings(2))['active_list_id']

	async def items(self, key):
		return json.loads((await models.get_list(key, 2))['content'])

	async def media(self, ext, **flags):
		msg = event()
		msg.message = Record(text='', media=True, document=True, file=Record(ext=ext),
			sticker=flags.get('sticker'), voice=flags.get('voice'), message='caption')
		async def download(message, file):
			Path(file).write_bytes(ext.encode())
			return file
		msg.client = Record(download_media=download)
		await editor.create_list_process(msg, self.bot)
		return Path(ui.get_data(2)['items'][-1]['file_path'])

	async def test_f22_create_and_select(self):
		key = await self.create('a\n\nb')
		await lists.select_list(event(data=f'list_select_{key}'.encode()), self.bot)
		self.assertEqual(await self.active(), key)
		self.assertIsNone(await models.get_list(key, 1))
		self.assertEqual([x['content'] for x in await self.items(key)], ['a', 'b'])

	async def test_f23_shared_read_only(self):
		key = await self.create(uid=1, shared=True)
		await lists.view_ready_lists(event(), self.bot)
		select = f'list_select_{key}'.encode()
		self.assertIn(select, self.buttons())
		self.assertNotIn(b'lists_create_ready', self.buttons())
		await lists.select_list(event(data=select), self.bot)
		await lists.append_to_list_start(event(data=f'list_append_{key}'.encode()), self.bot)
		self.assertIsNone(ui.get_state(2))
		await lists.delete_list(event(data=f'list_delete_{key}'.encode()), self.bot)
		self.assertEqual(await self.active(), key)
		self.assertIsNotNone(await models.get_list(key, 1))

	async def test_f24_f30_shared_removal(self):
		key = await self.create(uid=1, shared=True)
		await models.add_user(3)
		await models.update_settings(2, active_list_id=key)
		with patch.object(list_notices, 'send_notification') as notify:
			await lists.delete_list(event(1, f'list_delete_{key}'.encode()), self.bot)
			await list_notices.close()
			notify.assert_awaited_once()
			self.assertEqual(notify.await_args.args[0], 2)
			self.assertIn('demo', notify.await_args.args[1])
		self.assertIsNone(await self.active())
		self.assertFalse(await models.get_lists(2, True))

	async def test_old_save_cannot_commit_new_draft(self):
		await self.begin()
		await editor.create_list_process(event(text='one'), self.bot)
		old = next(key for key in self.buttons() if key.startswith(b'list_save_'))
		await self.begin()
		await editor.create_list_process(event(text='two'), self.bot)
		for key in (old, b'list_save'):
			click = event(data=key)
			await editor.save_list(click, self.bot)
			click.answer.assert_awaited_once()
			self.assertEqual(ui.get_state(2), 'list_ask_content')
			self.assertFalse(await models.get_lists(2))
		current = next(key for key in self.buttons() if key.startswith(b'list_save_'))
		await editor.save_list(event(data=current), self.bot)
		self.assertEqual(len(await models.get_lists(2)), 1)

	async def test_f25_order_after_reopen(self):
		await self.begin()
		await editor.create_list_process(event(text='first'), self.bot)
		for ext in ('.jpg', '.ogg', '.webp', '.mp4', '.gif'):
			await self.media(ext, voice=ext == '.ogg', sticker=ext == '.webp')
		await editor.save_list(event(data=ui.get_data(2)['save_button']), self.bot)
		await db.init_db()
		items = await self.items((await models.get_lists(2))[0]['list_id'])
		self.assertEqual([x['type'] for x in items], ['text','media','voice','sticker','media','media'])
		self.assertEqual(items[0]['content'], 'first')
		self.assertEqual([Path(x['file_path']).read_bytes() for x in items[1:]],
			[b'.jpg', b'.ogg', b'.webp', b'.mp4', b'.gif'])

	async def test_f26_append_once(self):
		key = await self.create()
		await models.update_settings(2, active_list_id=key)
		await lists.append_to_list_start(event(data=f'list_append_{key}'.encode()), self.bot)
		await editor.create_list_process(event(text='b\nc'), self.bot)
		save = event(data=ui.get_data(2)['save_button'])
		await editor.save_list(save, self.bot)
		await editor.save_list(save, self.bot)
		self.assertEqual([x['content'] for x in await self.items(key)], ['a', 'b', 'c'])
		self.assertEqual(len(await models.get_lists(2)), 1)
		self.assertEqual(await self.active(), key)

	async def test_f27_cancel_append(self):
		key = await self.create()
		old = await self.items(key)
		await lists.append_to_list_start(event(data=f'list_append_{key}'.encode()), self.bot)
		path = await self.media('.jpg')
		self.assertTrue(path.is_file())
		await lists.view_custom_lists(event(), self.bot)
		self.assertFalse(path.exists())
		self.assertEqual(await self.items(key), old)

	async def test_f28_cancel_draft(self):
		await self.begin()
		path = await self.media('.png')
		self.assertTrue(path.exists())
		await lists.view_custom_lists(event(), self.bot)
		self.assertFalse(path.exists())
		self.assertFalse(await models.get_lists(2))

	async def test_f29_saved_media_cleanup(self):
		await self.begin()
		path = await self.media('.jpg')
		await editor.save_list(event(data=ui.get_data(2)['save_button']), self.bot)
		self.assertTrue(path.exists())
		key = (await models.get_lists(2))[0]['list_id']
		await lists.delete_list(event(data=f'list_delete_{key}'.encode()), self.bot)
		self.assertFalse(path.exists())
		self.assertFalse(await models.get_lists(2))

	async def test_active_list_and_details_show_id(self):
		for value in ('first', 'second'):
			key = await self.create(value)
			await lists.select_list(event(data=f'list_select_{key}'.encode()), self.bot)
			self.assertIn(f'#{key}', self.bot.edit_message.await_args.args[2])
			await start.start_handler(event(), self.bot)
			self.assertIn(f'#{key}', self.buttons()[b'user_lists'])
			await lists.manage_list(event(data=f'list_manage_{key}'.encode()), self.bot)
			self.assertIn(f'#{key}', self.bot.edit_message.await_args.args[2])

	async def test_f31_same_name(self):
		key = await self.create('first')
		other = await self.create('second')
		self.assertNotEqual(key, other)
		await lists.select_list(event(data=f'list_select_{key}'.encode()), self.bot)
		await lists.delete_list(event(data=f'list_delete_{other}'.encode()), self.bot)
		self.assertEqual(await self.active(), key)
		self.assertEqual((await self.items(key))[0]['content'], 'first')
		self.assertIsNone(await models.get_list(other, 2))

	async def test_f32_shared_media_reference(self):
		await self.begin()
		path = await self.media('.jpg')
		await editor.save_list(event(data=ui.get_data(2)['save_button']), self.bot)
		first = (await models.get_lists(2))[0]['list_id']
		await models.add_list(2, 'other', await self.items(first))
		await models.remove_list(first, 2)
		self.assertEqual(path.read_bytes(), b'.jpg')
		await models.remove_list((await models.get_lists(2))[0]['list_id'], 2)
		self.assertFalse(path.exists())

	async def test_f22_parallel_users(self):
		await asyncio.gather(self.create('owner', 1), self.create('member', 2))
		for uid, name in [(1, 'owner'), (2, 'member')]:
			rows = await models.get_lists(uid)
			self.assertEqual(len(rows), 1)
			self.assertEqual(json.loads(rows[0]['content'])[0]['content'], name)


class PolicyAndGuide(ScreenCase):
	async def test_f19_revoke_between_draft_and_save(self):
		from telethon import events

		from managers import access
		await models.add_list(2, 'kept', ['first'])
		await editor.create_list_start(event(), self.bot)
		await editor.create_list_process(event(text='draft'), self.bot)
		await editor.create_list_process(event(text='second'), self.bot)
		permissions.restricted.add('create_list')
		save = event(data=ui.get_data(2)['save_button'])
		save.is_private = True
		with patch.object(permissions.ui, 'send_notification') as warn, self.assertRaises(events.StopPropagation):
			await access.check(save)
		save.answer.assert_awaited_once()
		warn.assert_awaited_once()
		self.assertEqual([r['name'] for r in await models.get_lists(2)], ['kept'])

	async def test_f20_readded_member_inherits_policy(self):
		with patch('handlers.user.client_events.refresh_hooks'):
			await permissions.toggle('create_list')
			await members.member_manage(event(1, b'member_remove_2'), self.bot)
			await models.add_user(2)
			permissions.restricted.clear()
			await permissions.load()
			self.assertFalse(permissions.allowed(2, 'create_list'))
			self.assertTrue(permissions.allowed(2, 'ready'))
			self.assertTrue(permissions.allowed(1, 'create_list'))
			await permissions.toggle('create_list')
			self.assertTrue(permissions.allowed(2, 'create_list'))

	async def test_f23_stale_shared_selection(self):
		await models.add_list(1, 'public', ['test'], is_ready=True)
		await models.add_list(2, 'private', ['kept'])
		own = (await models.get_lists(2))[0]['list_id']
		await models.update_settings(2, active_list_id=own)
		await lists.view_ready_lists(event(), self.bot)
		button = next(key for key in self.buttons() if key.startswith(b'list_select_'))
		permissions.restricted.add('ready')
		with patch.object(ui, 'send_notification') as notice:
			await lists.select_list(event(data=button), self.bot)
		notice.assert_awaited_once()
		self.assertEqual((await models.get_settings(2))['active_list_id'], own)

	async def test_f83_f84_arabic_preview_cancel_save_reset(self):
		from telethon import TelegramClient, events

		from handlers.common import guide as menu
		from tests.test_chat_guide import event as click
		from utils import guide
		self.bot.build_reply_markup = TelegramClient.build_reply_markup
		ui.last_messages[1] = 81
		original = await guide.pages('ar', False)
		other = await guide.pages('en', False)
		for cancel in (True, False):
			await menu.handle(click(1, 'edit:ar:language'), self.bot)
			msg = click(1, '')
			msg.raw_text = 'تجربة الدليل'
			with self.assertRaises(events.StopPropagation):
				await menu.receive(msg, self.bot)
			self.assertIn(msg.raw_text, self.bot.await_args.args[0].rich_message.html)
			self.assertEqual(await guide.pages('ar', False), original)
			save = click(1, 'save:' + ui.get_data(1)['token'])
			if cancel:
				await menu.handle(click(1, 'page:ar:language'), self.bot)
			await menu.handle(save, self.bot)
			if cancel:
				self.assertEqual(await guide.pages('ar', False), original)
		self.assertEqual((await guide.pages('ar', False))['language'][1], msg.raw_text)
		self.assertEqual(await guide.pages('en', False), other)
		await menu.handle(click(1, 'restore:ar:language'), self.bot)
		await menu.handle(click(1, 'save:' + ui.get_data(1)['token']), self.bot)
		self.assertEqual(await guide.pages('ar', False), original)


class Navigation(ScreenCase):
	async def test_f87_dashboard_colors_and_labels(self):
		await models.save_session(2, 'fixture')
		for language in ('ar', 'en'):
			i18n.remember(2, language)
			with self.subTest(language=language):
				await start.start_handler(event(), self.bot)
				rows = self.bot.mock_calls[-1].kwargs['buttons']
				buttons = {button.type.data: button for row in rows for button in row}
				self.assertTrue(buttons[b'guide:open'].style.bg_primary)
				self.assertTrue(buttons[b'user_logout'].style.bg_danger)
				self.assertEqual(buttons[b'guide:open'].text, i18n.text(2, 'guide.title'))
				self.assertEqual(buttons[b'user_logout'].text, i18n.text(2, 'start.logout_btn'))
				self.assertTrue(all(button.text.strip() for button in buttons.values()))

	async def test_f88_back_one_level(self):
		await start.start_handler(event(), self.bot)
		for language in ('ar', 'en'):
			i18n.remember(2, language)
			for action, handler in [(b'language_menu', settings.select_language),
					(b'settings_interval', settings.ask_interval)]:
				with self.subTest(language=language, action=action):
					await settings.settings_dashboard(event(), self.bot)
					self.assertIn(action, self.buttons())
					await handler(event(data=action), self.bot)
					self.assertEqual(self.buttons()[b'user_settings'], i18n.text(2, 'settings.back'))
					await settings.settings_dashboard(event(data=b'user_settings'), self.bot)
					self.assertIsNone(ui.get_state(2))
					self.assertEqual(self.buttons()[b'main_menu'], i18n.text(2, 'settings.back'))
		self.bot.send_message.assert_awaited_once()
		self.assertTrue(all(c.args[:2] == (2, 123) for c in self.bot.edit_message.await_args_list))
		self.bot.delete_messages.assert_not_awaited()

	async def test_f88_fallback_preserves_notifications(self):
		self.bot.send_message.side_effect = [Record(id=31), Record(id=32), Record(id=33)]
		await start.start_handler(event(), self.bot)
		with patch.object(sessions, 'bot_client', self.bot):
			await ui.send_notification(2, 'fixture')
		self.assertEqual(ui.last_messages[2], 31)
		self.bot.edit_message.side_effect = RuntimeError('unavailable')
		await settings.settings_dashboard(event(), self.bot)
		self.assertEqual(ui.last_messages[2], 33)
		self.bot.delete_messages.assert_awaited_once_with(2, 31)
