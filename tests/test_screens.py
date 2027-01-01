"""Complete screens: exact text, button order, colour, formatting mode and navigation state."""
import asyncio
import time
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, Mock, patch

from telethon import errors, events, types

import config
from database import archive, models
from handlers.common import guide as guide_screen
from handlers.common import start
from handlers.owner import advanced, advanced_view, backup_job, commands, member_accounts, members, restore_screen
from handlers.user import lists, settings
from handlers.user.report import REPORT_COMMENT, REPORT_LINKS, REPORT_REASON, flow, targets, task
from managers import backups, health, list_notices, permissions, recovery
from managers import process_manager as jobs
from managers import session_manager as sessions
from tests.test_functional_ui import ScreenCase as FunctionalScreen
from tests.test_functional_ui import event
from utils import guide, ui
from utils import localization as i18n


def t(uid, key, **values):
	return i18n.text(uid, key, **values)


def data_of(rows):
	return [[button.type.data for button in row] for row in rows]


def colours(rows):
	"""Which buttons carry a colour, by their data."""
	found = {}
	for row in rows:
		for button in row:
			for name in ('bg_danger', 'bg_success', 'bg_primary'):
				if getattr(getattr(button, 'style', None), name, None):
					found[button.type.data] = name
	return found


class ScreenCase(FunctionalScreen):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.object(permissions, 'member_restricted', set()))
		self.enterContext(patch.object(ui, 'last_owners', {}))

	def shown(self):
		call = next(c for c in reversed(self.bot.mock_calls) if c[0] in ('edit_message', 'send_message'))
		return call.args[-1], call.kwargs['buttons'], call.kwargs

	def rows(self):
		return data_of(self.shown()[1])

	def text(self):
		return self.shown()[0]


class Dashboard(ScreenCase):
	async def test_visitor_sees_only_the_contact_message(self):
		await start.start_handler(event(9), self.bot)
		self.assertEqual(self.text(), t(9, 'start.no_membership'))
		self.assertNotIn(b'user_settings', str(self.shown()[1]).encode())

	async def test_member_dashboard_in_each_account_state(self):
		tail = [[b'mute_dashboard'], [b'guide:open'], [b'refresh_dashboard']]
		head = [[b'user_settings'], [b'user_lists']]
		await start.start_handler(event(), self.bot)
		self.assertEqual(self.rows(), head + [[b'user_auth']] + tail)
		self.assertEqual(self.text(), f"**{t(2, 'start.user_dashboard')}**")
		await models.save_session(2, 'stub')
		linked = [[b'mute_dashboard'], [b'report_start'], [b'guide:open'], [b'refresh_dashboard']]
		for active, colour in ((1, {b'user_logout': 'bg_danger', b'toggle_script': 'bg_danger', b'guide:open': 'bg_primary'}),
				(0, {b'user_logout': 'bg_danger', b'guide:open': 'bg_primary'})):
			await models.update_settings(2, is_active=active)
			await start.start_handler(event(), self.bot)
			self.assertEqual(self.rows(), head + [[b'user_logout'], [b'toggle_script']] + linked)
			self.assertEqual(colours(self.shown()[1]), colour)
		with patch.object(start, 'pending', AsyncMock(return_value=True)):
			await start.start_handler(event(), self.bot)
			self.assertEqual(self.rows(), head + [[b'user_logout']] + linked)
			self.assertEqual(self.buttons()[b'user_logout'], t(2, 'start.recheck'))
			before = await models.get_settings(2)
			await start.toggle_script_handler(event(), self.bot)
			self.assertEqual(await models.get_settings(2), before)
		self.start.assert_not_awaited()
		self.stop.assert_not_awaited()

	async def test_stop_button_appears_with_work_and_ends_it(self):
		for uid, key in ((2, 'start.stop_all_btn'), (1, 'advanced.mine')):
			await jobs.start(uid, 5, 'send', asyncio.Event().wait())
			await start.start_handler(event(uid), self.bot)
			self.assertEqual(self.buttons()[b'stop_all_processes'], t(uid, key))
			self.assertEqual(colours(self.shown()[1])[b'stop_all_processes'], 'bg_danger')
			click = event(uid)
			await start.stop_all_handler(click, self.bot)
			click.answer.assert_awaited_once_with()
			self.assertFalse(jobs.has_processes(uid))
			self.assertNotIn(b'stop_all_processes', self.buttons())

	async def test_typed_command_opens_a_fresh_dashboard(self):
		await start.start_handler(event(), self.bot)
		await start.start_handler(event(), self.bot)
		self.assertEqual(self.bot.send_message.await_count, 1)
		typed = events.NewMessage.Event(types.Message(5, types.PeerUser(2), message='/start'))
		await start.start_handler(typed, self.bot)
		self.assertEqual(self.bot.send_message.await_count, 2)

	async def test_toggle_needs_a_linked_account_and_keeps_the_panel(self):
		await start.toggle_script_handler(event(), self.bot)
		self.assertFalse(self.bot.mock_calls)
		await models.save_session(2, 'stub')
		await models.update_settings(2, is_active=1)
		ui.last_messages[2] = 44
		self.stop.side_effect = lambda uid: ui.last_messages.pop(uid)
		click = event()
		await start.toggle_script_handler(click, self.bot)
		click.answer.assert_awaited_once_with()
		self.assertEqual(self.bot.edit_message.await_args.args[1], 44)
		self.bot.send_message.assert_not_awaited()

	async def test_notification_close_ignores_a_missing_message(self):
		click = event()
		click.delete.side_effect = OSError
		await start.close_notif_handler(click, self.bot)
		click.delete.assert_awaited_once_with()


