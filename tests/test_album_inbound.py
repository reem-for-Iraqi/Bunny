"""البند 89: ألبوم وارد واحد = رد واحد وعنصر واحد، وحذف كل أجزائه عند الكتم."""
import asyncio
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch

from database import models
from handlers.user import interaction_reply, sending_task
from handlers.user import mute_incoming
from managers import client_events, process_manager
from tests.support import Case


def part(mid, grouped_id, delete=None):
	return Record(id=mid, chat_id=7, sender_id=5, out=False, is_group=True, client=AsyncMock(),
		message=Record(id=mid, grouped_id=grouped_id, fwd_from=None, message='', date=None),
		delete=delete or AsyncMock())


class Album(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.object(client_events, 'ALBUM_DELAY', 0))
		self.enterContext(patch.multiple(client_events, albums={}))
		self.send = self.enterContext(patch.object(sending_task, 'send_item'))

	async def deliver(self, events):
		# R11: انتظار حتمي حتى ينتهي تجميع الألبوم ومعالجته بدل مهلة ثابتة قد تقصر تحت البطء.
		for event in events:
			await client_events._handle_message(event, 2)
		for _ in range(200):
			await asyncio.sleep(0.01)
			if not client_events.albums and not process_manager.handlers.get(2):
				return

	def interaction(self, items):
		state = interaction_reply.InteractionState(items, '', '', None, 1)
		process_manager.active_processes.setdefault(2, {})[7] = state
		return state

	async def test_three_parts_one_reply_one_item(self):
		state = self.interaction(['A', 'B'])
		await self.deliver([part(1, 71), part(2, 71), part(3, 71)])
		self.assertEqual(self.send.await_count, 1)
		self.assertEqual(list(state.items), ['B'])
		self.assertFalse(client_events.albums)

	async def test_separate_media_not_grouped(self):
		self.interaction(['A', 'B'])
		await self.deliver([part(1, 71), part(2, 72)])
		self.assertEqual(self.send.await_count, 2)

	async def test_mute_deletes_every_part(self):
		await models.add_muted_user(2, 7, 'lab', 5, 'test')
		parts = [part(1, 71), part(2, 71), part(3, 71)]
		await self.deliver(parts)
		for event in parts:
			event.delete.assert_awaited_once()
		self.send.assert_not_awaited()

	async def test_buffered_album_is_dropped_when_the_session_stops(self):
		# R11: فحص الجلسة بعد التجميع — ألبوم حساب أُوقف لا يُستهلك ولا يُحذف.
		await models.add_muted_user(2, 7, "lab", 5, "test")
		parts = [part(1, 71), part(2, 71)]
		for event in parts:
			await client_events._handle_message(event, 2)
		process_manager.blocked.add(2)
		await asyncio.sleep(0.05)
		for event in parts:
			event.delete.assert_not_awaited()
		self.assertFalse(client_events.albums)
	async def test_failed_part_delete_blocks_reply(self):
		await models.add_muted_user(2, 7, 'lab', 5, 'test')
		await models.add_list(2, 'lab', ['A', 'B'])
		await models.update_settings(2, mute_reply=1, active_list_id=1)
		self.enterContext(patch.object(sending_task, 'send_item'))
		failing = part(2, 71, delete=AsyncMock(side_effect=RuntimeError('denied')))
		parts = [part(1, 71), failing, part(3, 71)]
		await self.deliver(parts)
		for event in parts:
			event.delete.assert_awaited_once()
		sending_task.send_item.assert_not_awaited()
