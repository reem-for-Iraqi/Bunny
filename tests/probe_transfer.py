"""أداة مراقبة فقط للبند 186. شغّلها بنفسك على حساب تجريبي ثم انقل له قناة تجريبية.

python -m tests.probe_transfer

لا ترفض ولا تحذف ولا ترسل شيئًا، ولا تكتب أسماء أو أرقامًا، ولا تحفظ الجلسة. تُنهيها عند الخروج بـ Ctrl+C.
"""
import asyncio
import time
from getpass import getpass

from telethon import TelegramClient, events, types
from telethon.sessions import StringSession

import config

SERVICE = 777000


def describe(update, entities, started, now):
	"""سطر واحد بلا بيانات شخصية، أو None إذا كان التحديث لا يخص التجربة."""
	after = f'+{now - started:.2f}s'
	if isinstance(update, types.UpdateChannel):
		chat = next((item for item in entities.values() if isinstance(item, types.Channel) and item.id == update.channel_id), None)
		if chat is None:
			return f'{after} updateChannel · بيانات المحادثة لم تصل معه'
		return f'{after} updateChannel · مالك: {"نعم" if chat.creator else "لا"} · {"قناة" if chat.broadcast else "مجموعة"}'
	message = getattr(update, 'message', None)
	peer = getattr(message, 'peer_id', None)
	if isinstance(peer, types.PeerUser) and peer.user_id == SERVICE:
		rows = getattr(getattr(message, 'reply_markup', None), 'rows', None) or []
		return f'{after} إشعار رسمي · أزرار: {sum(len(row.buttons) for row in rows)}'
	return None


async def main():
	started = time.monotonic()
	client = TelegramClient(StringSession(), config.API_ID, config.API_HASH)

	async def show(update):
		line = describe(update, getattr(update, '_entities', None) or {}, started, time.monotonic())
		if line:
			print(line, flush=True)
	client.add_event_handler(show, events.Raw())
	await client.start(phone=lambda: input('رقم الحساب التجريبي: '), password=lambda: getpass('كلمة مرور التحقق: '))
	print('المراقبة شغالة. انقل القناة الآن، وأوقف الأداة بـ Ctrl+C بعد دقيقة.', flush=True)
	try:
		await client.run_until_disconnected()
	finally:
		await client.log_out()


if __name__ == '__main__':
	try:
		asyncio.run(main())
	except KeyboardInterrupt:
		pass