class Settings(ScreenCase):
	base = [[b'language_menu'], [b'settings_interval'], [b'settings_random'], [b'settings_repeat_list'], [b'settings_status'], [b'settings_mute_reply']]
	tail = [[b'settings_block_transfer'], [b'settings_warnings'], [b'settings_keep_online'], [b'main_menu']]

	async def test_every_value_is_shown_as_stored(self):
		for on in (0, 1):
			await models.update_settings(2, random_send=on, reply_status='continuous' if on else 'interaction', repeat_list=on, mute_reply=on, keep_online=on)
			ui.set_state(2, 'settings_interval')
			await settings.settings_dashboard(event(), self.bot)
			self.assertIsNone(ui.get_state(2))
			self.assertEqual(self.rows(), self.base + self.tail)
			shown = self.buttons()
			for data, title, value in ((b'settings_random', 'settings.random', 'settings.random_' + ('on' if on else 'off')),
					(b'settings_status', 'settings.reply_status', 'settings.status_' + ('continuous' if on else 'interaction')),
					(b'settings_repeat_list', 'permissions.repeat_list', 'settings.' + ('enabled' if on else 'disabled')),
					(b'settings_mute_reply', 'settings.mute_reply', 'settings.mute_reply_' + ('on' if on else 'off')),
					(b'settings_keep_online', 'settings.keep_online', 'settings.keep_online_' + ('on' if on else 'off'))):
				self.assertEqual(shown[data], f'{t(2, title)}: {t(2, value)}')
		self.assertEqual(self.text(), t(2, 'settings.title') + '\n' + t(2, 'settings.risk'))
		permissions.member_restricted.add((2, 'repeat_list'))
		await models.save_session(2, 'stub')
		await settings.settings_dashboard(event(), self.bot)
		self.assertTrue(self.buttons()[b'settings_repeat_list'].endswith(t(2, 'settings.disabled')))
		self.assertEqual(self.rows(), self.base + [[b'monitor_dashboard']] + self.tail)

	async def test_revoked_options_cannot_be_enabled(self):
		await models.update_settings(2, reply_status='interaction', repeat_list=0)
		before = await models.get_settings(2)
		permissions.member_restricted.update(((2, 'send'), (2, 'repeat_list')))
		with patch.object(ui, 'send_notification', AsyncMock()):
			for data in (b'settings_status', b'settings_repeat_list'):
				click = event(data=data)
				await settings.settings_toggle(click, self.bot)
				click.answer.assert_awaited_once_with()
		self.assertEqual(await models.get_settings(2), before)
		self.assertFalse(self.bot.mock_calls)
		permissions.member_restricted.clear()
		permissions.member_restricted.add((2, 'interaction'))
		await settings.settings_toggle(event(data=b'settings_status'), self.bot)
		self.assertEqual((await models.get_settings(2))['reply_status'], 'continuous')

	async def test_mute_reply_change_drops_waiting_replies(self):
		with patch('handlers.user.mute_incoming.clear_queues', AsyncMock()) as clear:
			await settings.settings_toggle(event(data=b'settings_mute_reply'), self.bot)
		clear.assert_awaited_once_with(2)

	async def test_keep_online_uses_the_live_account_or_starts_it(self):
		with patch.object(sessions, 'get_client', AsyncMock(return_value='client')) as get, patch.object(settings.keep_online, 'start') as begin, \
				patch.object(settings.keep_online, 'stop', AsyncMock()) as end:
			await settings.settings_toggle(event(data=b'settings_keep_online'), self.bot)
			begin.assert_called_once_with(2)
			await settings.settings_toggle(event(data=b'settings_keep_online'), self.bot)
			end.assert_awaited_once_with(2)
			get.return_value = None
			await models.update_settings(2, is_active=0)
			await settings.settings_toggle(event(data=b'settings_keep_online'), self.bot)
			self.start.assert_not_awaited()
			await models.update_settings(2, is_active=1, keep_online=0)
			await settings.settings_toggle(event(data=b'settings_keep_online'), self.bot)
			self.start.assert_awaited_once_with(2)
			begin.assert_called_once_with(2)

	async def test_interval_limits_and_navigation(self):
		await settings.ask_interval(event(), self.bot)
		self.assertEqual((self.text(), self.rows()), (t(2, 'settings.interval_prompt'), [[b'user_settings']]))
		for value, stored in (('49', None), ('50', 50), ('1800000', 1800000), ('1800001', None), ('9223372036854775808', None), ('-5', None), ('سريع', None), ('٢٠٠', 200)):
			ui.set_state(2, 'settings_interval')
			await models.update_settings(2, interval_ms=300)
			typed = event(text=f' {value} ')
			await settings.set_interval(typed, self.bot)
			typed.delete.assert_awaited_once_with()
			self.assertEqual((await models.get_settings(2))['interval_ms'], stored or 300, value)
			if stored is None:
				key = 'errors.invalid_input' if value == 'سريع' else 'settings.interval_range'
				self.assertEqual((self.text(), self.rows()), (t(2, key), [[b'user_settings']]))
				self.assertEqual(ui.get_state(2), 'settings_interval')
			else:
				self.assertIsNone(ui.get_state(2))
		typed = event(text='500')
		await settings.set_interval(typed, self.bot)
		typed.delete.assert_not_awaited()

	async def test_language_menu_and_warnings(self):
		ui.set_state(2, 'settings_interval')
		await settings.select_language(event(data=b'language_menu'), self.bot)
		self.assertIsNone(ui.get_state(2))
		self.assertEqual((self.text(), self.rows()), (t(2, 'settings.choose'), [[b'language_ar', b'language_en'], [b'user_settings']]))
		count = len(self.bot.mock_calls)
		await settings.select_language(event(data=b'language_xx'), self.bot)
		self.assertEqual(len(self.bot.mock_calls), count)
		await settings.select_language(event(data=b'language_en'), self.bot)
		self.assertEqual(self.text().split('\n')[0], i18n.messages['en']['settings']['title'])
		await settings.warnings(event(), self.bot)
		self.assertEqual((self.text(), self.rows()), (t(2, 'settings.warning') + '\n\n' + t(2, 'settings.warning_note'), [[b'user_settings']]))


class Lists(ScreenCase):
	async def add(self, name, items=('a',), uid=2, ready=0):
		await models.add_list(uid, name, list(items), is_ready=ready)
		return max(row['list_id'] for row in await models.get_lists(uid, include_ready=bool(ready)))

	async def test_main_screen_and_missing_active_list(self):
		await models.update_settings(2, active_list_id=999, interval_ms=300)
		ui.set_state(2, 'list_ask_name')
		await lists.lists_dashboard(event(), self.bot)
		self.assertIsNone(ui.get_state(2))
		self.assertEqual((self.text(), self.rows()), (t(2, 'lists.title'), [[b'lists_ready'], [b'lists_custom'], [b'main_menu']]))
		stored = await models.get_settings(2)
		self.assertEqual((stored['active_list_id'], stored['interval_ms']), (None, 300))
		key = await self.add('**x**')
		await models.update_settings(2, active_list_id=key)
		await lists.lists_dashboard(event(), self.bot)
		self.assertIn(f'#{key} · **x**', self.text())
		self.assertIsNone(self.shown()[2]['parse_mode'])

	async def test_newest_first_and_only_duplicates_show_details(self):
		first, second, third = [await self.add(name, items) for name, items in (('same', 'ab'), ('other', 'a'), ('same', 'abc'))]
		await lists.view_custom_lists(event(), self.bot)
		self.assertEqual(self.rows(), [[b'lists_custom_create'], *[[f'list_manage_{key}'.encode()] for key in (third, second, first)], [b'user_lists']])
		shown = self.buttons()
		self.assertEqual(shown[f'list_manage_{second}'.encode()], 'other')
		self.assertEqual(shown[f'list_manage_{third}'.encode()], f"#{third} · same · {t(2, 'lists.count', count=3)}")
		damaged = [dict(list_id=1, name='a', content='{'), dict(list_id=2, name='a', content=None)]
		self.assertEqual([row[0].text for row in lists.list_buttons(2, damaged, 'x')], [f"#{key} · a · {t(2, 'lists.count', count='?')}" for key in (2, 1)])

	async def test_shared_lists_offer_editing_to_the_owner_only(self):
		key = await self.add('shared', uid=1, ready=1)
		for uid, expected in ((2, [[f'list_select_{key}'.encode()], [b'user_lists']]),
				(1, [[b'lists_create_ready'], [f'list_manage_{key}'.encode()], [b'user_lists']])):
			ui.set_state(uid, 'list_ask_name')
			await lists.view_ready_lists(event(uid), self.bot)
			self.assertEqual((self.rows(), self.text()), (expected, t(uid, 'lists.choose_ready')))
			self.assertIsNone(ui.get_state(uid))
		self.bot.reset_mock()
		for action, name in ((lists.manage_list, 'manage'), (lists.append_to_list_start, 'append'), (lists.delete_list, 'delete')):
			await action(event(2, f'list_{name}_{key}'.encode()), self.bot)
		self.assertFalse(self.bot.mock_calls)
		self.assertTrue(await models.get_list(key, 1))

	async def test_manage_append_and_return_targets(self):
		custom, shared = await self.add('mine', 'ab', uid=1), await self.add('ours', uid=1, ready=1)
		for key, back, count, ready in ((custom, b'lists_custom', 2, 0), (shared, b'lists_ready', 1, 1)):
			await lists.manage_list(event(1, f'list_manage_{key}'.encode()), self.bot)
			self.assertEqual(self.rows(), [[f'list_{name}_{key}'.encode()] for name in ('select', 'append', 'items', 'delete')] + [[back]])
			self.assertIsNone(self.shown()[2]['parse_mode'])
			await lists.append_to_list_start(event(1, f'list_append_{key}'.encode()), self.bot)
			self.assertEqual(self.text(), t(1, 'lists.ask_content') + '\n\n' + t(1, 'lists.count', count=count))
			self.assertEqual(ui.get_state(1), 'list_ask_content')
			draft = ui.get_data(1)
			self.assertEqual((draft['list_id'], draft['is_append'], draft['is_ready'], len(draft['items'])), (key, True, ready, count))

	async def test_choosing_a_list(self):
		first, second = await self.add('a'), await self.add('b')
		shared = await self.add('s', uid=1, ready=1)
		with patch.object(lists, 'clear_queues', AsyncMock()) as clear:
			await lists.select_list(event(data=f'list_select_{first}'.encode()), self.bot)
			clear.assert_not_awaited()
			await lists.select_list(event(data=f'list_select_{first}'.encode()), self.bot)
			clear.assert_not_awaited()
			await lists.select_list(event(data=f'list_select_{second}'.encode()), self.bot)
			clear.assert_awaited_once_with(2, first)
			await lists.select_list(event(data=b'list_select_999'), self.bot)
			self.assertEqual((await models.get_settings(2))['active_list_id'], second)
			permissions.member_restricted.add((2, 'ready'))
			click = event(data=f'list_select_{shared}'.encode())
			with patch.object(ui, 'send_notification', AsyncMock()):
				await lists.select_list(click, self.bot)
			click.answer.assert_awaited_once_with()
			self.assertEqual((await models.get_settings(2))['active_list_id'], second)
			permissions.member_restricted.clear()
			await lists.select_list(click, self.bot)
			self.assertEqual((await models.get_settings(2))['active_list_id'], shared)

	async def test_deleting_stops_only_its_own_work(self):
		key, shared = await self.add('mine', uid=1), await self.add('ours', uid=1, ready=1)
		for uid, chat, used in ((1, 1, key), (2, 1, shared), (2, 2, key + 100)):
			await jobs.start(uid, chat, 'send', asyncio.Event().wait())
			jobs.process_for(uid, chat).list_id = used
		with patch.object(list_notices, 'start') as notice, patch.object(lists, 'clear_queues', AsyncMock()) as clear, \
				patch.object(jobs, 'send_notification', AsyncMock()):
			await lists.delete_list(event(1, f'list_delete_{key}'.encode()), self.bot)
			clear.assert_awaited_once_with(list_id=key)
			self.assertEqual(self.text(), t(1, 'lists.custom_lists'))
			self.assertEqual([jobs.is_running(*pair) for pair in ((1, 1), (2, 1), (2, 2))], [False, True, True])
			await lists.delete_list(event(1, f'list_delete_{shared}'.encode()), self.bot)
			self.assertEqual(self.text(), t(1, 'lists.choose_ready'))
			self.assertEqual([jobs.is_running(*pair) for pair in ((2, 1), (2, 2))], [False, True])
		self.assertEqual([call.args[0] for call in notice.call_args_list], [None, 'ours'])


