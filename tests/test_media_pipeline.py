"""Media from the member's message to the sent copy, with real Telethon types and no network."""
import asyncio
import gc
import json
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, Mock, patch

from telethon import errors, types, utils
from telethon.tl import tlobject

from database import media, models
from handlers.user import draft_downloads as queue
from handlers.user import item_sender, list_albums, list_cycle, list_items, list_media, list_text, lists
from handlers.user import list_editor as editor
from handlers.user import sending_task as sender
from handlers.user.media_attributes import describe, upload_options
from managers import media_cache as cache
from managers import permissions
from tests import test_functional_ui as screens
from tests.support import Case
from utils import localization as i18n
from utils import ui

HANDLE = 1000


def document(uid=1, attributes=(), mime='image/webp', size=4, reference=b'ref'):
	return types.Document(uid, HANDLE + uid, reference, None, mime, size, 1, list(attributes))


def sent(uid=1, **values):
	"""What Telegram returns after an upload."""
	return Row(media=types.MessageMediaDocument(document=document(uid, **values)))


class Client:
	"""Records uploads. A string means a local file, anything else a reusable reference."""
	def __init__(self, *failures):
		self.failures = list(failures)
		self.calls = []
		self.texts = []

	async def send_file(self, chat, file, **options):
		self.calls.append((file if isinstance(file, (str, list)) else file.id, options))
		failure = self.failures.pop(0) if self.failures else None
		if failure:
			raise failure
		return sent(len(self.calls))

	async def send_message(self, chat, text, **options):
		self.texts.append(text)

	async def get_entity(self, uid):
		return Row(first_name='Dana')

	async def get_input_entity(self, uid):
		return f'peer {uid}'


