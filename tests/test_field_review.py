"""Private dashboard and backup regressions with temporary data."""
import asyncio
import os
from contextlib import chdir
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch

from telethon import events, types

import config
from database import db, models
from handlers.owner import advanced
from handlers.owner import advanced_view, backup_job, restore_screen
from handlers.user import lists, settings, monitor
from handlers.user.delete.progress import Progress
from managers import access, backups, linking, recovery
from tests.known_issues import OpenIssues as OpenIssues
from tests.support import Case
from tests.test_backup_flow import Channel
from utils import guide, localization as i18n, ui


def event(data=b'', uid=1):
	return Record(sender_id=uid, data=data, answer=AsyncMock(), is_private=True,
		raw_text='', delete=AsyncMock(), message=Record(fwd_from=None))


class FieldReview(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(chdir(self.root))
		self.enterContext(patch.dict(ui.last_messages, clear=True))
		self.enterContext(patch.multiple(ui, user_states={}, user_data={}, touched={}))
		self.enterContext(patch.object(i18n, 'english_users', set()))
		self.bot = AsyncMock()
		self.bot.send_message.return_value = Record(id=30)
		self.bot.edit_message.return_value = Record(id=30)

	async def test_denied_buttons_reuse_panel_with_contact(self):
		self.enterContext(patch.object(config, 'ADMIN_USERNAME_TO_CONNECT', 'support'))
		for uid, lang in ((2, 'ar'), (3, 'en')):
			i18n.remember(uid, lang)
			await db.execute('UPDATE users SET is_paused=1 WHERE user_id=2')
			self.bot.reset_mock()
			for _ in range(3):
				action = event(b'refresh_dashboard', uid)
				action.client = self.bot
				with self.assertRaises(events.StopPropagation):
					await access.check(action)
				action.answer.assert_awaited_once()
			self.bot.send_message.assert_awaited_once()
			self.assertEqual(self.bot.edit_message.await_count, 2)
			button = self.bot.edit_message.await_args.kwargs['buttons'][0][0]
			self.assertEqual(button.text, i18n.text(uid, 'permissions.contact'))
			self.assertEqual(button.type.url, 'tg://resolve?domain=support')

	async def test_unrelated_state_survives_expiry(self):
		client = AsyncMock()
		current = {'timer': asyncio.current_task(), 'client': client}
		ui.set_state(2, 'list_ask_name')
		with patch.object(linking, 'attempts', {2: current}), patch.object(linking, 'lifetime', 0):
			await linking.expire(2)
		self.assertEqual(ui.get_state(2), 'list_ask_name')
		client.disconnect.assert_awaited_once()

	async def test_warnings_and_guide(self):
		for lang in ('ar', 'en'):
			i18n.remember(2, lang)
			with patch.object(settings, 'send_or_edit') as screen:
				await settings.settings_dashboard(event(uid=2), self.bot)
				text, rows = screen.await_args.args[2:]
				self.assertIn(i18n.text(2, 'settings.risk'), text)
				self.assertNotIn(i18n.text(2, 'settings.warning'), text)
				self.assertIn(b'settings_warnings', [b.type.data for row in rows for b in row])
				await guide.save(lang, 'transfer_warning', 'Custom explanation')
				await settings.warnings(event(uid=2), self.bot)
				self.assertIn(guide.originals(lang)['transfer_warning'][1], screen.await_args.args[2])
				self.assertIn(i18n.text(2, 'settings.warning_note'), screen.await_args.args[2])
				self.assertNotIn('Custom explanation', screen.await_args.args[2])
				self.assertEqual((await guide.pages(lang, False))['transfer_warning'][1], 'Custom explanation')
				self.assertEqual(screen.await_args.args[3][0][0].type.data, b'user_settings')

	async def test_repeated_list_names_are_distinct(self):
		for value in ('one', 'two'):
			await models.add_list(2, 'example', [value])
		rows = lists.list_buttons(2, await models.get_lists(2), 'list_manage')
		self.assertIn(i18n.text(2, 'lists.count', count=1), rows[0][0].text)
		self.assertNotEqual(rows[0][0].text, rows[1][0].text)
		self.assertEqual([row[0].type.data for row in rows], [b'list_manage_2', b'list_manage_1'])

	async def test_monitor_rejects_channels_and_accepts_people(self):
		action = event(uid=2)
		action.message.text = '@sample'
		ui.set_state(2, 'monitor_add')
		self.bot.get_entity.return_value = types.Channel(123, 'News', types.ChatPhotoEmpty(), None, broadcast=True)
		await monitor.add_monitor_process(action, self.bot)
		self.assertFalse(await models.get_monitored_users(2))
		self.assertEqual(ui.get_state(2), 'monitor_add')
		self.bot.get_entity.return_value = types.User(42, first_name='Sample')
		await monitor.add_monitor_process(action, self.bot)
		self.assertTrue(await models.get_monitored_user(2, 42))

	def test_saved_messages_label(self):
		progress = Progress('Display Name', 2)
		self.assertIn(i18n.text(2, 'delete.saved_messages'), progress.summary(user_id=2))
		self.assertIn('Display Name', progress.summary(user_id=3))


class BackupPanels(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(chdir(self.root))
		self.enterContext(patch.dict(os.environ, BACKUP_PASSWORD=os.urandom(16).hex()))
		self.enterContext(patch.dict(ui.last_messages, {1: 30}, clear=True))
		self.enterContext(patch.multiple(ui, user_states={}, user_data={}, touched={}))
		self.enterContext(patch.object(backups, 'lock', asyncio.Lock()))
		self.addCleanup(recovery.discard)
		self.bot = Channel()
		self.bot.gate = lambda uid: asyncio.Lock()
		self.bot.edit_message = AsyncMock(return_value=Record(id=30))
		self.action = event()
		self.action.raw_text = 'https://t.me/c/123/1'

	async def test_missing_backup_setting(self):
		with patch.dict(os.environ, BACKUP_PASSWORD=''):
			for action in ('save', 'restore', 'upload'):
				await advanced.handle(event(('advanced_' + action).encode()), self.bot)
				self.assertEqual(self.bot.edit_message.await_args.args[2], advanced_view.label('setup_required'))
				self.assertIsNone(ui.get_state(1))
				self.assertFalse(backup_job.jobs)

	async def test_binding_cleanup_and_legacy_index(self):
		ui.set_state(1, 'backup_bind')
		with self.assertRaises(events.StopPropagation):
			await advanced.receive(self.action, self.bot)
		self.action.delete.assert_awaited_once()
		info = backups.state()
		self.assertEqual(info.pop('title'), 'lab')
		backups.store(info)
		await advanced.data(self.action, self.bot)
		call = self.bot.edit_message.await_args
		self.assertIn('lab', call.args[2])
		self.assertEqual(call.kwargs['buttons'][0][0].text, advanced_view.label('change'))
		self.assertEqual(backups.state(), info)

	async def test_channel_rename_and_offline_fallback(self):
		await backups.bind(self.bot, self.action)
		self.bot.entity.title = 'Renamed'
		await advanced.data(self.action, self.bot)
		self.assertIn('Renamed', self.bot.edit_message.await_args.args[2])
		with patch.object(backups, 'target', side_effect=OSError), self.assertLogs(level='WARNING'):
			await advanced.data(self.action, self.bot)
		self.assertIn('lab', self.bot.edit_message.await_args.args[2])

	async def test_restore_after_owner_session_stops(self):
		async def confirm(token):
			ui.last_messages.pop(1)
			return True
		with patch.object(recovery, 'confirm', confirm):
			await advanced.handle(event(b'advanced_apply_current'), self.bot)
		self.assertEqual(self.bot.edit_message.await_args.args, (1, 30, advanced_view.label('restored')))

	async def test_delivery_failure_never_reports_failed_restore(self):
		with patch.object(recovery, 'confirm', return_value=True), patch.object(ui, 'send_notification') as notify:
			with patch.object(advanced_view, 'show', side_effect=[None, OSError(), None]) as show, self.assertLogs(level='WARNING'):
				await advanced.handle(event(b'advanced_apply_current'), self.bot)
			self.assertEqual(show.await_count, 2)
			notify.assert_awaited_once_with(1, advanced_view.label('restored'), urgent=True)

	async def test_invalid_channel_does_not_replace_binding(self):
		await backups.bind(self.bot, self.action)
		before = backups.state()
		self.bot.owner = 42
		ui.set_state(1, 'backup_bind')
		with self.assertRaises(events.StopPropagation), self.assertLogs(level='WARNING'):
			await advanced.receive(self.action, self.bot)
		self.assertEqual(backups.state(), before)
		self.assertEqual(self.bot.edit_message.await_args.args[2], advanced_view.label('bind_failed'))

	async def test_backup_and_restore_stages(self):
		await backups.bind(self.bot, self.action)
		await advanced.route(self.action, self.bot, 'save')
		await asyncio.gather(*backup_job.jobs)
		self.assertEqual([c.args[2] for c in self.bot.edit_message.await_args_list],
			[advanced_view.label(k) for k in ('saving', 'verifying', 'saved')])
		self.assertTrue(all(c.args[:2] == (1, 30) for c in self.bot.edit_message.await_args_list))
		await advanced.route(self.action, self.bot, 'pick_1')
		self.assertEqual(self.bot.edit_message.await_args_list[-2].args[2], advanced_view.label('checking'))
		cancel = self.bot.edit_message.await_args.kwargs['buttons'][1][0].type.data
		self.assertEqual(cancel, ('advanced_cancel_restore_' + recovery.pending['token']).encode())
		with patch.object(recovery, 'confirm', return_value=True):
			await advanced.route(self.action, self.bot, 'apply_' + recovery.pending['token'])
		self.assertEqual([c.args[2] for c in self.bot.edit_message.await_args_list[-2:]],
			[advanced_view.label('restoring'), advanced_view.label('restored')])

	async def test_verified_backup_survives_retention_error(self):
		await backups.bind(self.bot, self.action)
		for _ in range(4):
			await backups.save(self.bot)
		ui.set_state(1, 'backup_progress')
		with patch.object(self.bot, 'delete_messages', side_effect=TimeoutError), self.assertLogs(level='WARNING'):
			await backup_job.background(self.bot)
		text = self.bot.edit_message.await_args.args[2]
		self.assertIn(advanced_view.label('saved'), text)
		self.assertIn(advanced_view.label('retention_warning'), text)
		self.assertNotIn(advanced_view.label('failure'), text)
		data = backups.state()
		self.assertEqual(len(data['entries']), 5)
		await backups.rotate(self.bot, self.bot.entity, data)
		self.assertEqual([e['id'] for e in backups.state()['entries']], [2, 3, 4, 5])

	async def test_restore_identifies_same_second_archives(self):
		items = [dict(id=i, stamp=1234567890) for i in (1, 2)]
		self.assertNotEqual(*map(advanced_view.stamp, items))
		with patch.object(recovery, 'preview', return_value=(1, 0, 'preview')):
			await restore_screen.preview(self.action, self.bot, item=items[1])
		self.assertIn(advanced_view.stamp(items[1]), self.bot.edit_message.await_args.args[2])

	async def test_navigation_during_backup(self):
		ui.set_state(1, 'list_ask_name')
		await backup_job.backup_status(self.bot, 'complete', finished=True)
		self.bot.edit_message.assert_not_awaited()
		self.assertEqual(ui.get_state(1), 'list_ask_name')

	async def test_backup_failure_after_navigation(self):
		ui.set_state(1, 'list_ask_name')
		with patch.object(backups, 'save', side_effect=OSError), self.assertLogs(level='ERROR'), patch.object(ui, 'send_notification', AsyncMock()) as notify:
			await backup_job.background(self.bot)
		self.bot.edit_message.assert_not_awaited()
		self.assertEqual(ui.get_state(1), 'list_ask_name')
		notify.assert_awaited_once_with(1, advanced_view.label('failure'), urgent=True)

	async def test_restore_back_stack(self):
		for action, back in [('upload', b'advanced_restore'), ('restore', b'advanced_data'),
				('bind', b'advanced_data'), ('data', b'advanced_menu')]:
			await advanced.route(self.action, self.bot, action)
			self.assertEqual(self.bot.edit_message.await_args.kwargs['buttons'][-1][0].type.data, back)