class Commands(ScreenCase):
	async def test_owner_screens(self):
		ui.set_state(1, 'cmds_edit_mute')
		await commands.commands_dashboard(event(1), self.bot)
		self.assertIsNone(ui.get_state(1))
		home = ['lists', 'repeat', 'mute', 'symbols', 'mention', 'kickall']
		self.assertEqual(self.rows(), [[f'cmd_ask_{name}'.encode()] for name in home] + [[b'cmd_deletes'], [b'main_menu']])
		ui.set_state(1, 'cmds_edit_delete')
		await commands.deletes_dashboard(event(1), self.bot)
		deletes = ['delete', 'deluser', 'delrange', 'delme', 'delexclude']
		self.assertEqual((self.text(), self.rows(), ui.get_state(1)), (t(1, 'owner.deletes_title'), [[f'cmd_ask_{name}'.encode()] for name in deletes] + [[b'owner_commands']], None))
		self.assertEqual(sorted(home + deletes), sorted(commands.COMMANDS))
		stored = await models.get_commands()
		for name, fields in commands.COMMANDS.items():
			await commands.commands_ask(event(1, f'cmd_ask_{name}'.encode()), self.bot)
			self.assertEqual(ui.get_state(1), 'cmds_edit_' + name)
			labels = [t(1, 'owner.field_' + field) for field in fields] if len(fields) > 1 else [t(1, 'owner.cmd_btn_' + name)]
			self.assertEqual(self.text(), t(1, 'owner.ask_cmd_' + name) + '\n\n' + t(1, 'owner.current') + ':\n'
				+ '\n'.join(f"{label}: {stored[field] or ''}" for label, field in zip(labels, fields, strict=True)))
			self.assertEqual(self.rows(), [[b'cmd_deletes' if name in deletes else b'owner_commands']])

	async def test_members_and_unknown_actions_are_refused(self):
		before = await models.get_commands()
		for uid, data in ((2, b'cmd_ask_mute'), (1, b'cmd_ask_other')):
			await commands.commands_ask(event(uid, data), self.bot)
			self.assertIsNone(ui.get_state(uid))
		await commands.commands_dashboard(event(2), self.bot)
		await commands.deletes_dashboard(event(2), self.bot)
		for uid, state in ((2, 'cmds_edit_delete'), (1, 'cmds_edit_other'), (1, 'member_add'), (1, None)):
			ui.set_state(uid, state)
			typed = event(uid, text='word')
			await commands.commands_process(typed, self.bot)
			typed.delete.assert_not_awaited()
		ui.set_state(1, 'cmds_edit_delete')
		typed = event(1, text='word')
		typed.message.fwd_from = object()
		await commands.commands_process(typed, self.bot)
		self.assertFalse(self.bot.mock_calls)
		self.assertEqual(await models.get_commands(), before)

	async def test_input_shapes_and_overlap_warning(self):
		ui.set_state(1, 'cmds_edit_mute')
		for text in ('one', 'one\n\n', 'one\ntwo\nthree', ''):
			typed = event(1, text=text)
			await commands.commands_process(typed, self.bot)
			typed.delete.assert_awaited_once_with()
			self.assertEqual(self.text(), t(1, 'errors.invalid_input') + '\n' + t(1, 'owner.ask_cmd_mute'))
			self.assertEqual((self.rows(), ui.get_state(1)), ([[b'owner_commands']], 'cmds_edit_mute'))
		await commands.commands_process(event(1, text=' one \n two '), self.bot)
		stored = await models.get_commands()
		self.assertEqual((stored['mute_keyword'], stored['unmute_keyword'], ui.get_state(1)), ('one', 'two', None))
		ui.set_state(1, 'cmds_edit_symbols')
		await commands.commands_process(event(1, text='*\n**'), self.bot)
		self.assertEqual((self.text(), self.rows(), ui.get_state(1)), ('تم الحفظ.\nأمر البداية: *\nأمر النهاية: **\n\n' + t(1, 'owner.overlap'), [[b'owner_commands']], None))
		self.assertEqual((await models.get_commands())['prefix_symbol'], '*')


