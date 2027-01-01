"""قراءة روابط البلاغ وتحديد محادثتها."""
import re
from typing import Any

from telethon import types, utils

from utils.kinds import Client

LINK = re.compile(r'https://t\.me/(c/[0-9]{1,16}|[A-Za-z0-9_]{1,32})/([0-9]{1,10})')


def parse_link(line: str) -> tuple[str, int] | None:
	match = LINK.fullmatch(line)
	if not match:
		return None
	name, number = match.groups()
	message = int(number)
	if not 0 < message < 2 ** 31 or (name.startswith('c/') and not int(name[2:])):
		return None
	return name, message


def link_of(name: str, message: Any) -> str:
	return f'https://t.me/{name}/{message}'


def unique(text: str) -> list[str]:
	lines = []
	for line in (text or '').splitlines():
		line = line.strip()
		if line and line not in lines:
			lines.append(line)
	return lines


async def resolve_channel(user_client: Client, name: str) -> Any:
	target = types.PeerChannel(int(name[2:])) if name.startswith('c/') else '@' + name
	try:
		peer = await user_client.get_input_entity(target)
	except Exception:
		return None
	if not isinstance(peer, types.InputPeerChannel):
		return None
	if isinstance(target, types.PeerChannel) and utils.get_peer_id(target) != utils.get_peer_id(peer):
		return None
	return peer
