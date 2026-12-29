"""Explicit defect reproductions. Run with python -m unittest -v tests.known_issues.

These assert the intended behavior. Move each to the regression suite after
its production fix. Do not turn failures into successful assertions.
"""
import asyncio
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch

from database import models
from handlers.common import start
from managers import health, linking
from tests.support import Case
from utils import ui


class OpenIssues(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(ui, user_states={}, user_data={}, touched={}))
		self.enterContext(patch.dict(ui.last_messages, clear=True))
		self.enterContext(patch.object(linking, 'attempts', {}))

	async def test_f04_expired_attempt_clears_prompt(self):
		user = 2
		client = AsyncMock()
		ui.set_state(user, 'auth_code')
		linking.attempts[user] = {'client': client, 'timer': asyncio.current_task()}
		with patch.object(linking, 'lifetime', 0):
			await linking.expire(user)
		health.cleanup()
		client.disconnect.assert_awaited_once()
		self.assertNotIn(user, linking.attempts)
		self.assertIsNone(ui.get_state(user), 'Expired input state still active')

	async def test_f88_pause_updates_original_dashboard(self):
		await models.save_session(2, 'offline-fixture')
		await models.update_settings(2, is_active=1)
		bot = AsyncMock()
		bot.edit_message.return_value = Record(id=10)
		bot.send_message.return_value = Record(id=11)
		ui.last_messages[2] = 10
		actor = Record(sender_id=2, message_id=10, answer=AsyncMock(), data=b'toggle_script')
		await start.toggle_script_handler(actor, bot)
		self.assertFalse((await models.get_settings(2))['is_active'])
		self.assertEqual(ui.last_messages[2], 10, 'Original dashboard was replaced')
		bot.send_message.assert_not_awaited()
		bot.edit_message.assert_awaited_once()
		self.assertEqual(bot.edit_message.await_args.args[:2], (2, 10))
