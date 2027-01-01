import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

from telethon import TelegramClient
from telethon.sessions import StringSession

import config

lifetime = 600
timeout = 20
attempts: dict[Any, Any] = {}

def make_client() -> Any:
	return TelegramClient(StringSession(), config.API_ID, config.API_HASH, device_model="Bunny",
		connection_retries=1, request_retries=1, flood_sleep_threshold=0)

async def call(request: Coroutine[Any, Any, Any]) -> Any:
	return await asyncio.wait_for(request, timeout)

async def cancel(user_id: int) -> None:
	attempt = attempts.pop(user_id, None)
	if not attempt:
		return
	if attempt['timer'] is not asyncio.current_task():
		attempt['timer'].cancel()
	try:
		await attempt['client'].disconnect()
	except Exception as exc:
		logging.warning("Link disconnect failed: %s", type(exc).__name__)

async def expire(user_id: int) -> None:
	from utils import ui
	await asyncio.sleep(lifetime)
	attempt = attempts.get(user_id)
	if not attempt or attempt['timer'] is not asyncio.current_task():
		return
	if ui.get_state(user_id) in ('auth_code', 'auth_password'):
		ui.set_state(user_id, None)
	await cancel(user_id)

async def begin(user_id: int) -> dict[str, Any]:
	await cancel(user_id)
	attempt = {'client': make_client(), 'timer': asyncio.create_task(expire(user_id))}
	attempts[user_id] = attempt
	return attempt

async def close() -> None:
	for user_id in list(attempts):
		await cancel(user_id)
