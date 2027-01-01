"""أدوات عرض شاشات الإعدادات المتقدمة."""
from datetime import datetime, timezone
from telethon import Button
from utils import ui, localization as i18n
import config


def label(key, **values):
	return i18n.text(config.OWNER_ID, 'advanced.'+key, **values)


def button(key, action=None, **style):
	text = label(key)
	data = ('advanced_'+(action or key)).encode()
	return [ui.styled_button(text, data, **style) if style else Button.inline(text, data)]


def authorized(event):
	return bool(config.OWNER_ID and event.sender_id == config.OWNER_ID and event.is_private)


async def show(event, bot, text, rows=None, back='menu'):
	buttons = list(rows or [])
	if back:
		buttons.append(button('back', back))
	await ui.send_or_edit(event, bot, text, buttons)


def stamp(item):
	return (label('partial') + ' ' if item.get('partial') else '') + datetime.fromtimestamp(item['stamp'],timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC') + f" · #{item['id']}"
