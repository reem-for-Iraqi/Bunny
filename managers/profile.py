import asyncio
import logging

from telethon import functions


async def sync(bot):
	try:
		async with asyncio.timeout(12):
			if not (await bot.get_me()).bot:
				return
			for code in ('', 'ar', 'en'):
				info = await bot(functions.bots.GetBotInfoRequest(lang_code=code))
				if info.name != 'Bunny':
					await bot(functions.bots.SetBotInfoRequest(lang_code=code, name='Bunny'))
	except Exception as exc:
		logging.warning('Bunny profile update failed: %s', type(exc).__name__)
