import asyncio
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch
from telethon import types
from database import models
from handlers.user.delete import tasks, engine
from managers import process_manager as manager
from tests.support import Case
class History:
	def __init__(self, size=12, album=()):
		self.data = {i: Record(id=i, grouped_id=71 if i in album else None,
							  sender_id=1 if i%2 else 2, out=bool(i%2))
					 for i in range(1, size+1)}
		self.sent = []
		self.after_first = None

	async def get_entity(self, chat):
		return types.User(id=chat)

	async def get_me(self):
		return Record(id=1)

	async def get_messages(self, chat, ids=None, limit=None):
		if ids is None:
			return [self.data[i] for i in sorted(self.data, reverse=True)[:limit]]
		if isinstance(ids, list):
			return [self.data.get(i) for i in ids]
		return self.data.get(ids)

	async def iter_messages(self, chat, min_id=0, max_id=0, **options):
		self.options = options
		for i in sorted(self.data, reverse=True):
			if min_id < i and (not max_id or i < max_id):
				yield self.data[i]

	async def delete_messages(self, chat, ids):
		self.sent.append(list(ids))
		if self.after_first and len(self.sent)==1:
			await self.after_first()

	def targets(self):
		return [i for batch in self.sent for i in batch]

class Operations(Case):
	async def test_limit(self):
		with patch.object(manager, 'send_notification', AsyncMock()):
			for i in range(5):
				self.assertTrue(await manager.start(1, i, 'delete', asyncio.sleep(60)))
			self.assertFalse(await manager.start(1, 5, 'kick', asyncio.sleep(60)))
			self.assertFalse(await manager.start(1, 0, 'send', asyncio.sleep(60)))
			self.assertTrue(await manager.start(2, 0, 'send', asyncio.sleep(60)))
			old = manager.active_processes[1][0]
			self.assertEqual(await manager.stop(1, 0), 1)
			await manager.start(1, 0, 'kick', asyncio.sleep(60))
			manager.remove_process(1, 0, old)
			self.assertTrue(manager.is_running(1, 0))
			self.assertEqual(await manager.stop(1), 5)
			self.assertTrue(manager.is_running(2, 0))

	async def test_range(self):
		client = History(20012)
		with patch.object(engine, 'send_notification', AsyncMock()):
			await tasks.handle_delete_range(Record(client=client,chat_id=10), 2, 20011, 2)
		self.assertEqual(client.targets(), list(range(20011, 1, -1)))

	async def test_range_all_senders(self):
		client = History(20012)
		with patch.object(engine, 'send_notification', AsyncMock()):
			await tasks.handle_delete_range(Record(client=client, chat_id=10), 2, 20011, 2)
		# قرار المالك: النطاق بعلامتين بلا ردّ يحذف كل الرسائل بينهما أياً كان مرسلها.
		self.assertNotIn('from_user', client.options)
		self.assertEqual({client.data[i].sender_id for i in client.targets()}, {1, 2})

	async def test_range_person(self):
		client = History(20012)
		client.data[17].sender_id = 7
		with patch.object(engine, 'send_notification', AsyncMock()):
			await tasks.handle_delete_range(Record(client=client, chat_id=10), 2, 20011, 2, target_id=7)
		self.assertEqual(client.options, {'from_user': 7})
		self.assertEqual(client.targets(), [17])
		self.assertTrue(client.targets())

	async def test_album(self):
		client = History(110, (60,61,62))
		await models.toggle_excluded_messages(10, [62], 71)
		client.after_first = lambda: models.toggle_excluded_messages(10, [1])
		with patch.object(engine, 'send_notification', AsyncMock()):
			await tasks.handle_delete_messages(Record(client=client,chat_id=10), 2)
		self.assertEqual(set(client.targets()), set(range(2, 111)) - {60,61,62})

	async def test_permission(self):
		client = History()
		client.get_permissions = AsyncMock(side_effect=TimeoutError)
		with patch.object(asyncio, 'sleep', AsyncMock()):
			self.assertFalse(await engine.has_delete_permission(client, object.__new__(types.Chat), 10))
		self.assertEqual(client.get_permissions.await_count, 4)

	async def test_own(self):
		client = History()
		with patch.object(engine, 'send_notification', AsyncMock()):
			await tasks.handle_delete_my_messages(Record(client=client,chat_id=10), 2)
		self.assertEqual(client.targets(), [11,9,7,5,3,1])
