import ast
import asyncio
import re
from pathlib import Path
from string import Formatter
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from database import db, models
from handlers.common import start
from handlers.user import settings
from handlers.user.delete.progress import Progress
from managers import list_notices
from tests.support import Case
from utils import localization as i18n


class Language(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.object(i18n, 'english_users', set()))
		self.screen = self.enterContext(patch.object(settings, 'send_or_edit', AsyncMock()))

	async def choose(self, uid, data):
		event = SimpleNamespace(sender_id=uid, data=data)
		await settings.select_language(event, None)

	async def test_no_contact_link_when_unconfigured(self):
		with patch.object(start.config, 'ADMIN_USERNAME_TO_CONNECT', ''), patch.object(start, 'send_or_edit', AsyncMock()) as screen:
			await start.start_handler(SimpleNamespace(sender_id=31), None)
			self.assertEqual(screen.await_args.args[3], [])

	async def test_membership_only(self):
		self.enterContext(patch.object(start.config, 'ADMIN_USERNAME_TO_CONNECT', 'support'))
		for uid, label in ((31, 'طلب عضوية'), (32, 'Request membership')):
			i18n.remember(uid, 'en' if uid == 32 else 'ar')
			with patch.object(start, 'send_or_edit', AsyncMock()) as screen:
				with patch.object(start.Button, 'url', wraps=start.Button.url) as url:
					await start.start_handler(SimpleNamespace(sender_id=uid), None)
			rows = screen.await_args.args[3]
			self.assertEqual([[button.text for button in row] for row in rows], [[label]])
			url.assert_called_once_with(label, f'tg://resolve?domain={start.config.ADMIN_USERNAME_TO_CONNECT}')
			for key in ('no_membership', 'user_dashboard', 'owner_dashboard'):
				# حساب المالك نص ثابت في العربية بطلبه. أي حساب غيره مرفوض.
				self.assertEqual(re.findall(r'@\w*', i18n.text(uid, 'start.' + key)), ['@Abnllraq'] if uid == 31 else [])

	async def test_menu(self):
		await self.choose(2, b'language_menu')
		rows = self.screen.await_args.args[3]
		self.assertEqual([b.text for b in rows[0]], ['العربية', 'English'])
		await self.choose(2, b'language_en')
		self.assertIn('Settings', self.screen.await_args.args[2])
		self.assertIn('Language', self.screen.await_args.args[3][0][0].text)
		self.assertEqual(self.screen.await_args.args[3][1][0].text, 'Sending interval: 1000ms')
		await self.choose(2, b'language_ar')
		self.assertEqual(self.screen.await_args.args[3][1][0].text, 'سرعة الإرسال: 1000ms')
		self.assertIn('إدارة الإعدادات', self.screen.await_args.args[2])
		self.assertEqual((await models.get_settings(2))['language'], 'ar')

	async def test_restart(self):
		await models.save_session(2, 'simulation')
		await self.choose(2, b'language_en')
		i18n.english_users.clear()
		await db.init_db()
		await i18n.load_preferences()
		self.assertEqual(i18n.language(2), 'en')
		self.assertEqual(i18n.language(1), 'ar')
		self.assertEqual(await models.get_session(2), 'simulation')

	async def test_migration(self):
		await models.save_session(2, 'simulation')
		await models.update_settings(2, interval_ms=4321)
		await db.execute('ALTER TABLE settings DROP COLUMN language')
		await db.init_db()
		row = await models.get_settings(2)
		self.assertEqual((row['language'], row['interval_ms']), ('ar', 4321))
		self.assertEqual(await models.get_session(2), 'simulation')
		self.assertTrue(list((self.root / 'backups').glob('before-*.sealed')))

	async def test_invalid(self):
		await self.choose(2, b'language_es')
		self.screen.assert_not_awaited()
		self.assertEqual((await models.get_settings(2))['language'], 'ar')

	async def test_purge(self):
		await self.choose(2, b'language_en')
		await models.remove_user(2)
		await models.add_user(2, 'member')
		self.assertEqual(i18n.language(2), 'ar')

	async def test_parallel_dashboards(self):
		await self.choose(1, b'language_en')
		with patch.object(start, 'send_or_edit', AsyncMock()) as screen:
			await asyncio.gather(*(start.start_handler(SimpleNamespace(sender_id=i), None) for i in [1, 2]))
		buttons = {c.args[0].sender_id:c.args[3][0][0].text for c in screen.await_args_list}
		self.assertEqual(buttons, {1:'Settings', 2:'إدارة الإعدادات'})

	async def test_recipients(self):
		await self.choose(2, b'language_en')
		with patch.object(list_notices, 'send_notification', AsyncMock()) as send:
			await list_notices.deliver('Test {name}', [1, 2])
		values = dict(c.args for c in send.await_args_list)
		self.assertIn('تم حذف القائمة', values[1])
		self.assertIn('The owner deleted the list “Test {name}”', values[2])
		task = Progress('Example', 123)
		task.deleted = 3
		self.assertIn('Confirmed deletions: 3', task.summary(user_id=2))
		self.assertIn('تم كنس 3', task.summary(user_id=1))

	def test_catalogs(self):
		def fields(value):
			return sorted(name for _, name, _, _ in Formatter().parse(value) if name)
		def catalog(lang):
			return {f'{g}.{k}':v for g, group in i18n.messages[lang].items() for k,v in group.items()}
		ar, en = catalog('ar'), catalog('en')
		self.assertEqual(ar.keys(), en.keys())
		for key in ar:
			self.assertEqual(fields(ar[key]), fields(en[key]), key)
			value = ar[key]
			if key == 'start.no_membership':
				# وجه واحد بطلب المالك في هذه الرسالة وحدها.
				value = value.replace('😭', '')
			self.assertNotRegex(value + en[key], r'[\U0001F000-\U0001FAFF\u2600-\u27ff\ufe0f\u23f8\u25b6]')
			if key not in ('settings.language', 'settings.arabic'):
				self.assertNotRegex(en[key], '[ء-ي]')
		root = Path(__file__).resolve().parents[1]
		for folder in ('handlers', 'managers', 'utils'):
			for file in (root / folder).rglob('*.py'):
				for node in ast.walk(ast.parse(file.read_text())):
					if isinstance(node, ast.Call) and ast.unparse(node.func) == 'i18n.text' and isinstance(node.args[1], ast.Constant):
						self.assertIn(node.args[1].value, en, file.name)
