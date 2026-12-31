import asyncio
import sqlite3
from unittest.mock import AsyncMock, Mock, patch, call
from cryptography.exceptions import InvalidTag
from managers import startup
from tests.support import Case


class Ordering(Case):
	async def test_pending_restore_is_reconciled_before_database_init(self):
		# R09/4: فحص الاستعادة المسبق يسبق إنشاء القاعدة أو ترقيتها في كل مسار إقلاع.
		from managers import startup
		from database import db as database, restore
		order = []
		def reconcile():
			order.append("reconcile")
			return "none"
		async def init():
			order.append("init")
			raise RuntimeError("stop")
		restore.write_marker("files", "a" * 64, "merge")
		with patch.object(restore, "reconcile", reconcile), patch.object(database, "init_db", init):
			await startup.initialize(lambda: None)
		self.assertEqual(order, ["reconcile", "init"])

class Startup(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.object(startup.config,'LOG_FILE',str(self.root / 'logs' / 'bot.log')))
		self.notice = self.enterContext(patch.object(startup,'notify',AsyncMock(return_value=True)))
		self.init = self.enterContext(patch.object(startup.db,'init_db',AsyncMock()))

	async def test_restart(self):
		self.init.side_effect = [InvalidTag(),ValueError('sensitive'),None]
		with self.assertLogs(level='ERROR') as log:
			for _ in range(2):
				self.assertIsNone(await startup.initialize(Mock()))
		self.assertNotIn('sensitive',str(log.output))
		self.notice.assert_awaited_once()
		restarted = await startup.initialize(Mock())
		self.notice.assert_awaited_once()
		await restarted.recovered()
		await startup.Incident().recovered()
		self.assertEqual(self.notice.await_count, 2)

	async def test_upgrade_report_sent_once(self):
		import config, json
		from pathlib import Path
		path = Path(config.DB_PATH).parent / '.upgrade-report.json'
		path.write_text(json.dumps({'before': {'sessions': 1, 'lists': 2, 'items': 3, 'media': 4, 'decrypted': 1, 'failed': 0},
			'after': {'sessions': 1, 'lists': 2, 'items': 3, 'media': 4, 'decrypted': 1, 'failed': 0}}))
		await startup.initialize(Mock())
		self.notice.assert_awaited_once()
		self.assertIn('1 → 1', self.notice.await_args.args[0])
		self.assertFalse(path.exists())
		await startup.initialize(Mock())
		self.notice.assert_awaited_once()

	async def test_report_retained_after_failed_delivery(self):
		import config, json
		from pathlib import Path
		path = Path(config.DB_PATH).parent / '.upgrade-report.json'
		counts = dict(sessions=2, lists=2, items=2, media=2, decrypted=2, failed=0)
		path.write_text(json.dumps(dict(before=counts, after=dict(counts, media=1))))
		self.notice.return_value = False
		await startup.upgrade_report()
		self.assertTrue(path.exists())
		self.assertIn('نسخة جزئية', self.notice.await_args.args[0])

	async def test_backoff(self):
		busy = sqlite3.OperationalError()
		busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
		self.init.side_effect = [TimeoutError,busy,ConnectionError,None]
		with patch.object(asyncio,'sleep',AsyncMock()) as sleep:
			incident = await startup.initialize(Mock())
		self.assertEqual(sleep.await_args_list,[call(5),call(10),call(20)])
		self.notice.assert_awaited_once()
		await incident.recovered()
		self.assertEqual(self.notice.await_count, 2)

	async def test_no_stale_notices(self):
		self.notice.return_value = False
		for _ in range(3):
			await startup.Incident().failed(TimeoutError())
		await startup.Incident().recovered()
		self.notice.assert_awaited_once()

	async def test_offline(self):
		with patch.object(startup,'post',side_effect=OSError('private')) as post:
			with self.assertLogs(level='WARNING') as log:
				self.assertFalse(await self.notice_real('test'))
			self.assertNotIn('private',str(log.output))
			post.assert_called_once()

	async def test_normal(self):
		incident = await startup.initialize(Mock())
		await incident.recovered()
		self.notice.assert_not_called()

	notice_real = staticmethod(startup.notify)

	async def test_post_only_to_owner(self):
		with patch.multiple(startup.config, OWNER_ID=12, BOT_TOKEN='123:dummy'), patch.object(startup, 'HTTPSConnection') as connect:
			response = connect.return_value.getresponse.return_value
			response.status = 200
			response.read.return_value = b'{"ok":true}'
			self.assertTrue(await self.notice_real('notice'))
			args = connect.return_value.request.call_args.args
			self.assertEqual(startup.json.loads(args[2]), dict(chat_id=12, text='notice'))
			connect.return_value.close.assert_called_once()

	async def test_failed_start_does_not_connect(self):
		import main
		self.init.side_effect = InvalidTag()
		with patch.object(main, 'TelegramClient') as client, patch.object(main, 'setup_logging'), patch.object(main.os,'umask'), self.assertRaises(SystemExit):
			await main.main()
		client.assert_not_called()
		self.notice.assert_awaited_once()