class Members(ScreenCase):
	async def test_list_marks_restricted_members_only(self):
		await models.add_user(3, '')
		permissions.member_restricted.add((3, 'send'))
		await members.members_dashboard(event(1), self.bot)
		self.assertEqual(self.rows(), [[b'member_show_2'], [b'member_reset_3'], [b'member_add'], [b'main_menu']])
		self.assertEqual(colours(self.shown()[1]), {b'member_reset_3': 'bg_danger'})
		self.assertEqual((self.buttons()[b'member_show_2'], self.buttons()[b'member_reset_3']), ('1 - member', '2 - 3'))
		self.assertEqual((ui.get_state(1), ui.get_data(1)), ('members_dashboard', dict(resettable={3})))

	async def test_reset_only_from_the_current_list_screen(self):
		permissions.member_restricted.update(((2, 'send'), (2, 'kick')))
		with patch.object(permissions, 'clear_member', AsyncMock()) as clear:
			for state, resettable, message in ((None, {2}, 123), ('members_dashboard', set(), 123), ('members_dashboard', {2}, 99)):
				ui.set_state(1, state, dict(resettable=resettable))
				ui.last_messages[1] = 123
				click = event(1, b'member_reset_2')
				click.message_id = message
				await members.member_manage(click, self.bot)
				clear.assert_not_awaited()
			ui.set_state(1, 'members_dashboard', dict(resettable={2}))
			click = event(1, b'member_reset_2')
			click.message_id = 123
			await members.member_manage(click, self.bot)
			clear.assert_awaited_once_with(2)

	async def test_card_and_purge_question(self):
		for paused, action in ((0, b'member_pause_2'), (1, b'member_resume_2')):
			await models.db.execute('UPDATE users SET is_paused=? WHERE user_id=2', (paused,))
			await members.member_manage(event(1, b'member_show_2'), self.bot)
			self.assertEqual((self.text(), self.rows()), ('إدارة العضوية: member', [[b'member_remove_2'], [b'member_purge_2'], [action], [b'member_perms_2'], [b'owner_members']]))
			self.assertEqual(colours(self.shown()[1]), {b'member_remove_2': 'bg_danger', b'member_purge_2': 'bg_danger'})
		with patch.object(members, 'time', Record(monotonic=lambda: 100)):
			await members.member_manage(event(1, b'member_purge_2'), self.bot)
		token = ui.get_data(1)['token']
		self.assertRegex(token, r'^[0-9a-f]{24}$')
		self.assertEqual(self.rows(), [[f'member_confirm_2_{token}'.encode()], [b'member_show_2']])
		self.assertEqual(self.text(), 'حذف بيانات member نهائيًا؟ اللي ينحذف ما يرجع.')
		mark, = self.shown()[2]['formatting_entities']
		self.assertEqual((mark.offset, mark.length, mark.user_id.user_id), (11, 6, 2))
		self.assertEqual(ui.get_data(1)['expires'], 160)
		self.assertEqual(colours(self.shown()[1]), {f'member_confirm_2_{token}'.encode(): 'bg_danger'})

	async def test_refused_or_missing_name_still_shows_the_member(self):
		self.bot.edit_message.side_effect = errors.BadRequestError(None, 'USER_ID_INVALID')
		self.bot.send_message.side_effect = [errors.BadRequestError(None, 'USER_ID_INVALID'), Record(id=5)]
		await members.member_manage(event(1, b'member_perms_2'), self.bot)
		first, second = self.bot.send_message.await_args_list
		self.assertEqual((first.args[1], second.args[1]), ('صلاحيات member، اضغط الميزة لتغييرها:',) * 2)
		self.assertEqual((len(first.kwargs['formatting_entities']), second.kwargs['parse_mode'], first.kwargs['buttons']), (1, None, second.kwargs['buttons']))
		self.bot.send_message.side_effect = errors.BadRequestError(None, 'x')
		with self.assertRaises(errors.BadRequestError):
			await ui.show_linked(event(1), self.bot, 'plain')
		await models.db.execute('UPDATE users SET username=NULL WHERE user_id=2')
		self.assertEqual(await members.member_name(2), '2')

	async def test_individual_permission_screen(self):
		permissions.restricted.add('kick')
		self.enterContext(patch.object(permissions, 'loaded_store', None))
		await permissions.set_member(2, 'send', True)
		await members.member_manage(event(1, b'member_perms_2'), self.bot)
		shown = self.buttons()
		self.assertEqual([len(row) for row in self.shown()[1][:-1]][:3], [2, 2, 2])
		self.assertEqual(set(shown), {f'member_perm_2_{name}'.encode() for name in permissions.FEATURES} | {b'member_show_2'})
		self.assertEqual(shown[b'member_perm_2_send'], t(1, 'permissions.send') + ' \u2717')
		self.assertEqual(shown[b'member_perm_2_kick'], t(1, 'permissions.kick') + ' \u2713 · ' + t(1, 'owner.perms_central'))
		await members.member_manage(event(1, b'member_perm_2_repeat_list'), self.bot)
		self.assertIn((2, 'repeat_list'), permissions.member_restricted)
		before = set(permissions.member_restricted)
		await members.member_manage(event(1, b'member_perm_2_unknown'), self.bot)
		self.assertEqual(permissions.member_restricted, before)
		self.bot.reset_mock()
		await members.member_permissions(event(2), self.bot, 2)
		await members.member_manage(event(2, b'member_perm_2_send'), self.bot)
		self.assertFalse(self.bot.mock_calls)
		self.assertEqual(permissions.member_restricted, before)

	async def test_owner_and_removed_members_are_not_targets(self):
		await models.db.execute('UPDATE users SET is_approved=0 WHERE user_id=2')
		for target in (1, 2, 77):
			await members.member_manage(event(1, f'member_pause_{target}'.encode()), self.bot)
			self.assertEqual(self.text(), t(1, 'start.manage_members_btn'))
		self.stop.assert_not_awaited()

	async def test_new_member_name_falls_back(self):
		await members.add_member_start(event(1), self.bot)
		self.assertEqual((self.text(), self.rows()), (t(1, 'owner.ask_member'), [[b'owner_members']]))
		for number, fields, name in ((5, dict(first_name='A', username='u'), 'A'), (6, dict(first_name='', username='u'), 'u')):
			ui.set_state(1, 'member_add')
			with patch.object(member_accounts, 'lookup_target', AsyncMock(return_value=types.User(number, **fields))) as lookup:
				await members.add_member_process(event(1, text=f' {number} '), self.bot)
			lookup.assert_awaited_once_with(self.bot, number)
			self.assertEqual((await models.get_user(number))['username'], name)
			self.start.assert_awaited_with(number)
		for number, fields in ((7, dict(bot=True)), (8, dict(deleted=True))):
			ui.set_state(1, 'member_add')
			with patch.object(member_accounts, 'lookup_target', AsyncMock(return_value=types.User(number, **fields))) as lookup:
				await members.add_member_process(event(1, text='@name'), self.bot)
			lookup.assert_awaited_once_with(self.bot, '@name')
			self.assertIsNone(await models.get_user(number))
		ui.set_state(1, 'member_add')
		with patch.object(member_accounts, 'lookup_target', AsyncMock(return_value=None)):
			await members.add_member_process(event(1, text='@gone'), self.bot)
		self.assertEqual((self.text(), self.rows(), ui.get_state(1)), (t(1, 'owner.lookup_error'), [[b'member_add']], None))


