"""R17: سلوك الدوال المساعدة التي قُسمت إليها المسارات الملموسة، بما فيها مسارات الفشل."""
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, patch

from telethon import errors

from database import models
from handlers.owner import members
from handlers.user import block_transfer, kick_all, sending_task
from tests.support import Case


class Helpers(Case):
	async def test_kick_progress_edit_failure_is_swallowed(self):
		# R17: فشل تعديل شاشة التقدم لا يوقف الطرد.
		status = AsyncMock()
		status.edit.side_effect = OSError()
		await kick_all.progress(status, 2, 'Team', 10, '?')
		status.edit.assert_awaited_once()
		await kick_all.progress(None, 2, 'Team', 10, '?')
		await kick_all.progress(status, 2, 'Team', 9, '?')

	async def test_kick_permission_read_failure_means_no_permission(self):
		# R17: تعذّر قراءة الصلاحية يُعامل كسحبها.
		client = AsyncMock()
		client.get_permissions.side_effect = OSError()
		self.assertFalse(await kick_all.allowed(client, Record(), Record(id=2)))

	async def test_kick_entry_reports_generic_failure(self):
		# R17: فشل فحص الصلاحية بغير ChatAdminRequired يُسجَّل ويُبلغ بالمنع.
		client = AsyncMock()
		client.get_me.side_effect = OSError()
		with patch.object(kick_all, 'send_notification') as notice:
			self.assertIsNone(await kick_all.permission_entry(2, client, Record()))
		notice.assert_awaited_once()

	async def test_kick_retry_after_floodwait_skips_unknown_error(self):
		# R17: خطأ غير معروف في المحاولة الثانية يُحسب تخطياً بلا توقف.
		client = AsyncMock()
		client.kick_participant.side_effect = [errors.FloodWaitError(None, capture=1), OSError()]
		with patch.object(kick_all.asyncio, 'sleep', AsyncMock()):
			self.assertEqual(await kick_all.kick_one(client, Record(), Record(id=2), 7, Record(id=3)), 'skipped')

	async def test_send_reference_resolution_falls_back_to_mention(self):
		# R17: فشل حلّ المرجع يرجع إلى المنشن بدل كسر الحلقة.
		with patch.object(sending_task.reply_target, 'resolve', AsyncMock(side_effect=OSError())):
			self.assertEqual(await sending_task.resolve_candidate(AsyncMock(), 2, 7, 55, 9), (None, 9))

	async def test_member_perm_and_reset_helpers(self):
		# R17: تبديل صلاحية واحدة، والتصفير يقع على القيود القائمة وحدها.
		await models.add_user(5, 'member')
		event = Record(sender_id=1, data=b'member_perms_5')
		with patch.object(members, 'member_permissions', AsyncMock()) as shown:
			await members.perm_action(event, None, 5, ['monitor'])
		shown.assert_awaited_once()
		from utils import ui
		from managers import permissions
		with patch.object(members, 'members_dashboard', AsyncMock()) as dash, patch.dict(ui.last_messages, {1:23}):
			ui.set_state(1, 'members_dashboard', dict(resettable={5}))
			event.message_id = 21
			await members.reset_action(event, None, 5)
			self.assertFalse(permissions.allowed(5, 'monitor'))
			event.message_id = 23
			await members.reset_action(event, None, 5)
		dash.assert_awaited_once()
		self.assertFalse(members.manageable(None, 5))
		self.assertFalse(members.manageable({'is_approved': 1}, 1))
		self.assertTrue(members.manageable({'is_approved': 1}, 5))

	async def test_unreachable_chat_releases_reservation(self):
		# R17: تعذّر قراءة المحادثة يُحرّر الحجز ويُنبّه بلا استثناء.
		await models.update_settings(2, block_transfer=1)
		event = Record(client=AsyncMock(), chat_id=7, get_input_chat=AsyncMock(side_effect=OSError()),
			message=Record(id=11, message='x', date=None, out=False))
		with patch.object(block_transfer, 'original', lambda msg: True), \
			patch.object(block_transfer, 'classify', lambda msg: ('transfer', 'name', b'data')), \
			patch.object(block_transfer, 'send_notification', AsyncMock()) as notice, \
			patch.object(block_transfer, 'critical', AsyncMock()) as alarm:
			self.assertTrue(await block_transfer.check_block_transfer(event, 2))
		notice.assert_awaited_once()
		alarm.assert_awaited_once()
