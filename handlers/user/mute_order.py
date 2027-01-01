"""ترتيب ردود الكتم ولحظة بدء كل كتم."""
import asyncio
from typing import Any

since: dict[Any, Any] = {}
# R06: ترتيب الردود يتبع وصول الرسائل، ويُسجَّل قبل أول انتظار متغيّر (الحذف المؤجّل).
sequence: dict[Any, Any] = {}
numbers: dict[Any, Any] = {}
counter = 0


def reserve(ticket: Any, key: tuple[Any, ...]) -> int:
	# رقم متزايد لكل رسالة، ويُحفظ الدور لكل (حساب، محادثة، شخص).
	global counter
	counter += 1
	state = sequence.setdefault(key, {"next": counter, "waiters": {}})
	state["waiters"][counter] = asyncio.Event()
	numbers[ticket] = (key[0], counter)
	return counter


async def turn(key: tuple[int, int, int], number: int) -> None:
	# يُسلَّم الدور بالترتيب: الأقدم يمر أولاً، والباقي ينتظر إشارة الخروج.
	while True:
		state = sequence.get(key)
		if state is None or state["next"] == number:
			return
		waiter = state["waiters"].get(number)
		if waiter is None:
			return
		await waiter.wait()


def release(key: tuple[Any, ...], number: int) -> None:
	# التحرير يقع دائماً، حتى لو لم يُرسل رد، فلا ينتظر أحد إلى الأبد.
	state = sequence.get(key)
	if state is None:
		return
	state["waiters"].pop(number, None)
	if not state["waiters"]:
		sequence.pop(key, None)
		return
	# البند 207: العدّاد مشترك بين الجميع، فالتالي هو أصغر رقم باقٍ لهذا الشخص لا الرقم الذي بعده.
	state["next"] = min(state["waiters"])
	state["waiters"][state["next"]].set()


def drop_sequence(user_id: int) -> None:
	# R06: إيقاف الحساب أو سحب صلاحيته يُفرغ أدوار الرد ويوقظ المنتظرين، فلا يبقى أحد معلّقاً.
	for ticket, (uid, _) in list(numbers.items()):
		if uid == user_id:
			numbers.pop(ticket, None)
	for key, state in list(sequence.items()):
		if key[0] == user_id:
			for waiter in state["waiters"].values():
				waiter.set()
			sequence.pop(key, None)


def mark_muted(db_user_id: int, chat_id: int, target_id: int | None, when: Any, message_id: int | None = None) -> None:
	# البند 84: الكتم يسري من لحظة التنفيذ وحدها؛ ما سبقها من رسائل أو تعديلات أو تفاعل لا يُمسّ.
	# R06: يُحفظ مع الوقت ترتيب الرسالة داخل المحادثة، للفصل داخل الثانية نفسها.
	if target_id:
		since[(db_user_id, chat_id, target_id)] = (when, message_id)


def drop_since(user_id: int, chat_id: int | None = None, target_id: int | None = None) -> None:
	for key in list(since):
		if key[0] == user_id and (chat_id is None or key[1:] == (chat_id, target_id)):
			since.pop(key, None)


def before_start(start: Any, date: Any, mid: int | None) -> bool:
	# R17: رسالة سابقة للحظة الكتم لا تُحذف، وفي الثانية نفسها يحكم ترتيب المعرّف داخل المحادثة.
	if start is None or date is None:
		return False
	start_date, start_id = start if isinstance(start, tuple) else (start, None)
	if start_date is not None and date < start_date:
		return True
	return bool(start_date is not None and date == start_date and start_id is not None and mid is not None and mid <= start_id)