class Workspace(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(chdir(self.root))
		self.enterContext(patch.multiple(cache, _entries=cache.OrderedDict(), _size=0))
		Path('data/media/2').mkdir(parents=True)

	def file(self, name='item', content=b'data'):
		path = Path('data/media/2') / name
		path.write_bytes(content)
		return path

	def item(self, kind='media', name='item', **values):
		path = Path('data/media/2') / name
		if not path.exists():
			self.file(name)
		return dict(type=kind, file_path=path.as_posix(), **values)


class Cache(Workspace):
	def check_size(self):
		"""The byte budget must equal what is really held, or the limit drifts over time."""
		self.assertEqual(cache._size, sum(entry[2] for entry in cache._entries.values()))

	async def test_reference_is_kept_per_client_and_expires_when_idle(self):
		first, second = Client(), Client()
		path = self.file().resolve()
		with patch.object(cache, 'monotonic', return_value=100) as clock:
			key, handle = cache.lookup(first, path)
			self.assertIsNone(handle)
			cache.remember(key, sent(7))
			self.assertEqual(cache.lookup(first, path)[1].id, 7)
			self.assertIsNone(cache.lookup(second, path)[1])
			self.check_size()
			# كل استخدام يجدد المهلة.
			clock.return_value = 100 + cache.IDLE - 1
			self.assertEqual(cache.lookup(first, path)[1].id, 7)
			clock.return_value += cache.IDLE - 1
			self.assertEqual(cache.lookup(first, path)[1].id, 7)
			clock.return_value += cache.IDLE
			self.assertIsNone(cache.lookup(first, path)[1])
		self.assertFalse(cache._entries)
		self.assertEqual(cache._size, 0)

	async def test_least_recently_used_leaves_first(self):
		client = Client()
		keys = [cache.lookup(client, Path(f'/{name}'))[0] for name in 'abc']
		with patch.object(cache, 'MAX_ENTRIES', 2):
			for number, key in enumerate(keys[:2], 1):
				cache.remember(key, sent(number))
			cache.lookup(client, Path('/a'))
			cache.remember(keys[2], sent(3))
			self.check_size()
		self.assertEqual([key[1] for key in cache._entries], [Path('/a'), Path('/c')])

	async def test_byte_budget_is_exact(self):
		client = Client()
		key = cache.lookup(client, Path('/a'))[0]
		cache.remember(key, sent(1))
		size = cache._size
		self.assertEqual(size, len(bytes(utils.get_input_media(sent(1).media).id)) + len(bytes(Path('/a'))))
		cache.forget(key)
		for limit, kept in ((size - 1, 0), (size, 1), (2 * size - 1, 1), (2 * size, 2)):
			with self.subTest(limit=limit), patch.object(cache, 'MAX_BYTES', limit):
				for name in 'ab':
					cache.remember(cache.lookup(client, Path('/' + name))[0], sent(1))
				self.assertEqual(len(cache._entries), kept)
				self.check_size()
				for key in list(cache._entries):
					cache.forget(key)

	async def test_replacing_a_reference_does_not_count_twice(self):
		client = Client()
		key = cache.lookup(client, Path('/a'))[0]
		cache.remember(key, sent(1))
		cache.remember(key, sent(2, reference=b'much longer reference'))
		self.assertEqual(len(cache._entries), 1)
		self.assertEqual(cache.lookup(client, Path('/a'))[1].id, 2)
		self.check_size()

	async def test_deleted_files_and_closed_clients_are_forgotten(self):
		first, second = Client(), Client()
		for client in (first, second):
			for name in 'ab':
				cache.remember(cache.lookup(client, Path('/' + name))[0], sent(1))
		cache.discard_files({Path('/a')})
		self.assertEqual([key[1] for key in cache._entries], [Path('/b')] * 2)
		cache.discard_files(set())
		cache.discard_client(first)
		self.assertIsNone(cache.lookup(first, Path('/b'))[1])
		self.assertIsNotNone(cache.lookup(second, Path('/b'))[1])
		# العميل لا يبقى حيًا بسبب الذاكرة، ومراجعُه تزول معه.
		del second, client
		gc.collect()
		self.assertFalse(cache._entries)
		self.assertEqual(cache._size, 0)

	async def test_only_reusable_media_is_kept(self):
		client = Client()
		key = cache.lookup(client, Path('/a'))[0]
		photo = types.Photo(5, 6, b'ref', None, [], 1)
		web = types.MessageMediaWebPage(types.WebPageEmpty(1))
		for message in (None, Row(media=None), Row(media=web), sent(1, reference=b''), Row(media=types.MessageMediaDocument())):
			cache.remember(key, message)
			self.assertFalse(cache._entries)
		cache.remember(None, sent(1))
		self.assertFalse(cache._entries)
		cache.remember(key, Row(media=types.MessageMediaPhoto(photo=photo)))
		self.assertEqual(cache.lookup(client, Path('/a'))[1].id, 5)
		# عميل لا يقبل مرجعًا ضعيفًا يعمل دون ذاكرة.
		self.assertEqual(cache.lookup(object(), Path('/a')), (None, None))


class Attributes(Case):
	def round_trip(self, *attributes, kind='media', mime='video/mp4', **item):
		"""Store the description as JSON exactly like a list does, then rebuild the upload."""
		described = describe(Row(document=document(attributes=attributes, mime=mime)))
		stored = json.loads(json.dumps(described))
		return upload_options(dict(type=kind, **stored, **item))

	def same(self, options, *expected):
		self.assertIsInstance(options['attributes'][0], tlobject.TLObject)
		self.assertEqual([item.to_dict() for item in options['attributes']], [item.to_dict() for item in expected])

	def test_video_keeps_size_length_and_streaming(self):
		video = types.DocumentAttributeVideo(duration=3.5, w=640, h=480, supports_streaming=True)
		name = types.DocumentAttributeFilename('clip.mp4')
		options = self.round_trip(video, name)
		self.same(options, video, name)
		self.assertEqual(options['mime_type'], 'video/mp4')
		self.assertIs(options['force_document'], False)
		self.assertIs(options['nosound_video'], True)

	def test_animation_is_not_sent_as_plain_video(self):
		video = types.DocumentAttributeVideo(duration=1, w=10, h=10)
		options = self.round_trip(video, types.DocumentAttributeAnimated())
		self.same(options, video, types.DocumentAttributeAnimated())
		self.assertNotIn('nosound_video', options)
		self.assertIs(options['force_document'], False)

	def test_voice_keeps_its_waveform(self):
		audio = types.DocumentAttributeAudio(duration=9, voice=True, waveform=bytes(range(20)))
		options = self.round_trip(audio, kind='voice', mime='audio/ogg')
		self.same(options, audio)
		self.assertIs(options['voice_note'], True)
		self.assertIs(options['force_document'], False)
		music = types.DocumentAttributeAudio(duration=9, title='song', performer='name')
		options = self.round_trip(music, mime='audio/mpeg')
		self.same(options, music)
		self.assertNotIn('voice_note', options)
		self.assertNotIn('nosound_video', options)

	def test_plain_document_stays_a_document(self):
		image = types.DocumentAttributeImageSize(20, 30)
		options = self.round_trip(image, mime='image/png')
		self.same(options, image)
		self.assertIs(options['force_document'], True)

	def test_sticker_keeps_its_pack_and_emoji(self):
		packs = (types.InputStickerSetID(5, 6), types.InputStickerSetShortName('pack'), types.InputStickerSetEmpty())
		for pack in packs:
			with self.subTest(pack=pack):
				image = types.DocumentAttributeImageSize(512, 512)
				options = self.round_trip(types.DocumentAttributeSticker('x', pack), image, kind='sticker', mime='image/webp', alt='🙂')
				self.same(options, image, types.DocumentAttributeSticker('🙂', pack))
				self.assertIs(options['force_document'], False)
				self.assertNotIn('voice_note', options)
		video = types.DocumentAttributeVideo(duration=1, w=512, h=512)
		self.assertNotIn('nosound_video', self.round_trip(video, kind='sticker', mime='video/webm'))

	def test_old_entries_without_a_description_still_upload(self):
		self.assertEqual(describe(Row(document=None)), {})
		self.assertEqual(upload_options(dict(type='media')), {})
		self.assertEqual(upload_options(dict(type='voice')), dict(voice_note=True))
		sticker, = upload_options(dict(type='sticker'))['attributes']
		self.assertEqual(sticker.to_dict(), types.DocumentAttributeSticker('', types.InputStickerSetEmpty()).to_dict())


class Sending(Workspace):
	async def send(self, client, item, **options):
		return await item_sender.send_item(client, 7, item, **options)

	async def test_first_send_uploads_then_reuses_the_reference(self):
		client = Client()
		item = self.item(caption='note')
		path = str(Path(item['file_path']).resolve())
		for _ in range(2):
			await self.send(client, item, prefix='<', suffix='>', reply_to=4)
		self.assertEqual([call[0] for call in client.calls], [path, 1])
		for _, options in client.calls:
			self.assertEqual((options['caption'], options['reply_to']), ('<note>', 4))
		# المرجع يكفي حتى لو حُذف الملف المحلي، ولهذا العميل وحده.
		Path(path).unlink()
		self.assertTrue(list_items.available(item, client))
		self.assertFalse(list_items.available(item))
		self.assertFalse(list_items.available(item, Client()))

	async def test_expired_reference_falls_back_to_the_local_file_once(self):
		for problem in (errors.FileReferenceExpiredError, errors.FileReferenceInvalidError, errors.FileReferenceEmptyError):
			client = Client(None, problem(None))
			item = self.item()
			path = str(Path(item['file_path']).resolve())
			await self.send(client, item)
			await self.send(client, item)
			await self.send(client, item)
			self.assertEqual([call[0] for call in client.calls], [path, 1, path, 3])

	async def test_expired_reference_stops_when_no_longer_wanted_or_possible(self):
		client = Client(None, errors.FileReferenceExpiredError(None))
		item = self.item()
		await self.send(client, item)
		answers = iter([True, False])
		await self.send(client, item, valid=lambda: next(answers))
		self.assertEqual(len(client.calls), 2)
		self.assertFalse(cache._entries)
		client = Client(None, errors.FileReferenceExpiredError(None))
		await self.send(client, item)
		Path(item['file_path']).unlink()
		with self.assertRaises(errors.FileReferenceExpiredError):
			await self.send(client, item)
		self.assertEqual(len(client.calls), 2)

	async def test_uncertain_reuse_is_never_repeated(self):
		client = Client(None, TimeoutError())
		item = self.item()
		await self.send(client, item)
		with self.assertRaises(TimeoutError):
			await self.send(client, item)
		self.assertEqual(len(client.calls), 2)

	async def test_sticker_from_an_invalid_pack_is_sent_without_it(self):
		sticker = self.item('sticker', alt='🙂', document=dict(mime='image/webp', pack=[5, 6]))
		client = Client(errors.StickersetInvalidError(None))
		await self.send(client, sticker, prefix='<', suffix='>')
		self.assertEqual(len(client.calls), 2)
		self.assertNotIn('caption', client.calls[0][1])
		attribute = client.calls[1][1]['attributes'][-1]
		self.assertIsInstance(attribute.stickerset, types.InputStickerSetEmpty)
		self.assertEqual(attribute.alt, '🙂')
		self.assertEqual(len(cache._entries), 1)

	async def test_invalid_pack_is_not_retried_without_reason(self):
		packed = self.item('sticker', document=dict(mime='image/webp', pack=[5, 6]))
		cases = (
			(self.item('sticker'), dict()),
			(self.item('media', document=dict(mime='image/png', image=dict(w=1, h=1))), dict()),
			(packed, dict(valid=iter([True, False]).__next__)),
		)
		for item, options in cases:
			client = Client(errors.StickersetInvalidError(None))
			with self.assertRaises(errors.StickersetInvalidError):
				await self.send(client, item, **options)
			self.assertEqual(len(client.calls), 1)

	async def test_cancelled_item_sends_nothing(self):
		client = Client()
		album = dict(type='album', parts=[self.item(name='a'), self.item(name='b')])
		for item in ('text', self.item(), album):
			await self.send(client, item, valid=lambda: False)
		answers = iter([True, False])
		await self.send(client, album, valid=lambda: next(answers))
		self.assertFalse(client.calls or client.texts)

	async def test_album_with_one_part_left_and_the_ten_part_limit(self):
		client = Client()
		one = dict(type='album', parts=[self.item(name='a', caption='only'), 'damaged'])
		await self.send(client, one, prefix='<', suffix='>', reply_to=3)
		(file, options), = client.calls
		self.assertEqual((file, options['caption'], options['reply_to']),
			(str(Path('data/media/2/a').resolve()), '<only>', 3))
		await self.send(client, dict(type='album', parts=[]))
		self.assertEqual(len(client.calls), 1)
		ten = dict(type='album', parts=[self.item(name=f'p{n}') for n in range(10)])
		await self.send(client, ten, mention_id=9, suffix='!')
		files, options = client.calls[-1]
		self.assertEqual([path.name for path in files], [f'p{n}' for n in range(10)])
		self.assertEqual(options['caption'], ['Dana', *[''] * 8, '!'])
		[[mark], *others] = options['formatting_entities']
		self.assertEqual((mark.offset, mark.length, mark.user_id), (0, 4, 'peer 9'))
		self.assertEqual(others, [[]] * 9)
		self.assertNotIn('parse_mode', options)
		client.get_input_entity = AsyncMock(side_effect=ValueError)
		await self.send(client, ten, mention_id=9)
		self.assertEqual(client.calls[-1][1]['formatting_entities'], [[]] * 10)

	async def test_text_mention_marks_only_the_name(self):
		client = AsyncMock()
		client.get_entity.return_value = Row(first_name='D😀')
		await self.send(client, 'hello **you**', prefix='- ', suffix=' .', mention_id=9, reply_to=2)
		call = client.send_message.await_args
		text, marks = call.kwargs['parse_mode'](call.args[1])
		self.assertEqual(text, 'D😀 - hello **you** .')
		self.assertEqual((marks[0].offset, marks[0].length, marks[0].user_id), (0, 3, 9))
		self.assertEqual(call.kwargs['reply_to'], 2)

	async def test_rejected_media_is_skipped_but_rejected_text_is_not_hidden(self):
		problem = errors.MediaInvalidError(None)
		self.assertIs(await sender.try_item(Client(problem), 7, self.item()), False)
		client = AsyncMock()
		client.send_message.side_effect = problem
		with self.assertRaises(errors.MediaInvalidError):
			await sender.try_item(client, 7, 'text')
		self.assertEqual(await sender.try_item(Client(TimeoutError()), 7, self.item()), sender.UNKNOWN)
		self.assertIs(await sender.try_item(Client(), 7, self.item()), True)
		with self.assertRaises(OSError):
			await sender.try_item(Client(OSError()), 7, self.item())

	async def test_availability_of_every_kind(self):
		self.file('empty', b'')
		cases = (('text', True), (dict(type='text', content='x'), True), (self.item('voice'), True),
			(dict(type='media', file_path='data/media/2/empty'), False), (dict(type='media', file_path='data/media/2/none'), False),
			(dict(type='media', file_path='data/media/2'), False), (dict(type='media', file_path='../secret'), False),
			(dict(type='media'), False), (dict(type='album', parts=[]), False), (dict(type='album'), False),
			(dict(type='album', parts=[self.item(), self.item(name='b')]), True))
		for item, expected in cases:
			with self.subTest(item=item):
				self.assertIs(list_items.available(item), expected)

	async def test_length_limit_counts_letters_only(self):
		limit = list_items.MAX_ITEM_CHARS
		self.assertFalse(list_items.too_long('ا' * limit + ' .،' * 50))
		self.assertTrue(list_items.too_long('ا' * (limit + 1)))
		self.assertTrue(list_items.too_long(dict(type='text', content='a' * (limit + 1))))
		self.assertFalse(list_items.too_long(self.item(caption='a' * (limit + 1))))

	async def test_formatted_text_keeps_the_account_link(self):
		peer = types.InputPeerUser(9, 1)
		bold = dict(type='bold', offset=0, length=5)
		for found, marks in ((dict(return_value=peer), [(types.InputMessageEntityMentionName, 0, 6)]), (dict(side_effect=ValueError), [])):
			client = AsyncMock()
			client.get_entity.return_value = types.User(9, first_name='سام😀x')
			client.get_input_entity = AsyncMock(**found)
			await item_sender.send_item(client, 7, dict(type='text', content='مرحبا بك', entities=[bold]), mention_id=9)
			client.send_message.assert_awaited_once()
			call = client.send_message.await_args
			self.assertEqual(call.args, (7, 'سام😀x مرحبا بك'))
			sent = call.kwargs['formatting_entities']
			self.assertEqual([(type(mark), mark.offset, mark.length) for mark in sent], [*marks, (types.MessageEntityBold, 7, 5)])
			if marks:
				self.assertEqual(sent[0].user_id, peer)

	async def test_formatting_must_fit_whole_characters(self):
		def build(*entities, content='a😀b', name=''):
			return list_items.build_entities(dict(entities=list(entities)), name, '', content, '')
		good = dict(type='bold', offset=1, length=2)
		mark, = build(good)
		self.assertIsInstance(mark, types.MessageEntityBold)
		self.assertEqual((mark.offset, mark.length), (1, 2))
		link, = build(dict(type='texturl', offset=0, length=1, url='https://example.com'))
		self.assertEqual(link.url, 'https://example.com')
		self.assertEqual(build(dict(type='pre', offset=0, length=1, language=5))[0].language, '')
		bad = (dict(good, offset=2), dict(good, length=1), dict(good, length=0), dict(good, length=-1), dict(good, offset=True),
			dict(good, length='2'), dict(good, type='unknown'), dict(good, type=5), 'text', dict(type='texturl', offset=0, length=1),
			dict(type='texturl', offset=0, length=1, url='  '), dict(type='texturl', offset=0, length=1, url=4))
		for entry in bad:
			with self.subTest(entry=entry):
				self.assertIsNone(build(good, entry))
		self.assertIsNone(list_items.build_entities('text', '', '', 'text', ''))
		self.assertIsNone(list_items.build_entities(dict(entities={}), '', '', 'text', ''))
		self.assertIsNone(list_items.build_entities(dict(entities=[]), '', '', 'text', ''))
		bold, = build(good, name='Dana ')
		self.assertEqual(bold.offset, 6)


class Cycles(Workspace):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(permissions, restricted=set(), member_restricted=set()))
		await models.add_list(2, 'mine', ['a', 'b', 'c'])
		await models.update_settings(2, repeat_list=1, active_list_id=1)

	def cycle(self, items='abc', **values):
		return list_cycle.ListCycle(items, list_id=1, **values)

	async def test_shuffle_never_repeats_the_last_item_when_avoidable(self):
		cycle = self.cycle()
		cycle.clear()
		cycle.last = 'a'
		with patch.object(list_cycle.random, 'shuffle', lambda order: None):
			cycle.begin(True)
			self.assertEqual(list(cycle), ['b', 'a', 'c'])
			cycle.clear()
			cycle.begin(False)
			self.assertEqual(list(cycle), ['a', 'b', 'c'])
			same = self.cycle(['a', 'a'])
			same.clear()
			same.last = 'a'
			same.begin(True)
			self.assertEqual(list(same), ['a', 'a'])

	async def test_next_cycle_reads_the_edited_list(self):
		cycle = self.cycle()
		cycle.clear()
		with patch.object(models, 'get_list', wraps=models.get_list) as read:
			self.assertTrue(await cycle.advance(2, None))
			read.assert_not_awaited()
			self.assertEqual(list(cycle), ['a', 'b', 'c'])
			cycle.clear()
			await models.update_list(1, 2, 'mine', ['new', dict(type='media', file_path='data/media/2/none'), 'ا' * 2501])
			self.assertTrue(await cycle.advance(2, None))
			read.assert_awaited_once()
		self.assertEqual(list(cycle), ['new'])
		cycle.clear()
		await models.remove_list(1, 2)
		self.assertFalse(await cycle.advance(2, None))
		self.assertFalse(cycle)

	async def test_repeat_needs_preference_permission_and_list(self):
		cycle = self.cycle()
		self.assertTrue(await cycle.preferences(2))
		await models.update_settings(2, repeat_list=0)
		self.assertFalse(await cycle.preferences(2))
		await models.update_settings(2, repeat_list=1)
		permissions.member_restricted.add((2, 'repeat_list'))
		self.assertFalse(await cycle.preferences(2))
		self.assertFalse(await cycle.advance(2, None))
		permissions.member_restricted.clear()
		self.assertFalse(await list_cycle.ListCycle('abc').preferences(2))
		# السحب أثناء قراءة الإعدادات يمنع الدورة أيضًا.
		async def revoked(uid):
			permissions.member_restricted.add((2, 'repeat_list'))
			return dict(repeat_list=1, random_send=0)
		with patch.object(models, 'get_settings', revoked):
			self.assertIsNone(await cycle.preferences(2))

	async def test_shared_list_stops_when_its_use_is_denied(self):
		cycle = self.cycle(ready=True)
		self.assertTrue(await cycle.refresh(2))
		permissions.member_restricted.add((2, 'ready'))
		self.assertFalse(await cycle.refresh(2))
		self.assertTrue(await self.cycle().refresh(2))

	async def test_reply_cycle_waits_for_the_next_message(self):
		cycle = self.cycle(['a'])
		self.assertTrue(await cycle.prepare_reply(2, None))
		cycle.popleft()
		await cycle.end_reply(2, None)
		self.assertTrue(cycle.waiting)
		self.assertFalse(cycle)
		self.assertTrue(await cycle.prepare_reply(2, None))
		self.assertEqual(list(cycle), ['a'])
		self.assertFalse(cycle.waiting)
		cycle.clear()
		await models.update_settings(2, repeat_list=0)
		await cycle.end_reply(2, None)
		self.assertFalse(cycle.waiting)
		self.assertEqual(cycle.source, ())

	async def test_round_keeps_only_items_that_were_sent(self):
		client = Client(errors.MediaInvalidError(None))
		cycle = list_cycle.ListCycle(['one', self.item(), 'two', dict(type='media', file_path='data/media/2/none')])
		pause = AsyncMock()
		with patch.object(sender.asyncio, 'sleep', pause):
			self.assertTrue(await sender.send_round(client, 7, 2, cycle, '', '', sender.ReplyContext(None, None, None), .5))
		self.assertEqual(client.texts, ['one', 'two'])
		self.assertEqual(cycle.source, ('one', 'two'))
		self.assertEqual(cycle.last, 'two')
		self.assertEqual([call.args for call in pause.await_args_list], [(.5,), (.5,)])
		self.assertFalse(await sender.send_round(client, 7, 2, list_cycle.ListCycle([]), '', '', sender.ReplyContext(None, None, None), 0))

	async def test_queue_step_reports_what_it_consumed(self):
		client = Client()
		items = self.cycle(['ا' * 2501, 'ok'])
		self.assertIs(await item_sender.send_from(items, client, 7), False)
		self.assertIsNone(items.last)
		self.assertIs(await item_sender.send_from(items, client, 7), True)
		self.assertEqual((client.texts, items.last), (['ok'], 'ok'))
		self.assertIs(await item_sender.send_from(items, client, 7), False)

	async def test_task_modes(self):
		async def run(forever, list_id, rounds):
			client = Client()

			async def pause(_):
				if len(client.texts) >= rounds:
					raise asyncio.CancelledError
			with patch.object(sender.asyncio, 'sleep', pause):
				try:
					await sender.task_loop(client, 7, 2, ['x'], '', '', forever, None, None, None, False, .1, list_id)
				except asyncio.CancelledError:
					return client.texts, True
			return client.texts, False
		self.assertEqual(await run(False, None, 5), (['x'], False))
		self.assertEqual(await run(True, None, 3), (['x'] * 3, True))
		self.assertEqual(await run(False, 1, 3), (['x'] * 3, True))
		await models.update_settings(2, repeat_list=0)
		self.assertEqual(await run(True, 1, 3), (['x'], False))

	async def test_interval_has_a_floor_and_list_is_tagged(self):
		settings = await models.get_settings(2)
		event = Row(chat_id=7, client=None)
		started = AsyncMock(return_value=True)
		task = Row()
		for value, interval in ((5, .05), (50, .05), (2500, 2.5), (1800000, 1800), (1800001, 1800), (2 ** 63 - 1, 1800)):
			with patch.object(sender, 'task_loop', Mock()) as loop, patch.object(sender.process_manager, 'start', started), \
					patch.object(sender.process_manager, 'process_for', return_value=task):
				await sender.start_sending_task(event, None, 2, dict(settings, interval_ms=value), ['a'])
				self.assertEqual(loop.call_args.args[-2:], (interval, 1))
				self.assertEqual(task.list_id, 1)
				await sender.start_sending_task(event, None, 2, settings, ['a'], use_list=False)
				self.assertIsNone(loop.call_args.args[-1])
				self.assertIsNone(task.list_id)
		started.reset_mock()
		with patch.object(sender.process_manager, 'start', started):
			await sender.start_sending_task(event, None, 2, settings, [])
		started.assert_not_awaited()


