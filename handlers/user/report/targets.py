"""قراءة روابط البلاغ وتحديد محادثتها."""
import re

from telethon import types, utils

LINK = re.compile(r'https://t\.me/(c/[0-9]{1,16}|[A-Za-z0-9_]{1,32})/([0-9]{1,10})')


def parse_link(line):
	match = LINK.fullmatch(line)
	if not match:
		return None
	name, number = match.groups()
	message = int(number)
	if not 0 < message < 2 ** 31 or (name.startswith('c/') and not int(name[2:])):
		return None
	return name, message


def link_of(name, message):
	return f'https://t.me/{name}/{message}'


def unique(text):
	lines = []
	for line in (text or '').splitlines():
		line = line.strip()
		if line and line not in lines:
			lines.append(line)
	return lines


async def resolve_channel(user_client, name):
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
