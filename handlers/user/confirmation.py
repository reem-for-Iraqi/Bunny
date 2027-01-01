"""البند 183: سؤال واحد قبل الحذف أو الطرد، وزراه لصاحب الأمر وحده."""
import asyncio
import logging
import secrets
from collections.abc import Callable
from typing import Any

from telethon import Button, events

from managers import process_manager
from utils import links
from utils import localization as i18n
from utils.kinds import Client, Event

TTL = 120
PREFIX = 'confirm '
pending: dict[Any, Any] = {}


class Question:
	def __init__(self, uid: int, text: str, yes: str = 'confirm.yes') -> None:
		self.uid = uid
		self.yes = yes
		self.text = text
		self.token = secrets.token_hex(12)
		self.answer = asyncio.get_running_loop().create_future()

	def buttons(self) -> list[list[Any]]:
		return [[Button.inline(i18n.text(self.uid, self.yes), f'ask_yes_{self.token}'.encode()),
			Button.inline(i18n.text(self.uid, 'confirm.no'), f'ask_no_{self.token}'.encode())]]


async def post_inline(question: Question, client: Client, chat_id: int, topic: int | None) -> Any:
	# الحساب لا يملك أزرارًا، فيطلب الرسالة من البوت ثم يرسلها هو في المحادثة.
	from managers import session_manager
	name = (await session_manager.bot_client.get_me()).username
	results = await client.inline_query(name, PREFIX + question.token)
	message = await results[0].click(chat_id, reply_to=topic, silent=True)
	if not message:
		raise ValueError('Inline message not returned')
	return message


async def post_bot(question: Question) -> Any:
	from managers import session_manager
	return await links.send(session_manager.bot_client.send_message, question.uid, question.text, buttons=question.buttons())


async def remove(call: Callable[..., Any]) -> None:
	try:
		await call()
	except Exception as exc:
		logging.warning('Confirmation cleanup failed: %s', type(exc).__name__)


async def decide(question: Question, post: Callable[..., Any], drop: Callable[..., Any], keep: bool = False) -> Any:
	"""يعيد الرسالة عند الموافقة، وNone عند الإلغاء أو انتهاء المدة. تُحذف الرسالة إلا إذا طُلب بقاؤها."""
	task = asyncio.current_task()
	task.asking = True
	pending[question.token] = question
	message = None
	approved = False
	try:
		message = await post()
		approved = await asyncio.wait_for(question.answer, TTL)
	except TimeoutError:
		if message is None:
			raise
	finally:
		pending.pop(question.token, None)
		task.asking = False
		if message and not (approved and keep):
			await remove(lambda: drop(message))
	return message if approved else None


async def in_bot(uid: int, text: str, keep: bool = False, yes: str = 'confirm.yes') -> Any:
	question = Question(uid, text, yes)
	return await decide(question, lambda: post_bot(question), lambda message: message.delete(), keep)


async def in_chat(uid: int, client: Client, chat_id: int, text: str, topic: int | None = None, yes: str = 'confirm.yes') -> bool:
	question = Question(uid, text, yes)
	try:
		return bool(await decide(question, lambda: post_inline(question, client, chat_id, topic),
			lambda message: client.delete_messages(chat_id, [message.id])))
	except Exception as exc:
		logging.warning('Inline confirmation unavailable: %s', type(exc).__name__)
	return bool(await in_bot(uid, text, yes=yes))


async def supersede(uid: int, chat_id: int) -> None:
	# أمر جديد في المحادثة نفسها يلغي سؤالًا لم يُجب عنه، فلا يبقى المكان محجوزًا دقيقتين.
	task = process_manager.process_for(uid, chat_id)
	if getattr(task, 'asking', False):
		await asyncio.gather(*process_manager.cancel(uid, chat_id, task, quiet=True), return_exceptions=True)
		await asyncio.sleep(0)


async def offer(event: Event) -> Any:
	question = pending.get(event.text.removeprefix(PREFIX))
	if not question or question.uid != event.sender_id:
		return await event.answer([], cache_time=0, private=True)
	article = await event.builder.article(title='Bunny', text=question.text, parse_mode=None, buttons=question.buttons())
	await event.answer([article], cache_time=0, private=True)
	return None


async def press(event: Event) -> None:
	_, choice, token = event.data.decode().split('_')
	question = pending.get(token)
	if not question:
		await event.answer(i18n.text(event.sender_id, 'confirm.expired'), alert=True)
		return
	if question.uid != event.sender_id:
		await event.answer(i18n.text(event.sender_id, 'confirm.other'), alert=True)
		return
	await event.answer()
	if not question.answer.done():
		question.answer.set_result(choice == 'yes')


def register(bot: Client) -> None:
	bot.add_event_handler(offer, events.InlineQuery())
	bot.add_event_handler(press, events.CallbackQuery(pattern=br'^ask_(?:yes|no)_[0-9a-f]{24}$'))
