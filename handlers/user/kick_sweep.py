"""البندان 181 و195: طابور واحد، كل عضو فيه مرة واحدة، وأربعة طلبات متزامنة كحد أقصى."""
import asyncio
import logging
from collections import deque

from telethon import errors, functions, types, utils

from handlers.user.transfer_contain import demotion
from managers import limits, retry
from utils import localization as i18n

WIDTH = 4
# قائمة القناة قد تتأخر عن آخر دفعة، فتُعاد قراءتها قبل اعتبارها انتهت.
EMPTY_READS = 3
SHOW_EVERY = 3
BANNED = types.ChatBannedRights(until_date=None, view_messages=True)


def dropped(client, exc):
	return isinstance(exc, ConnectionError) or not limits.online(client)


class Sweep:
	def __init__(self, client, chat, me, protected=()):
		self.client = client
		self.chat = chat
		self.me = me
		self.protected = set(protected)
		self.kicked = 0
		self.skipped = 0
		self.queue = deque()
		self.seen = set()
		self.again = set()
		self.width = WIDTH
		self.flood = None
		self.reason = None

	def request(self, user):
		# طلب واحد مباشر. دالة المكتبة ترسل طلبين وبينهما انتظار ثم تفك الحظر.
		if isinstance(self.chat, types.Chat):
			return functions.messages.DeleteChatUserRequest(self.chat.id, utils.get_input_user(user))
		return functions.channels.EditBannedRequest(utils.get_input_channel(self.chat), utils.get_input_peer(user), BANNED)

	async def demote(self, admins):
		channel = utils.get_input_channel(self.chat) if admins else None
		for person in admins:
			try:
				await limits.patient(lambda person=person: self.client(demotion(channel, person)))
			except limits.Stopped:
				raise
			except Exception as exc:
				if dropped(self.client, exc):
					raise limits.Stopped('offline') from exc
				logging.warning('Admin kept: %s', type(exc).__name__)
				self.protected.add(person.id)

	async def members(self):
		return [user async for user in self.client.iter_participants(self.chat)]

	async def refill(self):
		for user in await limits.patient(self.members):
			if user.id in self.seen:
				continue
			self.seen.add(user.id)
			if user.id == self.me or user.bot or user.id in self.protected:
				self.skipped += 1
			else:
				self.queue.append(user)
		return bool(self.queue)

	def failed(self, user, exc):
		if isinstance(exc, limits.WAITS):
			# الطلب المرفوض لم يُنفّذ، فيعود العضو إلى أول الطابور وتتوقف بقية الطلبات.
			self.queue.appendleft(user)
			if not self.flood or exc.seconds > self.flood.seconds:
				self.flood = exc
		elif isinstance(exc, errors.ChatAdminRequiredError):
			self.reason = 'kick_rights'
		elif isinstance(exc, retry.TRANSIENT) and dropped(self.client, exc):
			self.reason = 'offline'
		elif isinstance(exc, retry.TRANSIENT) and user.id not in self.again:
			# الحظر لا يتكرر أثره، فإعادته مرة بعد تأخر الرد آمنة.
			self.again.add(user.id)
			self.queue.append(user)
		else:
			self.skipped += 1

	async def worker(self, show):
		while self.queue and not self.flood and not self.reason:
			user = self.queue.popleft()
			try:
				await self.client(self.request(user))
			except Exception as exc:
				self.failed(user, exc)
				continue
			self.kicked += 1
			await show(self.kicked)

	async def drain(self, show):
		while self.queue:
			self.flood = None
			async with asyncio.TaskGroup() as group:
				for _ in range(min(self.width, len(self.queue))):
					group.create_task(self.worker(show))
			if self.reason:
				raise limits.Stopped(self.reason)
			if self.flood:
				self.width = max(1, self.width // 2)
				await limits.pause(self.flood)

	async def run(self, show):
		empty = 0
		while True:
			if await self.refill():
				empty = 0
				await self.drain(show)
				if isinstance(self.chat, types.Chat):
					return
			elif getattr(self.chat, 'broadcast', False) and self.kicked and empty < EMPTY_READS:
				empty += 1
				await asyncio.sleep(1)
			else:
				return


class Bar:
	"""شريط واحد يُحدّث كل ثوانٍ، فلا يبطئ الطرد ولا يستهلك حد تعديل البوت."""
	def __init__(self, uid, status, name, total):
		self.uid = uid
		self.status = status
		self.name = name
		self.total = total
		self.shown = None

	async def write(self, text):
		if not self.status:
			return
		try:
			await self.status.edit(text, buttons=None, parse_mode=None)
		except Exception as exc:
			logging.debug('Kick progress skipped: %s', type(exc).__name__)

	async def demoting(self, count):
		await self.write(i18n.text(self.uid, 'kickall.demoting', chat=self.name, count=count))

	async def kicking(self, kicked=0):
		now = asyncio.get_running_loop().time()
		if kicked and self.shown is not None and now - self.shown < SHOW_EVERY:
			return
		self.shown = now
		await self.write(i18n.text(self.uid, 'kickall.progress', chat=self.name, kicked=kicked, total=self.total))
