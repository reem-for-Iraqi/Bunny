"""البند 150: سياسة إعادة محاولة واحدة للمسارات — القراءة تُعاد بتأخير متدرج، والإرسال لا يُعاد، والحذف يحتفظ بتصنيف البنود 115 و116."""
import asyncio
from collections.abc import Callable
from typing import Any

from telethon import errors

TRANSIENT = (OSError, EOFError, errors.TimedOutError, errors.ServerError)
DELAYS = (0, .1, .3)
# R16: كل عملية قراءة تحتفظ بميزانيتها المعلَنة، والسياسة نفسها في مكان واحد.
WAITS = (0, .2, .5, 1)
WAIT_ERRORS = (*TRANSIENT, errors.FloodWaitError, errors.FloodPremiumWaitError)


def pause(delay: float, exc: BaseException) -> float:
	# انتظار FloodWait يحترم المدة التي طلبها الخادم، فلا تُقصَّر إلى الفاصل المعتاد.
	return max(delay, getattr(exc, "seconds", 0))


async def read(call: Any, delays: tuple[float, ...] = DELAYS, transient: tuple[Any, ...] = TRANSIENT, wait: Callable[..., Any] | None = None) -> Any:
	# قراءة فقط: عدد محاولات محدود وفواصل معلَنة، ولا تُغلَّف كتابة أو إرسال أو تسجيل دخول.
	last = None
	for index, delay in enumerate(delays):
		if index:
			await asyncio.sleep(wait(delay, last) if wait else delay)
		try:
			return await call()
		except transient as exc:
			last = exc
			if index == len(delays) - 1:
				raise
	return None
