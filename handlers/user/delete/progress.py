from telethon import events, types
from .checks import permission_error

class Progress:
	def __init__(self, name, chat_id):
		self.name = name
		self.chat_id = chat_id
		self.channel = False
		self.deleted = 0
		self.unknown = 0
		self.pending = {}
		self.excluded = 0
		self.reason = ''
		self.sent = False

	async def update(self, event):
		if event.chat_id != self.chat_id and (self.channel or event.chat_id is not None):
			return
		self.deleted += self.discard(event.deleted_ids)

	def discard(self, ids):
		count = 0
		for mid in ids:
			block, offset = divmod(mid, 1024)
			mask = self.pending.get(block, 0)
			bit = 1 << offset
			if mask & bit:
				count += 1
				if mask == bit:
					del self.pending[block]
				else:
					self.pending[block] = mask ^ bit
		self.unknown -= count
		return count

	def begin(self, ids):
		for mid in ids:
			block, offset = divmod(mid, 1024)
			mask = self.pending.get(block, 0)
			bit = 1 << offset
			if not mask & bit:
				self.pending[block] = mask | bit
				self.unknown += 1

	def attach(self, client, chat):
		self.channel = isinstance(chat, types.Channel)
		if hasattr(client, 'add_event_handler'):
			client.add_event_handler(self.update, events.MessageDeleted())

	def detach(self, client):
		if hasattr(client, 'remove_event_handler'):
			client.remove_event_handler(self.update, events.MessageDeleted)

	def summary(self, stopped=False):
		unknown = self.unknown
		if stopped:
			title = 'تم إيقاف الحذف'
		elif self.reason:
			if self.reason == permission_error and not self.deleted and not unknown:
				return permission_error
			title = 'توقف الحذف لتعذّر التحقق من الصلاحية' if self.reason == permission_error else self.reason
		elif not self.deleted and not unknown:
			title = 'جميع الرسائل مستثناة' if self.excluded else 'لا توجد رسائل للحذف'
		else:
			title = 'انتهت عملية الحذف'
		text = f'{title} في «{self.name}».'
		if self.deleted or (stopped and not unknown):
			text += f' تأكد حذف {self.deleted} رسالة.'
		if unknown:
			text += f' تعذّر تأكيد حذف {unknown} رسالة.'
		return text
