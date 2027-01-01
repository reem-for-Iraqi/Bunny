import inspect
import string
from types import SimpleNamespace as Row
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from telethon import TelegramClient, errors, types

from handlers.user import kick_all, monitor_notices, mute_cmd
from handlers.user.kick_sweep import Bar
from managers import limits, session_manager
from tests.support import Case
from utils import links, ui
from utils import localization as i18n

ROOM = types.Channel(77, 'Room', types.ChatPhotoEmpty(), None, megagroup=True)
OPEN = types.Channel(78, 'Open', types.ChatPhotoEmpty(), None, username='open_room')
SAM = types.User(9, first_name='😀Sam')
DANA = types.User(8, first_name='Dana', username='dana')


def covered(text):
	raw = text.encode('utf-16-le')
	return [(raw[start * 2:(start + length) * 2].decode('utf-16-le'), target) for start, length, target in text.marks]


class Names(TestCase):
	def test_every_template_fills_like_plain_formatting(self):
		for groups in i18n.messages.values():
			# ملخصات الدليل تحمل مراجع أسماء أزرار، لا حقول رسائل.
			for template in (text for group, texts in groups.items() if group != 'guide_summary' for text in texts.values() if isinstance(text, str) and '{' in text):
				fields = {field for _, field, _, _ in string.Formatter().parse(template) if field}
				values = {field: f'😀{{{field}}}' for field in fields}
				linked = links.fill(template, {field: links.marked(value, 'https://t.me/x') for field, value in values.items()})
				self.assertEqual(linked, template.format(**values))
				self.assertEqual({part for part, _ in covered(linked)}, set(values.values()))

	def test_destination_prefers_the_public_name(self):
		extra = types.User(5, first_name='x', usernames=[types.Username('old'), types.Username('active_one', active=True)])
		for entity, target in ((DANA, 'https://t.me/dana'), (SAM, 9), (extra, 'https://t.me/active_one'), (types.User(9, deleted=True), None), (OPEN, 'https://t.me/open_room'),
				(ROOM, 'https://t.me/c/77/1'), (types.Chat(6, 'Small', None, 3, None, 1), None), (None, None), (Row(username='bad name'), None), (Row(username=5), None)):
			self.assertEqual(links.target(entity), target)
		self.assertEqual(links.marked('', 'https://t.me/x').marks, ())

	def test_longer_text_keeps_the_places(self):
		text = i18n.text(2, 'delete.summary', title='😀', chat=links.named(OPEN, 'Open')) + ' end'
		self.assertEqual(covered(text), [('Open', 'https://t.me/open_room')])
		self.assertEqual(covered(links.join('😀', ('a', text, links.named(SAM, '😀Sam')))), [('Open', 'https://t.me/open_room'), ('😀Sam', 9)])
		self.assertNotIsInstance(i18n.text(2, 'delete.summary', title='x', chat='Open'), links.Text)

	def test_library_accepts_the_options(self):
		for method in (TelegramClient.send_message, TelegramClient.edit_message):
			for text in ('plain', links.named(OPEN, 'Open')):
				self.assertLessEqual(set(links.options(text)), set(inspect.signature(method).parameters))


class Sending(Case):
	async def test_refused_person_link_still_delivers_the_notice(self):
		text = links.join(' ', (links.named(SAM, '😀Sam'), links.named(OPEN, 'Open')))
		bot = AsyncMock()
		bot.send_message.side_effect = [errors.BadRequestError(None, 'USER_ID_INVALID'), Row(id=1)]
		with patch.object(session_manager, 'bot_client', bot):
			self.assertEqual((await ui.send_notification(2, text)).id, 1)
		first, second = [call.kwargs for call in bot.send_message.await_args_list]
		person, chat = first['formatting_entities']
		self.assertEqual((person.offset, person.length, person.user_id.user_id, chat.offset, chat.url), (0, 5, 9, 6, 'https://t.me/open_room'))
		self.assertEqual([mark.url for mark in second['formatting_entities']], ['https://t.me/open_room'])
		self.assertEqual((first['link_preview'], second['link_preview'], second['silent']), (False, False, True))
		self.assertTrue(all(call.args == (2, text) for call in bot.send_message.await_args_list))

	async def test_other_refusals_are_not_repeated(self):
		for text in ('plain', links.named(OPEN, 'Open')):
			call = AsyncMock(side_effect=errors.BadRequestError(None, 'x'))
			with self.assertRaises(errors.BadRequestError):
				await links.send(call, 2, text)
			call.assert_awaited_once()
		call = AsyncMock()
		await links.send(call, 2, '**plain**')
		call.assert_awaited_once_with(2, '**plain**', parse_mode=None)

	async def test_monitor_names_open_the_person_and_the_group(self):
		bot = AsyncMock()
		bot.send_message.return_value = Row(id=3, message=None, date=None)
		event = Row(chat_id=-10077, sender_id=8, get_sender=AsyncMock(return_value=DANA), get_chat=AsyncMock(return_value=ROOM),
			message=Row(id=5, message='{chat_name} **hi**'), client=Row(get_messages=AsyncMock(return_value=None)))
		with patch.object(session_manager, 'bot_client', bot):
			await monitor_notices.send_notice(2, event, False)
		call = bot.send_message.await_args
		self.assertEqual(call.args[1], 'Dana، Room: {chat_name} **hi**')
		self.assertEqual(covered(call.args[1]), [('Dana', 'https://t.me/dana'), ('Room', 'https://t.me/c/77/1')])
		self.assertEqual(len(call.kwargs['formatting_entities']), 2)

	async def test_failed_mute_names_the_person(self):
		event = Row(chat=ROOM, chat_id=-10077, client=Row(get_permissions=AsyncMock(return_value=Row(is_creator=False, delete_messages=False))), delete=AsyncMock(),
			message=Row(id=6, reply_to_msg_id=5), get_reply_message=AsyncMock(return_value=Row(id=5, sender_id=9, sender=SAM)))
		with patch.object(mute_cmd, 'send_notification', AsyncMock()) as notice:
			await mute_cmd.process_mute_command(event, 2, 'mute', 'mute', 'unmute')
		text = notice.await_args.args[1]
		self.assertEqual(text, 'تعذّر كتم «😀Sam» في Room. السبب: ' + i18n.text(2, 'mute.no_rights') + '.')
		self.assertEqual(covered(text), [('😀Sam', 9), ('Room', 'https://t.me/c/77/1')])

	async def test_kick_and_send_reports_link_the_chat(self):
		status = Row(id=4, edit=AsyncMock())
		name = links.named(OPEN, 'Open')
		await kick_all.finish(2, status, i18n.text(2, 'kickall.done', chat=name, kicked=1, skipped=0, before=2, after=1))
		await Bar(2, status, name, 5).kicking(1)
		for call in status.edit.await_args_list:
			self.assertEqual([mark.url for mark in call.kwargs['formatting_entities']], ['https://t.me/open_room'])
		shown = await limits.chat_title(Row(get_entity=AsyncMock(return_value=ROOM)), 7)
		self.assertEqual((shown, covered(shown)), ('Room', [('Room', 'https://t.me/c/77/1')]))
