import asyncio
import logging
import re
from telethon import functions

async def sync(bot):
	try:
		async with asyncio.timeout(12):
			if not (await bot.get_me()).bot:
				return
			for code in ('', 'ar', 'en'):
				info = await bot(functions.bots.GetBotInfoRequest(lang_code=code))
				changes = {}
				if info.name != 'Bunny' and (info.name or not code):
					changes['name'] = 'Bunny'
				for field in ('about', 'description'):
					value = getattr(info, field, '')
					updated = re.sub(r'(?<![\w@./])Telyx(?![\w/])', 'Bunny', value, flags=re.I)
					if value != updated:
						changes[field] = updated
				if changes:
					await bot(functions.bots.SetBotInfoRequest(lang_code=code, **changes))
	except Exception as exc:
		logging.warning('Bunny profile update failed: %s', type(exc).__name__)