class Downloads(Workspace):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(patch.multiple(ui, user_states={}, user_data={}, touched={}, last_messages={}))
		self.enterContext(patch.object(queue, 'active', set()))
		self.data = dict(items=[], name='list')
		ui.set_state(2, 'list_ask_content', self.data)
		self.gates = {}

	def add(self, name, result=None, fail=False):
		gate = self.gates[name] = asyncio.Event()

		async def download(event, data):
			await gate.wait()
			if fail:
				raise OSError
			return [name] if result is None else result
		return queue.enqueue(Row(sender_id=2), self.data, download)

	async def test_slots_follow_arrival_not_completion(self):
		tasks = [self.add(name) for name in 'abc']
		self.data['items'].append('text')
		self.assertEqual(self.data['items'], [None, None, None, 'text'])
		self.assertEqual(queue.active, set(tasks))
		for name in 'bac':
			self.gates[name].set()
		self.assertEqual(await asyncio.gather(*tasks), [True] * 3)
		await queue.finish(self.data)
		self.assertEqual(self.data['items'], ['a', 'b', 'c', 'text'])
		self.assertFalse(queue.active)
		for key in ('downloads', 'parallel', 'adjustment', 'correction', 'expanded', 'failed'):
			self.assertNotIn(key, self.data)

	async def test_text_file_expands_in_place(self):
		first, second = self.add('file', ['1', '2', '3']), self.add('last')
		self.gates['file'].set()
		await first
		self.assertEqual(self.data['items'], ['1', None])
		self.assertEqual(queue.count(self.data, 9), 2)
		self.assertEqual(queue.count(self.data, 1), 4)
		self.gates['last'].set()
		await second
		await queue.finish(self.data)
		self.assertEqual(self.data['items'], ['1', '2', '3', 'last'])

	async def test_failed_download_leaves_no_gap_and_is_reported(self):
		tasks = [self.add('a'), self.add('bad', fail=True), self.add('c')]
		for name in ('bad', 'c', 'a'):
			self.gates[name].set()
		self.assertEqual(await asyncio.gather(*tasks), [True, False, True])
		self.assertTrue(self.data['failed'])
		await queue.finish(self.data)
		self.assertEqual(self.data['items'], ['a', 'c'])

	async def test_last_slot_failure_removes_only_itself(self):
		self.data['items'].append('kept')
		task = self.add('bad', fail=True)
		self.gates['bad'].set()
		self.assertIs(await task, False)
		self.assertEqual(self.data['items'], ['kept'])

	async def test_two_downloads_per_draft_at_a_time(self):
		running, peak = 0, []

		async def download(event, data):
			nonlocal running
			running += 1
			peak.append(running)
			await asyncio.sleep(0)
			running -= 1
			return ['x']
		tasks = [queue.enqueue(Row(sender_id=2), self.data, download) for _ in range(5)]
		await asyncio.gather(*tasks)
		self.assertEqual(max(peak), 2)

	async def test_limits_refuse_without_reserving(self):
		with patch.object(queue, 'PER_DRAFT', 2):
			self.assertTrue(self.add('a') and self.add('b'))
			self.assertIsNone(self.add('c'))
			self.assertEqual(len(self.data['items']), 2)
		with patch.object(queue, 'TOTAL', 2):
			other = dict(items=[])
			self.assertIsNone(queue.enqueue(Row(sender_id=3), other, None))
			self.assertEqual(other, dict(items=[]))
		await queue.stop_all()

	async def test_replaced_draft_ignores_late_results(self):
		task = self.add('late')
		self.gates['late'].set()
		ui.user_data[2] = dict(items=[])
		self.assertIsNone(await task)
		self.assertEqual(self.data['items'], [None])
		self.assertNotIn('failed', self.data)
		download = AsyncMock()

		async def prepare():
			return Row(sender_id=2)
		task = queue.enqueue(Row(sender_id=2), self.data, download, prepare)
		self.assertIsNone(await task)
		download.assert_not_awaited()

	async def test_count_is_corrected_every_ten_and_at_the_end(self):
		self.data.update(downloads={object()}, items=[None] * 3, adjustment=5)
		self.assertEqual(queue.count(self.data, 3), 3)
		self.data['added'] = 9
		self.assertEqual(queue.count(self.data, 0), 3)
		self.assertEqual(queue.count(self.data, 1), 8)
		self.data.update(downloads=set(), adjustment=6, added=1)
		self.assertEqual(queue.count(self.data, 0), 9)

	async def test_shutdown_cancels_downloads_and_keeps_other_forms(self):
		task = self.add('a')
		ui.set_state(3, 'list_ask_name', dict(is_ready=False))
		await asyncio.sleep(0)
		await queue.stop_all()
		self.assertTrue(task.cancelled())
		self.assertFalse(queue.active)
		self.assertIsNone(ui.get_state(2))
		self.assertEqual(ui.get_state(3), 'list_ask_name')


