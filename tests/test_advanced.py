import asyncio
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch

from handlers.owner import advanced, advanced_view
from handlers.user import client_events
from managers import health
from managers import process_manager as pm
from tests.support import Case


class Advanced(Case):
	async def test_owner_only(self):
		for uid, private in ((2,True),(1,False)):
			with patch.object(advanced,'route',AsyncMock()) as route:
				await advanced.handle(Record(sender_id=uid,is_private=private),None)
				route.assert_not_awaited()

	async def test_stop_members(self):
		for uid in (1,2,3):
			for k in range(5):
				await pm.start(uid,k,'delete',asyncio.sleep(60))
		self.assertEqual(pm.member_counts(),(10,2))
		with patch.object(pm,'send_notification',AsyncMock()) as send:
			self.assertEqual(await pm.stop_members(),10)
			send.assert_not_awaited()
		self.assertEqual(len(pm.active_processes[1]),5)
		self.assertTrue(await pm.start(2,0,'send',asyncio.sleep(60)))

	async def test_duplicate(self):
		event = Record(out=True,message=Record(id=4),chat_id=11)
		with patch.dict(client_events.seen,clear=True):
			self.assertFalse(client_events.duplicate(event,2))
			self.assertTrue(client_events.duplicate(event,2))
			self.assertFalse(client_events.duplicate(event,3))

	async def test_duplicate_inbound(self):
		event = Record(out=False,message=Record(id=4),chat_id=11)
		with patch.dict(client_events.seen,clear=True):
			self.assertFalse(client_events.duplicate(event,2))
			self.assertTrue(client_events.duplicate(event,2))
			self.assertFalse(client_events.duplicate(Record(out=False,message=None,chat_id=11),2))

	async def test_report(self):
		self.assertIn('MiB',health.report(1))

	async def test_unbound_save(self):
		with patch.object(advanced.archive,'password'), patch.object(advanced_view,'show',AsyncMock()):
			await advanced.route(None,None,'save')
			self.assertEqual(advanced.ui.get_state(1),'backup_bind')
			advanced.ui.set_state(1,None)

	async def test_recovery_restart(self):
		bot = AsyncMock()
		with patch.object(advanced.recovery,'rescue',True), patch.object(advanced.recovery,'confirm',AsyncMock()):
			with patch.object(advanced_view,'show',side_effect=OSError()), patch.object(advanced.ui, 'send_notification') as notify:
				await advanced.route(None,bot,'apply_example')
			notify.assert_awaited_once_with(1, advanced_view.label('restored'), urgent=True)
			await asyncio.sleep(0)
			bot.disconnect.assert_awaited_once()

	async def test_draft_save(self):
		from handlers.user.list_editor import editing
		advanced.ui.set_state(2,'list_ask_content')
		advanced.ui.touched[2] -= 920
		editing.add(2)
		try:
			health.cleanup()
			self.assertEqual(advanced.ui.get_state(2),'list_ask_content')
		finally:
			editing.discard(2)
		health.cleanup()
		self.assertIsNone(advanced.ui.get_state(2))
