import asyncio
import logging
from typing import Any

from telethon import errors

from handlers.user import item_sender, list_cycle, list_items, reply_target
from managers import limits, process_manager
from utils import localization as i18n
from utils.kinds import Client, Event, Settings
from utils.ui import send_notification

# البند 196: حدّا السرعة بالملي ثانية، ويُطبّقان أيضًا على قيمة محفوظة قبل اعتمادهما.
MIN_INTERVAL = 50
MAX_INTERVAL = 30 * 60 * 1000
# البند 174: ثلاثة تأخرات متتالية دون تأكيد توقف الإرسال.
MAX_TIMEOUTS = 3
UNKNOWN = 'unknown'


async def try_item(client: Client, chat_id: int, item: dict[str, str] | str, *args: Any, **kwargs: Any) -> bool | str:
	# البند 105: العنصر الأطول من الحد يُتخطى وحده ولا يوقف بقية القائمة، ولا يُقصّ نصّه.
	if list_items.too_long(item):
		logging.warning('Item skipped: too long')
		return False
	try:
		await item_sender.send_item(client, chat_id, item, *args, **kwargs)
	except (TimeoutError, errors.TimedOutError):
		# البند 174: قد تكون وصلت، فلا تُعاد الآن ويبقى العنصر لدورته التالية.
		logging.warning('Send outcome unknown after timeout')
		return UNKNOWN
	except errors.MessageTooLongError as exc:
		logging.warning('Item skipped: %s', type(exc).__name__)
		return False
	except item_sender.REJECTED as exc:
		if list_items.parse_item(item)['type'] not in ('media', 'sticker', 'voice', 'album'):
			raise
		logging.warning('Media skipped: %s', type(exc).__name__)
		# R12: رفض وسيط لا يمسّ ذاكرة الأسماء؛ إبطال الكيان يخص خطأ الكيان وحده.
		return False
	except (OSError, ValueError):
		if list_items.available(item):
			raise
		return False
	return True


async def resolve_candidate(client: Client, user_id: int, chat_id: int, candidate: int | None, fallback_mention_id: int) -> tuple[int | None, int | None]:
	# R17: حلّ المرجع في دالة واحدة، وفشله يرجع إلى المنشن بلا كسر الحلقة.
	if candidate is None:
		return None, fallback_mention_id
	try:
		return await reply_target.resolve(client, user_id, chat_id, candidate, fallback_mention_id)
	except Exception:
		return None, fallback_mention_id


class ReplyContext:
	def __init__(self, reply: int | None, mention: int | None, fallback: int | None) -> None:
		self.origin = self.reply = reply
		self.explicit = self.mention = mention
		self.fallback = fallback
		self.validated: int | None = None
		self.entities: dict[Any, Any] = {}
		self.timeouts = 0

	def gone(self, uid: int, chat: Any) -> None:
		reply_target.forget(uid, chat, [self.reply])
		self.reply = self.validated = None

	async def resolve(self, client: Client, uid: int, chat: Any) -> None:
		if not self.fallback:
			return
		candidate = reply_target.candidate(uid, chat, self.fallback, self.reply, self.origin)
		if candidate != self.validated or candidate is None:
			self.validated = candidate
			self.reply, mention = await resolve_candidate(client, uid, chat, candidate, self.fallback)
			self.mention = self.explicit or mention


async def deliver_item(client: Client, chat: Any, uid: int, item: dict[str, str] | str, prefix: str, suffix: str, context: Any) -> bool | str | None:
	# البند 172: الانتظار المطلوب صامت ثم يُعاد العنصر نفسه. ما فوق الحد أو فقد الإذن يوقف بسبب.
	corrected = False
	while True:
		await context.resolve(client, uid, chat)
		if context.fallback and asyncio.current_task().cancelling():
			return None
		try:
			return await try_item(client, chat, item, prefix, suffix, reply_to=context.reply,
				mention_id=context.mention, entities=context.entities)
		except limits.WAITS as exc:
			await limits.pause(exc)
		except limits.RIGHTS as exc:
			raise limits.Stopped('rights') from exc
		except errors.BadRequestError as exc:
			# البند 217: الرسالة المردود عليها اختفت. يُعاد العنصر نفسه مرة واحدة دون ذلك الرد.
			if corrected or not context.reply or not reply_target.refused(exc):
				raise
			corrected = True
			context.gone(uid, chat)


def note_outcome(client: Client, context: ReplyContext, outcome: bool | str) -> None:
	if outcome != UNKNOWN:
		context.timeouts = 0
		return
	if not limits.online(client):
		raise ConnectionError('Session disconnected')
	context.timeouts += 1
	if context.timeouts >= MAX_TIMEOUTS:
		raise limits.Stopped('timeout')


async def send_round(client: Client, chat: Any, uid: int, cycle: Any, prefix: str, suffix: str, context: Any, interval: float) -> bool:
	accepted = []
	while cycle:
		item = cycle.popleft()
		if not list_items.available(item, client):
			continue
		outcome = await deliver_item(client, chat, uid, item, prefix, suffix, context)
		if outcome is None:
			return False
		note_outcome(client, context, outcome)
		if outcome:
			cycle.last = item
			accepted.append(item)
			await asyncio.sleep(interval)
	if len(accepted) != len(cycle.source):
		cycle.source = tuple(accepted)
	return bool(accepted)


async def task_loop(client: Client, chat_id: int, user_id: int, items: list[Any], prefix: str, suffix: str, loop_forever: bool, reply_to: int | None, mention_id: int | None, fallback_mention_id: int | None, is_random: int, interval: float, list_id: int | None = None) -> None:
	context = ReplyContext(reply_to, mention_id, fallback_mention_id)
	try:
		cycle = list_cycle.ListCycle(items, list_id=list_id, shuffle=is_random)
		while await send_round(client, chat_id, user_id, cycle, prefix, suffix, context, interval):
			if list_id:
				if not await cycle.advance(user_id, client):
					break
			elif loop_forever:
				cycle.begin(is_random)
			else:
				break
	except limits.Stopped as exc:
		chat = await limits.chat_title(client, chat_id)
		await send_notification(user_id, i18n.text(user_id, 'tasks.send_stopped', chat=chat, reason=exc.text(user_id)), group='work')
	except item_sender.MentionUnavailable:
		await send_notification(user_id, i18n.text(user_id, 'mention.private'), topic='mention.private', contact=True, group='work')
	except Exception as e:
		logging.error("Send failed: %s", type(e).__name__)


async def start_sending_task(event: Event, reply_to: int | None, user_id: int, settings: Settings, items: list[Any], prefix: str = "", suffix: str = "", loop_forever: bool = False, mention_id: int | None = None, fallback_mention_id: int | None = None, use_list: bool = True) -> None:
	if not items:
		return
	interval = min(MAX_INTERVAL, max(MIN_INTERVAL, settings['interval_ms'])) / 1000.0
	chat_id = event.chat_id
	work = task_loop(event.client, chat_id, user_id, items, prefix, suffix, loop_forever, reply_to, mention_id, fallback_mention_id, settings['random_send'], interval, settings['active_list_id'] if use_list else None)
	if await process_manager.start(user_id, chat_id, 'send', work):
		task = process_manager.process_for(user_id, chat_id)
		task.list_id = settings['active_list_id'] if use_list else None
