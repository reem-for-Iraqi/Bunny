"""البند 150: سياسة إعادة محاولة واحدة للمسارات — القراءة تُعاد بتأخير متدرج، والإرسال لا يُعاد، والحذف يحتفظ بتصنيف البنود 115 و116."""
import asyncio
from telethon import errors

TRANSIENT = (OSError, EOFError, errors.TimedOutError, errors.ServerError)
DELAYS = (0, .1, .3)


async def read(call, delays=DELAYS):
	# قراءة فقط: تُعاد بتأخير متدرج، وهي آمنة لأنها لا تغيّر شيئاً.
	for index, delay in enumerate(delays):
		if delay:
			await asyncio.sleep(delay)
		try:
			return await call()
		except TRANSIENT:
			if index == len(delays) - 1:
				raise
