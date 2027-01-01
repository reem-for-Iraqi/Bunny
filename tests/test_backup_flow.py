import os
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace as Record
from unittest.mock import patch

from telethon import types, utils

import config
from database import db, models
from managers import backups, recovery
from tests.support import Case


class Channel:
	def __init__(self):
		self.entity = types.Channel(123,'lab',types.ChatPhotoEmpty(),None,broadcast=True,access_hash=456)
		self.rights = types.ChatAdminRights(post_messages=True,delete_messages=True)
		self.owner = 1
		self.posts = {}
		self.counter = 0

	async def get_entity(self, peer):
		return self.entity

	async def __call__(self, request):
		if request.participant == 'me':
			return Record(participant=Record(admin_rights=self.rights))
		return Record(participant=types.ChannelParticipantCreator(self.owner,self.rights))

	async def send_file(self, channel, path, force_document, silent):
		self.counter += 1
		post = Record(id=self.counter,document=Record(id=self.counter+10),chat_id=utils.get_peer_id(channel))
		self.posts[post.id] = (post,Path(path).read_bytes())
		return post

	async def download_media(self, message, file):
		Path(file).write_bytes(self.posts[message.id][1])
		return file

	async def get_messages(self, channel, ids):
		return self.posts.get(ids,(None,None))[0]

	async def delete_messages(self, channel, ids):
		for key in ids:
			del self.posts[key]

class BackupFlow(Case):
	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.enterContext(chdir(self.root))
		self.enterContext(patch.dict(os.environ,BACKUP_PASSWORD=os.urandom(24).hex()))
		self.bot = Channel()
		self.event = Record(message=Record(fwd_from=None),raw_text='https://t.me/c/123/1')
		self.addCleanup(recovery.discard)
		self.addAsyncCleanup(db.close_pool)
		await db.open_pool()

	async def test_disaster(self):
		await backups.bind(self.bot,self.event)
		deadline = backups.state()['next']
		await models.save_session(2,'synthetic')
		path = Path('data/media/2/demo')
		path.parent.mkdir(parents=True)
		path.write_bytes(b'example')
		await models.add_list(2,'test',[dict(type='media',file_path=str(path))])
		for index in range(5):
			await models.update_settings(2,interval_ms=500+index)
			await backups.save(self.bot)
		self.assertEqual(deadline,backups.state()['next'])
		self.assertEqual(list(self.bot.posts),[2,3,4,5])
		self.assertEqual(len(backups.state()['entries']),4)
		await db.close_pool()
		path.unlink()
		(backups.directory()/'channel.json').unlink()
		with patch.object(config,'DB_PATH',str(self.root/'recovered.db')),patch.object(recovery,'rescue',True):
			members,files,token = await recovery.preview(self.bot,message=self.bot.posts[5][0])
			self.assertEqual((members,files),(1,1))
			await recovery.confirm(token)
			self.assertEqual(path.read_bytes(),b'example')
			self.assertEqual((await models.get_settings(2))['interval_ms'],504)
			self.assertEqual(await models.get_session(2),'synthetic')
			with self.assertRaises(ValueError):
				await recovery.confirm(token)

	async def test_rights(self):
		await backups.bind(self.bot,self.event)
		self.bot.owner = 2
		with self.assertRaises(ValueError):
			await backups.save(self.bot)
		self.bot.owner = 1
		self.bot.rights.delete_messages = False
		with self.assertRaises(ValueError):
			await backups.save(self.bot)
		self.bot.rights.delete_messages = True
		self.bot.entity.usernames = [types.Username('public',active=True)]
		with self.assertRaises(ValueError):
			await backups.save(self.bot)
		self.assertFalse(self.bot.posts)

	async def test_selected(self):
		await backups.bind(self.bot,self.event)
		await backups.save(self.bot)
		self.bot.entity.access_hash = 987
		await backups.bind(self.bot,self.event)
		self.assertEqual(backups.state()['access'],987)
		item = backups.state()['entries'][0]
		await recovery.preview(self.bot,item=item)
		recovery.pending['expires'] = 0
		recovery.expire()
		self.assertFalse(recovery.pending)

	async def test_broken_pending_and_stale_pending(self):
		await backups.bind(self.bot,self.event)
		await backups.save(self.bot)
		data = backups.state()
		data['pending'] = dict(data['entries'][0], doc=-1)
		backups.store(data)
		await backups.save(self.bot, True)
		self.assertEqual(self.bot.counter, 2)
		data = backups.state()
		data['pending'] = data['entries'].pop()
		data['pending']['stamp'] -= 2 * backups.period
		backups.store(data)
		await backups.save(self.bot, True)
		self.assertEqual(self.bot.counter, 3)
		self.assertEqual(backups.state()['entries'][-1]['id'], 3)

	async def test_old_document_stuck(self):
		from unittest.mock import AsyncMock
		await backups.bind(self.bot, self.event)
		await backups.save(self.bot)
		data = backups.state()
		data['pending'] = dict(data['entries'][0], stamp=0)
		backups.store(data)
		get = backups.get_file
		async def download(bot, chat, record, path):
			if record['stamp'] == 0:
				raise TimeoutError()
			return await get(bot, chat, record, path)
		with patch.object(backups, 'get_file', download), patch.object(backups.asyncio,'sleep',AsyncMock()):
			await backups.save(self.bot, True)
		self.assertEqual([r['id'] for r in backups.state()['entries']], [1,2])

	async def test_partial_retention(self):
		await backups.bind(self.bot,self.event)
		path = Path('data/media/2/example')
		path.parent.mkdir(parents=True)
		path.write_bytes(b'valid')
		await models.add_list(2,'list',[dict(type='media',file_path=str(path).replace('/',chr(92)))])
		await backups.save(self.bot)
		path.write_bytes(b'')
		with patch.object(backups, 'critical') as alert:
			for _ in range(4):
				await backups.save(self.bot)
				path.unlink(missing_ok=True)
			alert.assert_awaited_once()
		self.assertEqual(list(self.bot.posts),[1,3,4,5])
		items = backups.state()['entries']
		self.assertFalse(items[0]['partial'])
		self.assertTrue(items[-1]['partial'])
		self.assertEqual((await recovery.preview(self.bot,items[-1]))[1],0)
		path.touch()
		_,_,token = await recovery.preview(self.bot,items[0])
		await recovery.confirm(token)
		self.assertEqual(path.read_bytes(),b'valid')
