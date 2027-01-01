"""أسماء الأشخاص والمحادثات كروابط داخل الإشعارات. الرابط يُحمل مع النص ولا يغيّره."""
import re
from collections.abc import Callable, Iterable
from string import Formatter
from typing import Any

from telethon import errors, types, utils


class Text(str):
	"""نص عادي معه مواضع روابطه: البداية والطول والوجهة. الوجهة رابط، أو معرّف شخص بلا يوزر."""
	marks: tuple[tuple[int, int, str | int], ...] = ()

	def __add__(self, other: str) -> 'Text':
		return join('', (self, other))


def size(text: str) -> int:
	return len(text.encode('utf-16-le', 'surrogatepass')) // 2


def marked(text: str, target: str | int | None) -> Text:
	result = Text(text)
	if text and target:
		result.marks = ((0, size(text), target),)
	return result


def join(separator: str, pieces: Iterable[str]) -> Text:
	pieces = list(pieces)
	result = Text(separator.join(pieces))
	marks: list[tuple[int, int, str | int]] = []
	start = 0
	for piece in pieces:
		marks += [(start + offset, length, target) for offset, length, target in getattr(piece, 'marks', ())]
		start += size(piece) + size(separator)
	result.marks = tuple(marks)
	return result


def fill(template: str, values: dict[str, Any]) -> Text:
	"""مثل str.format لحقول بأسمائها فقط، ويُبقي روابط القيم."""
	pieces: list[str] = []
	for literal, field, _, _ in Formatter().parse(template):
		pieces.append(literal)
		if field is not None:
			value = values[field]
			pieces.append(value if isinstance(value, str) else str(value))
	return join('', pieces)


def public_name(entity: Any) -> str | None:
	name = getattr(entity, 'username', None)
	if not name:
		name = next((item.username for item in getattr(entity, 'usernames', None) or [] if item.active), None)
	return name if isinstance(name, str) and re.fullmatch('[a-zA-Z0-9_]{1,32}', name) else None


def target(entity: Any) -> str | int | None:
	name = public_name(entity)
	if name:
		return 'https://t.me/' + name
	if isinstance(entity, types.User):
		return None if entity.deleted else entity.id
	# المحادثة الخاصة تفتح لأعضائها فقط. المجموعة العادية لا رابط لها في تيليجرام.
	return f'https://t.me/c/{entity.id}/1' if isinstance(entity, types.Channel) else None


def named(entity: Any, text: str) -> Text:
	return marked(text, target(entity))


def person(user: Any) -> str:
	return ' '.join(utils.get_display_name(user).split())[:80] if isinstance(user, types.User) else ''


def entity(offset: int, length: int, place: str | int) -> Any:
	if isinstance(place, str):
		return types.MessageEntityTextUrl(offset, length, place)
	return types.InputMessageEntityMentionName(offset, length, types.InputUser(place, 0))


def options(text: str, people: bool = True) -> dict[str, Any]:
	"""خيارات الإرسال أو التعديل. أسماء الآخرين تُعرض كما كُتبت دون تفسير تنسيق."""
	marks = [entity(*mark) for mark in getattr(text, 'marks', ()) if people or isinstance(mark[2], str)]
	return dict(formatting_entities=marks, link_preview=False) if marks else dict(parse_mode=None)


async def send(call: Callable[..., Any], uid: int, text: str, **kwargs: Any) -> Any:
	"""إذا رفض تيليجرام رابط شخص بمعرّفه يصل الإشعار نفسه واسمه نص عادي."""
	try:
		return await call(uid, text, **kwargs, **options(text))
	except errors.BadRequestError:
		if all(isinstance(mark[2], str) for mark in getattr(text, 'marks', ())):
			raise
	return await call(uid, text, **kwargs, **options(text, people=False))