class Guide(ScreenCase):
	def click(self, data, uid=1, private=True):
		return Record(sender_id=uid, data=data, answer=AsyncMock(), is_private=private, message_id=70, get_input_chat=AsyncMock(return_value='peer'))

	def typed(self, text, uid=1, private=True):
		return Record(sender_id=uid, raw_text=text, is_private=private, message_id=71, get_input_chat=AsyncMock(return_value='peer'))

	async def test_only_the_owner_reaches_the_editor(self):
		for uid, private in ((2, True), (1, False)):
			await guide_screen.handle(self.click(b'guide:manage', uid, private), self.bot)
		self.assertFalse(self.bot.mock_calls)
		for uid, private, state in ((2, True, 'guide_edit'), (1, False, 'guide_edit'), (1, True, 'guide_preview')):
			ui.set_state(uid, state)
			await guide_screen.receive(self.typed('text', uid, private), self.bot)
		ui.set_state(1, 'guide_edit')
		await guide_screen.receive(self.typed('/start now'), self.bot)
		self.assertFalse(self.bot.mock_calls)

	async def test_editor_navigation_one_level_at_a_time(self):
		await guide_screen.handle(self.click(b'guide:manage'), self.bot)
		self.assertEqual((self.text(), self.rows()), (t(1, 'settings.choose'), [[b'guide:sections:ar'], [b'guide:sections:en'], [b'advanced_menu']]))
		for lang in ('ar', 'en'):
			await guide_screen.handle(self.click(f'guide:sections:{lang}'.encode()), self.bot)
			groups = guide.directory(lang, True)
			self.assertEqual(self.rows(), [[f'guide:group:{lang}:{key}'.encode()] for key in groups] + [[b'guide:manage']])
			for group, (title, slugs) in groups.items():
				await guide_screen.handle(self.click(f'guide:group:{lang}:{group}'.encode()), self.bot)
				self.assertEqual((self.text(), self.rows()), (title, [[f'guide:page:{lang}:{slug}'.encode()] for slug in slugs] + [[f'guide:sections:{lang}'.encode()]]))
			slug = slugs[0]
			page, body = (await guide.pages(lang, True))[slug]
			ui.set_state(1, 'guide_edit')
			await guide_screen.handle(self.click(f'guide:page:{lang}:{slug}'.encode()), self.bot)
			self.assertEqual(self.text(), page + '\n\n' + body)
			self.assertEqual(self.rows(), [[f'guide:edit:{lang}:{slug}'.encode()], [f'guide:restore:{lang}:{slug}'.encode()], [f'guide:group:{lang}:{group}'.encode()]])
			self.assertIsNone(ui.get_state(1))
			await guide_screen.handle(self.click(f'guide:edit:{lang}:{slug}'.encode()), self.bot)
			self.assertEqual((ui.get_state(1), ui.get_data(1)), ('guide_edit', dict(language=lang, slug=slug)))
			self.assertEqual((self.text(), self.rows()), (t(1, 'guide.prompt') + '\n\n' + body, [[f'guide:page:{lang}:{slug}'.encode()]]))
		await guide_screen.handle(self.click(b'guide:edit:ar:transfer_warning'), self.bot)
		self.assertTrue(self.text().startswith(t(1, 'guide.prompt') + '\n' + t(1, 'settings.warning_note') + '\n\n'))
		self.bot.reset_mock()
		for data in (b'guide:page:xx:a', b'guide:page:ar:unknown', b'guide:group:ar:unknown', b'guide:page:ar', b'guide:group:ar', b'guide:page', b'guide:other:ar', b'guide:save:x'):
			await guide_screen.handle(self.click(data), self.bot)
		self.assertFalse(self.bot.mock_calls)

	async def test_edit_limits_and_preview_failures(self):
		slug = next(iter(guide.originals('ar')))
		back = [[f'guide:page:ar:{slug}'.encode()]]
		self.bot.build_reply_markup = lambda rows: types.ReplyInlineMarkup([types.KeyboardButtonRow(row) for row in rows])
		ui.last_messages[1] = 123
		for text, key in (('', 'errors.invalid_input'), ('ب' * 3201, 'guide.long'), ('a\n' * 61, 'guide.long')):
			ui.set_state(1, 'guide_edit', dict(language='ar', slug=slug))
			with self.assertRaises(events.StopPropagation):
				await guide_screen.receive(self.typed(text), self.bot)
			self.assertEqual((self.text(), self.rows(), ui.get_state(1)), (t(1, key), back, 'guide_edit'))
		for text in ('ب' * 3200, '\n'.join('a' * 60)):
			with patch.object(guide_screen, 'preview', AsyncMock()) as preview, self.assertRaises(events.StopPropagation):
				await guide_screen.receive(self.typed(text), self.bot)
			preview.assert_awaited_once()
		for problem, key in ((ValueError(), 'guide.long'), (errors.BadRequestError(None, 'x'), 'guide.failure')):
			with patch.object(guide_screen, 'display', AsyncMock(side_effect=problem)), self.assertRaises(events.StopPropagation):
				await guide_screen.receive(self.typed('new'), self.bot)
			self.assertEqual((self.text(), self.rows(), ui.get_state(1)), (t(1, key), back, 'guide_edit'))

	async def test_preview_edits_the_dashboard_and_saves_once(self):
		slug = next(iter(guide.originals('ar')))
		self.bot.build_reply_markup = lambda rows: types.ReplyInlineMarkup([types.KeyboardButtonRow(row) for row in rows])
		for draft, message in ((True, 123), (False, 70)):
			ui.last_messages[1] = 123
			if draft:
				await guide_screen.handle(self.click(f'guide:restore:ar:{slug}'.encode()), self.bot)
				self.assertEqual(ui.get_state(1), 'guide_preview')
			else:
				self.bot.side_effect = errors.MessageNotModifiedError(None)
				await guide_screen.handle(self.click(b'guide:open'), self.bot)
				self.assertIsNone(ui.get_state(1))
			request = self.bot.await_args.args[0]
			self.assertEqual((request.id, request.rich_message.rtl, request.rich_message.noautolink, ui.last_messages[1]), (message, True, True, message))
		i18n.remember(1, 'en')
		await guide_screen.handle(self.click(b'guide:open'), self.bot)
		self.assertFalse(self.bot.await_args.args[0].rich_message.rtl)
		self.bot.side_effect = errors.BadRequestError(None, 'x')
		with self.assertLogs(level='WARNING'):
			await guide_screen.handle(self.click(b'guide:open'), self.bot)
		self.assertEqual((self.text(), self.rows()), (t(1, 'guide.failure'), [[b'main_menu']]))
		self.bot.side_effect = None
		await guide_screen.preview(self.click(b''), self.bot, 'ar', slug, 'new body')
		token = ui.get_data(1)['token']
		with patch.object(guide, 'save', AsyncMock()) as save:
			await guide_screen.handle(self.click(b'guide:save:wrong'), self.bot)
			save.assert_not_awaited()
			await guide_screen.handle(self.click(f'guide:save:{token}'.encode()), self.bot)
			await guide_screen.handle(self.click(f'guide:save:{token}'.encode()), self.bot)
			save.assert_awaited_once_with('ar', slug, 'new body')