class Editor(screens.ScreenCase):
	def message(self, content=b'data', name='.jpg', mime='image/jpeg', **values):
		fields = dict(document=None, photo=None, sticker=None, voice=None, message='', media=object(), grouped_id=None, id=1, text='',
			file=Row(ext=name, mime_type=mime, emoji='🙂')) | values

		async def download_media(message, file):
			if file is bytes:
				return content
			if content is not None:
				Path(file).write_bytes(content)
				return file
		return Row(sender_id=2, chat_id=2, client=Row(download_media=download_media), message=Row(**fields), delete=AsyncMock(),
			answer=AsyncMock(), data=b'')

	def stored(self):
		return sorted(path.name for path in Path('data/media').rglob('*') if path.is_file())

	async def test_each_kind_is_saved_with_its_text(self):
		size = types.PhotoSize('x', 1, 1, 4)
		photo = types.Photo(1, 1, b'', None, [types.PhotoSizeEmpty('s'), types.PhotoSize('m', 1, 1, 2), size], 1)
		cases = (
			(dict(photo=photo, message='note'), dict(type='media', caption='note')),
			(dict(voice=True, document=document(mime='audio/ogg'), name='.ogg'), dict(type='voice', caption='')),
			(dict(sticker=True, document=document(), name='.webp'), dict(type='sticker', alt='🙂')),
		)
		for values, expected in cases:
			data = {}
			item, = await list_media.download(self.message(**values), data)
			path = Path(item.pop('file_path'))
			description = item.pop('document', None)
			self.assertEqual(item, expected)
			self.assertEqual(description and description['mime'], values.get('document') and values['document'].mime_type)
			self.assertEqual(path.read_bytes(), b'data')
			self.assertEqual(path.parent.as_posix(), 'data/media/2')
			self.assertEqual(path.suffix, values.get('name', '.jpg'))
			self.assertEqual(data['drafts'], {str(path)})

	async def test_unsafe_extension_is_replaced(self):
		for name in ('', '.a/b', '.' + 'x' * 17, 'exe', '.j pg'):
			item, = await list_media.download(self.message(name=name), {})
			self.assertTrue(item['file_path'].endswith('.bin'), name)
		item, = await list_media.download(self.message(name='.' + 'x' * 16), {})
		self.assertTrue(item['file_path'].endswith('.' + 'x' * 16))

	async def test_incomplete_download_is_refused_and_removed(self):
		short = dict(document=document(size=5))
		photo = types.Photo(1, 1, b'', None, [types.PhotoSize('x', 1, 1, 9)], 1)
		for event in (self.message(**short), self.message(content=b''), self.message(content=None), self.message(photo=photo)):
			data = {}
			with self.assertRaises(ValueError):
				await list_media.download(event, data)
			self.assertFalse(self.stored())
			self.assertFalse(data)

	async def test_size_is_compared_only_when_telegram_states_it(self):
		progressive = types.Photo(1, 1, b'', None, [types.PhotoSizeProgressive('x', 1, 1, [3, 9])], 1)
		video = types.Photo(1, 1, b'', None, [types.PhotoSize('x', 1, 1, 9)], 1, video_sizes=[types.VideoSize('v', 1, 1, 1)])
		empty = types.Photo(1, 1, b'', None, [types.PhotoSizeEmpty('x')], 1)
		for photo in (progressive, video, empty, None):
			self.assertIsNone(list_media.expected_size(Row(document=None, photo=photo)))
			list_media.check_size(4, Row(document=None, photo=photo))
		list_media.check_size(4, Row(document=document(size=0)))

	async def test_text_file_becomes_lines(self):
		content = b' one \n\n\ntwo\r\n'
		for values in (dict(name='.TXT', mime=''), dict(name='', mime='text/plain')):
			event = self.message(content, document=document(size=len(content)), **values)
			self.assertEqual(await list_media.download(event, {}), [dict(type='text', content='one'), dict(type='text', content='two')])
		self.assertFalse(self.stored())
		for content in (b'', None):
			with self.assertRaises(ValueError):
				await list_media.download(self.message(content, name='.txt', document=document()), {})

	async def test_failed_album_removes_finished_parts(self):
		data = dict(drafts={'other'})
		album = Row(parts=[self.message(), self.message(content=b'')])
		with self.assertRaises(ValueError):
			await list_media.download_album(album, data)
		self.assertFalse(self.stored())
		self.assertEqual(data['drafts'], {'other'})
		alone = await list_media.download_album(Row(parts=[self.message()]), {})
		self.assertEqual(alone[0]['type'], 'media')

	async def test_formatting_moves_with_its_line(self):
		text = '  😀 one\n\ntwo'
		marks = [types.MessageEntityBold(5, 3), types.MessageEntityTextUrl(10, 3, 'https://example.com'), types.MessageEntityItalic(5, 7),
			types.MessageEntityPre(10, 3, 'python'), types.MessageEntityMention(10, 3), types.MessageEntityBold(0, 1)]
		first, second = list_text.lines_with_entities(Row(message=text, entities=marks))
		self.assertEqual(first, dict(type='text', content='😀 one', entities=[dict(type='bold', offset=3, length=3)]))
		self.assertEqual(second['entities'], [dict(type='texturl', offset=0, length=3, url='https://example.com'),
			dict(type='pre', offset=0, length=3, language='python')])
		self.assertIsNone(list_text.lines_with_entities(Row()))
		self.assertIsNone(list_text.entity_dict(types.MessageEntityBold(0, 0), 0, 0))

	async def compose(self, kind=b'lists_custom_create', uid=2):
		await editor.create_list_start(screens.event(uid, kind), self.bot)
		await editor.create_list_process(screens.event(uid, text='My list'), self.bot)
		return ui.get_data(uid)

	def shown(self):
		call = next(c for c in reversed(self.bot.mock_calls) if c[0] in ('edit_message', 'send_message'))
		return call.args[-1]

	async def test_media_is_acknowledged_then_saved_complete(self):
		data = await self.compose()
		event = self.message(message='note', text='note')
		await editor.create_list_process(event, self.bot)
		event.delete.assert_awaited_once_with()
		self.assertEqual(self.shown(), i18n.text(2, 'lists.media_added').replace('{count}', '1'))
		await editor.create_list_process(screens.event(2, text='line'), self.bot)
		self.assertEqual(self.shown(), i18n.text(2, 'lists.added_success').replace('{count}', '2'))
		await editor.save_list(screens.event(2, data['save_button']), self.bot)
		saved, = await models.get_lists(2)
		self.assertEqual(saved['name'], 'My list')
		first, second = json.loads(saved['content'])
		self.assertEqual((first['caption'], second), ('note', dict(type='text', content='line')))
		self.assertEqual(self.stored(), [Path(first['file_path']).name])
		self.assertIsNone(ui.get_state(2))
		self.assertIn(b'lists_custom_create', self.buttons())

	async def test_missing_item_needs_a_second_confirmation(self):
		data = await self.compose()
		await editor.create_list_process(screens.event(2, text='kept'), self.bot)
		await editor.create_list_process(self.message(content=b''), self.bot)
		self.assertEqual(self.shown(), i18n.text(2, 'lists.failed').replace('{count}', '1'))
		first = data['save_button']
		await editor.save_list(screens.event(2, first), self.bot)
		self.assertEqual(self.shown(), i18n.text(2, 'lists.incomplete').replace('{count}', '1'))
		self.assertFalse(await models.get_lists(2))
		stale = screens.event(2, first)
		await editor.save_list(stale, self.bot)
		stale.answer.assert_awaited_once_with(i18n.text(2, 'lists.expired'))
		await editor.save_list(screens.event(2, data['save_button']), self.bot)
		saved, = await models.get_lists(2)
		self.assertEqual(json.loads(saved['content']), [dict(type='text', content='kept')])

	async def test_empty_draft_offers_no_save(self):
		data = await self.compose()
		await editor.create_list_process(self.message(content=b''), self.bot)
		self.assertNotIn('save_button', data)
		self.assertEqual(list(self.buttons()), [b'lists_custom'])

	async def test_long_lines_are_counted_out_and_reported(self):
		data = await self.compose()
		long, limit = 'ا' * 2501, 'ب' * 2500
		await editor.create_list_process(screens.event(2, text=f'{limit}\n{long}'), self.bot)
		self.assertEqual([item['content'] for item in data['items']], [limit])
		self.assertEqual(self.shown(), i18n.text(2, 'lists.too_long').replace('{count}', '1'))
		await editor.create_list_process(screens.event(2, text=long), self.bot)
		self.assertEqual(self.shown(), i18n.text(2, 'lists.failed').replace('{count}', '1'))

	async def test_full_queue_is_reported_without_losing_the_draft(self):
		data = await self.compose()
		await editor.create_list_process(screens.event(2, text='kept'), self.bot)
		with patch.object(queue, 'TOTAL', 0):
			for event in (self.message(), self.message(grouped_id=5)):
				await editor.create_list_process(event, self.bot)
				self.assertEqual(self.shown(), i18n.text(2, 'lists.failed').replace('{count}', '1'))
		self.assertEqual(len(data['items']), 1)
		self.assertFalse(list_albums.bot_albums)

	async def test_album_parts_after_a_new_draft_start_over(self):
		with patch.object(list_albums, 'BOT_ALBUM_DELAY', .05):
			await self.compose()
			await editor.create_list_process(self.message(grouped_id=9, id=1), self.bot)
			old = list_albums.bot_albums[2, 2, 9]['task']
			second = await self.compose()
			await editor.create_list_process(self.message(grouped_id=9, id=2), self.bot)
			await asyncio.gather(old, return_exceptions=True)
			self.assertTrue(old.cancelled())
			await editor.create_list_process(self.message(grouped_id=9, id=3), self.bot)
			await editor.save_list(screens.event(2, second['save_button']), self.bot)
		saved, = await models.get_lists(2)
		album, = json.loads(saved['content'])
		self.assertEqual((album['type'], len(album['parts'])), ('album', 2))
		self.assertFalse(list_albums.bot_albums)

	async def test_album_keeps_at_most_ten_distinct_parts(self):
		data = await self.compose()
		for number in [*range(1, 12), 3]:
			await editor.create_list_process(self.message(grouped_id=9, id=number), self.bot)
		self.assertEqual(len(list_albums.bot_albums[2, 2, 9]['parts']), 10)
		self.assertEqual(len(data['items']), 1)
		ui.set_state(2, None)
		list_albums.drop_account(2)

	async def test_shared_list_belongs_to_the_owner(self):
		await editor.create_list_start(screens.event(2, b'lists_create_ready'), self.bot)
		self.assertIsNone(ui.get_state(2))
		data = await self.compose(b'lists_create_ready', 1)
		self.assertIn(b'lists_ready', self.buttons())
		await editor.create_list_process(screens.event(1, text='shared'), self.bot)
		await editor.save_list(screens.event(1, data['save_button']), self.bot)
		self.assertEqual([row['name'] for row in await models.get_lists(1, True)], ['My list'])
		self.assertIn(b'lists_create_ready', self.buttons())
		forged = dict(name='x', items=['a'], is_ready=True, save_button=b'list_save_x')
		ui.set_state(2, 'list_ask_content', forged)
		await editor.save_list(screens.event(2, b'list_save_x'), self.bot)
		self.assertEqual(len(await models.get_lists(1, True)), 1)

	async def test_append_checks_ownership_at_the_end(self):
		await models.add_list(2, 'mine', ['one'])
		await lists.append_to_list_start(screens.event(2, b'list_append_1'), self.bot)
		data = ui.get_data(2)
		await editor.create_list_process(screens.event(2, text='two'), self.bot)
		self.assertIn(b'list_manage_1', self.buttons())
		with patch.object(lists, 'can_edit', return_value=False):
			await editor.save_list(screens.event(2, data['save_button']), self.bot)
		self.assertEqual(json.loads((await models.get_list(1, 2))['content']), ['one'])
		await editor.save_list(screens.event(2, data['save_button']), self.bot)
		self.assertEqual(len(json.loads((await models.get_list(1, 2))['content'])), 2)

	async def test_names_have_visible_characters_and_a_limit(self):
		for text, expected in (('  قائمة  ', 'قائمة'), ('a' * 50, 'a' * 50), ('a' * 51, None), ('   ', None), ('\u200b', None), ('.', '.'),
				('5', '5'), ('🙂', '🙂')):
			self.assertEqual(list_text.list_name(text), expected, repr(text))

	async def test_editing_mark_is_released_after_errors(self):
		with patch.object(editor, 'get_state', side_effect=ValueError), self.assertRaises(ValueError):
			await editor.create_list_process(screens.event(), self.bot)
		self.assertFalse(editor.editing)


class Files(Workspace):
	async def test_deleting_a_list_keeps_files_still_in_use(self):
		shared, only = self.item(name='shared'), self.item(name='only')
		await models.add_list(2, 'first', [shared, only])
		await models.add_list(2, 'second', [dict(type='album', parts=[shared])])
		client = Client()
		path = media.resolve(only['file_path'])
		cache.remember(cache.lookup(client, path)[0], sent(1))
		await models.remove_list(1, 2)
		self.assertTrue(Path(shared['file_path']).exists())
		self.assertFalse(Path(only['file_path']).exists())
		# ملف محذوف لا يُعاد إرساله من مرجع قديم.
		self.assertIsNone(cache.lookup(client, path)[1])

	async def test_cleanup_stays_inside_the_member_folder(self):
		mine, other = self.file().resolve(), Path('data/media/3/item').resolve()
		other.parent.mkdir()
		other.write_bytes(b'x')
		media.cleanup({mine, other, mine.parent}, 2)
		self.assertFalse(mine.exists())
		self.assertTrue(other.exists())
		mine.write_bytes(b'x')
		with patch.object(Path, 'unlink', side_effect=PermissionError), self.assertLogs(level='WARNING'):
			media.cleanup({mine}, 2)
