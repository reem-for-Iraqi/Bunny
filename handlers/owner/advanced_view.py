"""أدوات عرض شاشات الإعدادات المتقدمة."""
from datetime import UTC, datetime
from typing import Any

from telethon import Button

import config
from utils import localization as i18n
from utils import ui
from utils.kinds import Client, Event


def label(key: str, **values: Any) -> str:
	return i18n.text(config.OWNER_ID, 'advanced.'+key, **values)


def button(key: str, action: str | None = None, **style: Any) -> list[Any]:
	text = label(key)
	data = ('advanced_'+(action or key)).encode()
	return [ui.styled_button(text, data, **style) if style else Button.inline(text, data)]


def authorized(event: Event) -> bool:
	return bool(config.OWNER_ID and event.sender_id == config.OWNER_ID and event.is_private)


async def show(event: Event, bot: Client, text: str, rows: list[list[Any]] | None = None, back: str | None = 'menu') -> None:
	buttons = list(rows or [])
	if back:
		buttons.append(button('back', back))
	await ui.send_or_edit(event, bot, text, buttons)


def stamp(item: dict[str, Any]) -> str:
	return (label('partial') + ' ' if item.get('partial') else '') + datetime.fromtimestamp(item['stamp'],UTC).strftime('%Y-%m-%d %H:%M:%S UTC') + f" · #{item['id']}"