class Advanced(ScreenCase):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.object(recovery, 'rescue', False))
		self.enterContext(patch.object(backup_job, 'jobs', set()))
		self.enterContext(patch.object(advanced, 'confirmation', {}))
		self.enterContext(patch.object(archive, 'password', return_value=b'x'))

	def click(self, action, uid=1, private=True):
		return Record(sender_id=uid, is_private=private, answer=AsyncMock(), data=f'advanced_{action}'.encode())

	async def press(self, action):
		click = self.click(action)
		await advanced.handle(click, self.bot)
		click.answer.assert_awaited_once_with()
		return self.text(), self.rows()

	async def test_strangers_groups_and_missing_owner_are_refused(self):
		for uid, private, owner in ((2, True, 1), (1, False, 1), (0, True, 0)):
			with patch.object(config, 'OWNER_ID', owner):
				click = self.click('menu', uid, private)
				self.assertFalse(advanced_view.authorized(click))
				await advanced.handle(click, self.bot)
				await advanced.policy_panel(click, self.bot, 'restrict_send')
				click.answer.assert_not_awaited()
		self.assertFalse(self.bot.mock_calls)
		self.assertFalse(permissions.restricted)

	async def test_menu_and_rescue_menu(self):
		ui.set_state(1, 'backup_bind')
		self.assertEqual(await self.press('menu'), (advanced_view.label('title'), [[b'advanced_permissions'], [b'guide:manage'], [b'advanced_data'], [b'advanced_health'],
			[b'advanced_stop'], [b'main_menu']]))
		self.assertIsNone(ui.get_state(1))
		self.assertEqual(colours(self.shown()[1]), {b'advanced_stop': 'bg_danger'})
		with patch.object(recovery, 'rescue', True):
			for action in ('menu', 'permissions', 'stop', 'health', 'save', 'data'):
				self.assertEqual(await self.press(action), (advanced_view.label('rescue'), [[b'advanced_restore']]))
			self.assertEqual((await self.press('restore'))[1], [[b'advanced_upload'], [b'advanced_menu']])
			with patch.object(archive, 'password', side_effect=ValueError):
				self.assertEqual(await self.press('restore'), (advanced_view.label('setup_required'), [[b'advanced_menu']]))

	async def test_policy_colours_follow_the_stored_state(self):
		self.enterContext(patch.object(permissions, 'loaded_store', None))
		await self.press('restrict_kick')
		self.assertEqual(permissions.restricted, {'kick'})
		text, rows = await self.press('permissions')
		self.assertEqual((text, rows), (advanced_view.label('permissions'), [[f'advanced_restrict_{name}'.encode()] for name in permissions.FEATURES] + [[b'advanced_menu']]))
		colour = colours(self.shown()[1])
		self.assertEqual({name for name in permissions.FEATURES if colour[f'advanced_restrict_{name}'.encode()] == 'bg_danger'}, {'kick'})
		self.assertEqual(len(set(colour.values())), 2)
		self.assertEqual(self.buttons()[b'advanced_restrict_kick'], t(1, 'permissions.kick') + ' · ' + t(1, 'permissions.short_owner'))
		self.assertEqual(self.buttons()[b'advanced_restrict_send'], t(1, 'permissions.send') + ' · ' + t(1, 'permissions.short_all'))
		count = len(self.bot.mock_calls)
		await self.press('restrict_unknown')
		self.assertEqual((permissions.restricted, len(self.bot.mock_calls)), ({'kick'}, count))

	async def test_health_and_backup_screens(self):
		with patch.object(health, 'report', return_value='REPORT') as report:
			self.assertEqual(await self.press('health'), ('REPORT', [[b'advanced_menu']]))
		report.assert_called_once_with(1)
		self.assertEqual(await self.press('data'), (advanced_view.label('data'), [[b'advanced_bind'], [b'advanced_save'], [b'advanced_restore'], [b'advanced_menu']]))
		entries = [dict(id=1, stamp=0), dict(id=2, stamp=86400, partial=True), dict(id=3, stamp=86400 * 2)]
		state = dict(channel=5, title='old', entries=entries)
		with patch.object(backups, 'state', return_value=state), patch.object(backups, 'target', AsyncMock(return_value=Record(title='now'))) as target:
			text, _ = await self.press('data')
			self.assertEqual(text, advanced_view.label('channel', channel='now', last='1970-01-03 00:00:00 UTC · #3'))
			self.assertEqual(self.buttons()[b'advanced_bind'], advanced_view.label('change'))
			self.assertIsNone(self.shown()[2]['parse_mode'])
			target.side_effect = OSError
			with self.assertLogs(level='WARNING'):
				self.assertIn('old', (await self.press('data'))[0])
			state.pop('title')
			with self.assertLogs(level='WARNING'):
				self.assertIn(advanced_view.label('unavailable'), (await self.press('data'))[0])
			# النسخ الجزئية آخر القائمة، والأحدث أولًا.
			text, rows = await self.press('restore')
			self.assertEqual((text, rows), (advanced_view.label('choose'), [[b'advanced_pick_3'], [b'advanced_pick_1'], [b'advanced_pick_2'], [b'advanced_upload'], [b'advanced_data']]))
			self.assertTrue(self.buttons()[b'advanced_pick_2'].startswith(advanced_view.label('partial') + ' '))
		with patch.object(backups, 'state', side_effect=ValueError):
			self.assertEqual((await self.press('restore'))[1], [[b'advanced_upload'], [b'advanced_data']])

	async def test_waiting_inputs_and_missing_password(self):
		self.assertEqual(await self.press('bind'), (advanced_view.label('bind_prompt'), [[b'advanced_data']]))
		self.assertEqual(ui.get_state(1), 'backup_bind')
		self.assertEqual(await self.press('upload'), (advanced_view.label('upload_prompt'), [[b'advanced_restore']]))
		self.assertEqual(ui.get_state(1), 'backup_upload')
		with patch.object(archive, 'password', side_effect=ValueError):
			for action in ('save', 'restore', 'upload'):
				self.assertEqual(await self.press(action), (advanced_view.label('setup_required'), [[b'advanced_data']]))
				self.assertIsNone(ui.get_state(1))

	async def test_save_button_states(self):
		self.assertEqual((await self.press('save'))[0], advanced_view.label('bind_prompt'))
		with patch.object(backups, 'state', return_value=dict(channel=1)), patch.object(backup_job, 'launch', return_value=True) as launch:
			self.assertEqual(await self.press('save'), (advanced_view.label('saving'), [[b'advanced_data']]))
			self.assertEqual(ui.get_state(1), 'backup_progress')
			launch.return_value = False
			self.assertEqual((await self.press('save'))[0], advanced_view.label('closing'))
			self.assertIsNone(ui.get_state(1))
			self.assertEqual(launch.call_count, 2)
			async with backups.lock:
				self.assertEqual((await self.press('save'))[0], advanced_view.label('busy'))
			self.assertIsNone(ui.get_state(1))
			backup_job.jobs.add('running')
			self.assertEqual((await self.press('save'))[0], advanced_view.label('busy'))
			self.assertEqual(ui.get_state(1), 'backup_progress')
			self.assertEqual(launch.call_count, 2)

	async def test_backup_result_reaches_the_open_screen_or_a_notice(self):
		self.bot.gate = lambda uid: asyncio.Lock()
		self.bot.closing = False
		failed = backups.RetentionFailed(True)
		failed.__cause__ = OSError()
		complete = backups.RetentionFailed(False)
		complete.__cause__ = OSError()
		for result, expected, bad in ((False, advanced_view.label('saved'), False), (True, advanced_view.label('saved_partial'), False),
				(OSError(), advanced_view.label('failure'), True), (failed, advanced_view.label('saved_partial') + '\n' + advanced_view.label('retention_warning'), True),
				(complete, advanced_view.label('saved') + '\n' + advanced_view.label('retention_warning'), True)):
			for watching in (True, False):
				ui.set_state(1, 'backup_progress' if watching else None)
				ui.last_messages[1] = 50
				self.bot.reset_mock()
				seen = []

				async def save(bot, verifying):
					await verifying()
					seen.append(self.bot.edit_message.await_count)
					if isinstance(result, Exception):
						raise result
					return result
				with patch.object(backups, 'save', save), patch.object(ui, 'send_notification', AsyncMock()) as notice:
					self.assertTrue(backup_job.launch(self.bot))
					await asyncio.gather(*backup_job.jobs)
				self.assertFalse(backup_job.jobs)
				self.assertEqual(seen, [int(watching)])
				if watching:
					self.assertEqual((self.bot.edit_message.await_args.args, self.rows()), ((1, 50, expected), [[b'advanced_data']]))
					self.assertIsNone(ui.get_state(1))
				self.assertEqual(notice.await_count, int(bad and not watching))
				if notice.await_count:
					notice.assert_awaited_once_with(1, expected, urgent=True)
		self.bot.closing = True
		self.assertIs(backup_job.launch(self.bot), False)

	async def test_stop_question_expires_and_works_once(self):
		self.assertEqual(await self.press('stop'), (advanced_view.label('none'), [[b'advanced_menu']]))
		with patch.object(jobs, 'member_counts', return_value=(3, 2)), patch.object(jobs, 'stop_members', AsyncMock(return_value=3)) as stop:
			text, rows = await self.press('stop')
			token = advanced.confirmation['token']
			self.assertRegex(token, '^[0-9a-f]{16}$')
			self.assertEqual((text, rows), (advanced_view.label('confirm_stop', count=3, users=2), [[f'advanced_halt_{token}'.encode()], [b'advanced_cancel']]))
			self.assertAlmostEqual(advanced.confirmation['expires'] - time.monotonic(), 60, delta=1)
			await self.press('halt_wrong')
			stop.assert_not_awaited()
			self.assertEqual((await self.press('halt_' + token))[0], advanced_view.label('stopped', count=3))
			await self.press('halt_' + token)
			stop.assert_awaited_once_with()
			await self.press('stop')
			advanced.confirmation['expires'] = time.monotonic()
			await self.press('halt_' + advanced.confirmation['token'])
			stop.assert_awaited_once_with()
			await self.press('stop')
			await self.press('cancel')
			self.assertFalse(advanced.confirmation)

	async def test_restore_choice_confirmation_and_cancel(self):
		item = dict(id=7, stamp=0)
		with patch.object(backups, 'state', return_value=dict(entries=[item])), patch.object(recovery, 'preview', AsyncMock(return_value=(2, 9, 'tok'))) as preview:
			text, rows = await self.press('pick_7')
			preview.assert_awaited_once_with(self.bot, item, None)
			self.assertEqual((text, rows), (advanced_view.stamp(item) + '\n' + advanced_view.label('confirm_restore', members=2, files=9), [[b'advanced_apply_tok'], [b'advanced_cancel_restore_tok']]))
			with self.assertLogs(level='ERROR'):
				self.assertEqual(await self.press('pick_8'), (advanced_view.label('failure'), [[b'advanced_restore']]))
		with patch.object(recovery, 'pending', dict(token='tok')), patch.object(recovery, 'discard') as discard:
			count = len(self.bot.mock_calls)
			for action in ('cancel_restore_old', 'cancel_restore', 'cancel_restore_'):
				await self.press(action)
			self.assertEqual(len(self.bot.mock_calls), count)
			discard.assert_not_called()
			self.assertEqual((await self.press('cancel_restore_tok'))[0], advanced_view.label('choose'))
			discard.assert_called_once_with()

	async def test_restore_outcomes(self):
		closed = asyncio.Event()

		async def disconnect():
			closed.set()
		self.bot.disconnect = disconnect
		restored, warning = advanced_view.label('restored'), advanced_view.label('restored') + '\n' + advanced_view.label('cleanup_warning')
		for result, rescue, text, restart in ((True, False, restored, False), (False, False, warning, False), (True, True, restored, True),
				(recovery.RestartRequired(), False, advanced_view.label('restart_warning'), True)):
			closed.clear()
			ui.last_messages[1] = 123

			async def confirm(token):
				self.assertEqual((token, self.text()), ('tok', advanced_view.label('restoring')))
				ui.last_messages.pop(1)
				if isinstance(result, Exception):
					raise result
				return result
			with patch.object(recovery, 'rescue', rescue), patch.object(recovery, 'confirm', confirm):
				self.assertEqual(await self.press('apply_tok'), (text, [] if restart else [[b'advanced_data']]))
			for _ in range(3):
				await asyncio.sleep(0)
			self.assertEqual((closed.is_set(), ui.last_messages[1]), (restart, 123))
		with patch.object(recovery, 'confirm', AsyncMock(side_effect=ValueError)), self.assertLogs(level='ERROR'):
			self.assertEqual(await self.press('apply_tok'), (advanced_view.label('failure'), [[b'advanced_restore']]))
		with patch.object(recovery, 'confirm', AsyncMock(return_value=True)), patch.object(advanced_view, 'show', AsyncMock(side_effect=OSError)), \
				patch.object(ui, 'send_notification', AsyncMock()) as notice, self.assertLogs(level='WARNING'):
			await restore_screen.apply_restore(self.click(''), self.bot, 'tok')
		notice.assert_awaited_once_with(1, restored, urgent=True)

	async def test_typed_channel_and_uploaded_file(self):
		def typed(text='x', uid=1):
			return Record(sender_id=uid, is_private=True, raw_text=text, delete=AsyncMock(), message=Record(delete=AsyncMock()))
		for state, text, uid in ((None, 'x', 1), ('backup_bind', '/start', 1), ('backup_bind', 'x', 2)):
			ui.set_state(1, state)
			await advanced.receive(typed(text, uid), self.bot)
			self.assertEqual(ui.get_state(1), state)
		self.assertFalse(self.bot.mock_calls)
		for state, problem, expected in (('backup_bind', None, (advanced_view.label('data'), b'advanced_menu')),
				('backup_bind', ValueError, (advanced_view.label('bind_failed'), b'advanced_data')),
				('backup_upload', None, (advanced_view.label('confirm_restore', members=1, files=2), b'advanced_cancel_restore_tok')),
				('backup_upload', ValueError, (advanced_view.label('failure'), b'advanced_restore'))):
			ui.set_state(1, state)
			message = typed()
			with patch.object(backups, 'bind', AsyncMock(side_effect=problem)) as bind, \
					patch.object(recovery, 'preview', AsyncMock(side_effect=problem, return_value=(1, 2, 'tok'))) as preview, self.assertRaises(events.StopPropagation):
				await advanced.receive(message, self.bot)
			self.assertEqual((self.text(), self.rows()[-1][0]), expected)
			self.assertIsNone(ui.get_state(1))
			binding = state == 'backup_bind'
			self.assertEqual((bind.await_count, preview.await_count), (int(binding), int(not binding)))
			self.assertEqual((message.delete.await_count, message.message.delete.await_count), (int(binding and not problem), int(not binding and not problem)))
			if not binding:
				preview.assert_awaited_once_with(self.bot, None, message.message)


class Reports(ScreenCase):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.client = AsyncMock()
		self.client.get_input_entity.return_value = types.InputPeerChannel(5, 1)
		self.get = self.enterContext(patch.object(sessions, 'get_client', AsyncMock(return_value=self.client)))
		self.enterContext(patch.object(task.asyncio, 'sleep', AsyncMock()))

	async def send(self, text, state=REPORT_LINKS):
		typed = event(text=text)
		with self.assertRaises(events.StopPropagation):
			await (flow.handle_links_input if state == REPORT_LINKS else flow.comment)(typed, self.bot)
		typed.delete.assert_awaited_once_with()
		return self.text(), self.rows()

	async def click(self, data, function):
		pressed = event(data=data.encode())
		await function(pressed, self.bot)
		return pressed

	def test_link_limits(self):
		for text, expected in (('https://t.me/name/1', ('name', 1)), ('https://t.me/c/5/2147483647', ('c/5', 2 ** 31 - 1)), ('https://t.me/name/2147483648', None),
				('https://t.me/name/0', None), ('https://t.me/c/0/5', None), ('http://t.me/name/1', None), ('https://t.me/name/1?x', None), ('x', None)):
			self.assertEqual(targets.parse_link(text), expected, text)
		self.assertEqual(targets.unique(' a \n\na\nb'), ['a', 'b'])
		self.assertEqual(targets.unique(None), [])
		self.assertEqual(flow.preview(list('abcdefghij')), '\n'.join('abcdefghij'))
		self.assertEqual(flow.preview(list('abcdefghijk')), '\n'.join('abcdefghij…'))

	async def test_link_entry_screens(self):
		pressed = await self.click('report_start', flow.start_report_flow)
		pressed.answer.assert_awaited_once_with()
		self.assertEqual((ui.get_state(2), ui.get_data(2)), (REPORT_LINKS, dict(links=[])))
		cancel = [[b'main_menu']]
		self.assertEqual((self.text(), self.rows()), (t(2, 'report.ask_links'), cancel))
		self.assertEqual(await self.send(' '), (t(2, 'report.ask_links'), cancel))
		self.assertEqual(await self.send('https://t.me/name/1\nbad'), (t(2, 'report.invalid_links', link='bad'), cancel))
		self.assertEqual(ui.get_data(2)['links'], [('name', 1)])
		self.assertIsNone(self.shown()[2]['parse_mode'])
		self.client.get_input_entity.side_effect = lambda target: types.InputPeerChannel(5, 1) if target == '@name' else types.InputPeerUser(3, 1)
		self.assertEqual(await self.send('https://t.me/user/2'), (t(2, 'report.no_access', link='https://t.me/user/2'), cancel))
		self.assertEqual(ui.get_data(2)['links'], [('name', 1)])
		self.assertIsNone(await targets.resolve_channel(self.client, 'c/9'))
		self.client.get_input_entity.side_effect = None
		self.assertIsNone(await targets.resolve_channel(self.client, 'c/9'))
		self.assertEqual(await targets.resolve_channel(self.client, 'c/5'), types.InputPeerChannel(5, 1))
		with patch.object(config, 'REPORT_MAX_LINKS', 2):
			self.assertEqual((await self.send('https://t.me/name/2\nhttps://t.me/name/3'))[0], t(2, 'report.many', max=2))
			self.assertEqual(ui.get_data(2)['links'], [])
			self.client.return_value = types.ReportResultAddComment(b'o')
			self.assertEqual((await self.send('https://t.me/name/2\nhttps://t.me/name/3\nhttps://t.me/c/5/3'))[0], t(2, 'report.ask_message'))
			self.assertEqual(ui.get_data(2)['ids'], [2, 3])
		self.get.return_value = None
		ui.set_state(2, REPORT_LINKS, dict(links=[]))
		self.assertEqual((await self.send('https://t.me/name/1'))[0], t(2, 'report.no_session'))
		self.assertIsNone(ui.get_state(2))

	async def test_choice_buttons_are_single_use_and_bounded(self):
		ui.set_state(2, REPORT_LINKS, dict(links=[]))
		options = [types.MessageReportOption('A', b'a'), types.MessageReportOption('B', b'b')]
		self.client.return_value = types.ReportResultChooseOption('t', options)
		text, rows = await self.send('https://t.me/name/1')
		data = ui.get_data(2)
		token = data['token']
		self.assertEqual((text, rows), (t(2, 'report.choose_type'), [[f'report_opt_{token}_{index}'.encode()] for index in (0, 1)] + [[b'main_menu']]))
		for wrong in (f'report_opt_{token}_2', f'report_skip_{token}', 'report_opt_' + '0' * 12 + '_0'):
			pressed = await self.click(wrong, flow.choose)
			pressed.answer.assert_awaited_once_with(t(2, 'report.expired'))
		self.client.reset_mock()
		self.client.return_value = types.ReportResultAddComment(b'final', optional=True)
		pressed = await self.click(f'report_opt_{token}_1', flow.choose)
		pressed.answer.assert_awaited_once_with()
		request = self.client.await_args.args[0]
		self.assertEqual((request.id, request.option, request.message), ([1], b'b', ''))
		self.assertEqual((data['path'], data['final'], ui.get_state(2)), ([b'b'], b'final', REPORT_COMMENT))
		self.assertEqual((self.text(), self.rows()), (t(2, 'report.ask_message_optional'), [[f'report_skip_{token}'.encode()], [b'main_menu']]) if token == data['token']
			else (t(2, 'report.ask_message_optional'), [[f'report_skip_{data["token"]}'.encode()], [b'main_menu']]))
		pressed = await self.click(f'report_opt_{token}_1', flow.choose)
		pressed.answer.assert_awaited_once_with(t(2, 'report.expired'))
		with patch.object(flow, 'launch', AsyncMock()) as launch:
			await self.click(f'report_skip_{data["token"]}', flow.skip)
			launch.assert_awaited_once()
			self.assertEqual((data['comment'], ui.get_state(2)), ('', None))
			ui.set_state(2, REPORT_COMMENT, data)
			with self.assertRaises(events.StopPropagation):
				await flow.comment(event(text=' why '), self.bot)
			self.assertEqual((data['comment'], ui.get_state(2)), ('why', None))
			await flow.comment(event(text='late'), self.bot)
			self.assertEqual(launch.await_count, 2)
		ui.set_state(2, REPORT_REASON, data)
		self.get.return_value = None
		await self.click(f'report_opt_{token}_0', flow.choose)
		self.assertEqual((self.text(), ui.get_state(2)), (t(2, 'report.no_session'), None))

	async def test_comment_asked_at_once_can_be_skipped(self):
		ui.set_state(2, REPORT_LINKS, dict(links=[]))
		self.client.return_value = types.ReportResultAddComment(b'o', optional=True)
		rows = (await self.send('https://t.me/name/1'))[1]
		with patch.object(flow, 'launch', AsyncMock()) as launch:
			await self.click(rows[0][0].decode(), flow.skip)
			launch.assert_awaited_once()

	async def test_first_request_outcomes_are_not_confused(self):
		ids = [4, 5]
		flood = errors.FloodWaitError(None, capture=8)
		for answer, reason, sent in ((flood, t(2, 'report.wait', seconds=8), 1), (errors.BadRequestError(None, 'x'), t(2, 'report.rejected'), 1),
				(TimeoutError(), t(2, 'report.unknown'), 1), (OSError(), t(2, 'report.unknown'), 0)):
			self.client.side_effect = answer
			ui.set_state(2, REPORT_LINKS, {})
			with self.assertLogs(level='WARNING'):
				await flow.probe_report_options(event(), self.bot, self.client, dict(peer='p', ids=ids))
			self.assertEqual(self.text(), t(2, 'report.stopped', msgs=2, done=0, sent=sent, unknown=1, total=config.REPORT_MAX_COUNT, error=reason))
			self.assertIsNone(ui.get_state(2))
		self.assertEqual(flow.stopped_text(2, ids, ''), t(2, 'report.stopped', msgs=2, done=0, sent=0, unknown=0, total=config.REPORT_MAX_COUNT, error=''))
		await flow.advance_report(event(), self.bot, {}, object())
		self.assertEqual(self.text(), t(2, 'report.unknown'))

	async def test_partial_confirmation_continues_with_the_rest(self):
		data = dict(ids=[4, 5], submitted=[4], peer='p')
		with patch.object(flow, 'launch', AsyncMock()) as launch:
			await flow.advance_report(event(), self.bot, data, types.ReportResultReported())
			launch.assert_awaited_once()
			self.assertEqual((data['ids'], data['confirmed_ids'], data['confirmed']), ([5], [4], True))
			data.update(submitted=[5])
			await flow.advance_report(event(), self.bot, data, types.ReportResultReported())
			launch.assert_awaited_once()
		self.assertEqual(self.text(), t(2, 'report.done', msgs=1, done=2, total=config.REPORT_MAX_COUNT, sent=1, unknown=0))
		ui.set_state(2, REPORT_REASON, dict(data, token='a' * 12, options=[b'x']))
		with patch.object(flow, 'launch', AsyncMock()) as launch:
			await self.click('report_opt_' + 'a' * 12 + '_0', flow.choose)
			launch.assert_awaited_once()
		self.client.assert_not_awaited()

	async def test_launch_screen_and_refusals(self):
		data = dict(ids=[4], peer='p')
		with patch.object(jobs, 'start', AsyncMock(return_value=False)) as begin, patch.object(task, 'run_report_task', Mock(return_value='work')) as run:
			await flow.launch(event(), self.bot, data)
			begin.assert_awaited_once_with(2, flow.REPORT_PROCESS_KEY, 'report', 'work')
			run.assert_called_once_with(self.bot, 2, data, 123)
			self.assertEqual(self.text(), t(2, 'tasks.busy'))
			begin.return_value = True
			await flow.launch(event(), self.bot, data)
			self.assertEqual((self.text(), self.rows()), (t(2, 'report.progress', msgs=1, done=0, total=10, bar='░' * 10), [[b'report_stop']]))
			with patch.object(jobs, 'unavailable', return_value='tasks.paused'):
				await flow.launch(event(), self.bot, data)
			self.assertEqual((self.text(), begin.await_count), (t(2, 'tasks.paused'), 2))
			with patch.object(flow, 'send_or_edit', AsyncMock(return_value=None)):
				await flow.launch(event(), self.bot, data)
			self.assertEqual(begin.await_count, 2)
		with patch.object(jobs, 'stop', AsyncMock()) as stop:
			await self.click('report_stop', flow.stop)
		stop.assert_awaited_once_with(2, flow.REPORT_PROCESS_KEY)

	def test_progress_bar(self):
		for done, total, filled in ((0, 10, 0), (1, 10, 1), (5, 10, 5), (10, 10, 10), (20, 10, 10), (1, 0, 0), (1, 3, 3)):
			self.assertEqual(task.bar(done, total), '▓' * filled + '░' * (10 - filled))
		for data, expected in ((dict(ids=[1, 2]), dict(done=0, total=10, msgs=2, sent=0, unknown=0)),
				(dict(ids=[2, 3], confirmed_ids=[1, 2]), dict(done=1, total=11, msgs=3, sent=1, unknown=0))):
			self.assertEqual(task.initial_progress(data), expected)

	async def test_task_counts_waits_and_updates(self):
		data = dict(ids=[4], peer='p', path=[b'a', b'b'], comment='why')
		self.client.return_value = types.ReportResultReported()
		with patch.multiple(config, REPORT_MAX_COUNT=5, REPORT_UPDATE_EVERY=2), patch.object(task.random, 'randrange', wraps=task.random.randrange) as delay, \
				patch.object(task.asyncio, 'sleep', AsyncMock()) as pause:
			await task.run_report_task(self.bot, 2, data, 77)
			self.assertEqual({call.args for call in delay.call_args_list}, {(100, 3001, 100)})
			waits = [call.args[0] for call in pause.await_args_list]
			self.assertTrue(all(.1 <= wait <= 3 and round(wait * 1000) % 100 == 0 for wait in waits), waits)
			self.assertEqual(delay.call_count, 4)
			shown = [(call.args[1], call.args[2]) for call in self.bot.edit_message.await_args_list]
			self.assertEqual(shown, [(77, t(2, 'report.progress', msgs=1, done=done, total=5, bar='▓' * (done * 2) + '░' * (10 - done * 2))) for done in (2, 4, 5)]
				+ [(77, t(2, 'report.done', msgs=1, done=5, total=5, sent=5, unknown=0))])
			self.assertEqual(data_of(self.bot.edit_message.await_args_list[0].kwargs['buttons']), [[b'report_stop']])
			self.assertEqual(self.rows(), [[b'main_menu']])
		requests = [(call.args[0].option, call.args[0].message) for call in self.client.await_args_list[:3]]
		self.assertEqual(requests, [(b'', ''), (b'a', ''), (b'b', 'why')])

	async def test_task_failures_state_what_is_known(self):
		reported = types.ReportResultReported()
		for answer, reason, sent, unknown in ((errors.FloodWaitError(None, capture=8), t(2, 'report.wait', seconds=8), 1, 0),
				(errors.BadRequestError(None, 'x'), t(2, 'report.rejected'), 1, 0), (TimeoutError(), t(2, 'report.unknown'), 1, 1), (OSError(), t(2, 'report.unknown'), 1, 0),
				(object(), t(2, 'report.unknown'), 2, 1)):
			self.client.side_effect = [None, reported, None, answer]
			with patch.object(task.logging, 'error'), patch.object(task.logging, 'warning'):
				await task.run_report_task(self.bot, 2, dict(ids=[4], peer='p'), 77)
			self.assertEqual(self.text(), t(2, 'report.stopped', msgs=1, done=1, total=10, sent=sent, unknown=unknown, error=reason), repr(answer))
		self.client.side_effect = asyncio.CancelledError
		await task.run_report_task(self.bot, 2, dict(ids=[4], peer='p'), 77)
		self.assertEqual(self.text(), t(2, 'report.cancelled'))
		self.client.side_effect = None
		self.client.return_value = reported
		self.bot.edit_message.side_effect = OSError
		with self.assertLogs(level='WARNING'):
			await task.run_report_task(self.bot, 2, dict(ids=[4], peer='p'), 77)
