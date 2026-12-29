"""One shared member policy. Only restrictions are stored; the owner is exempt."""
import asyncio
import re
import config
from database import db
from utils import localization as i18n, ui

FEATURES = (
	'send', 'interaction', 'repeat', 'mention', 'kick', 'mute', 'unmute', 'mute_reply',
	'delete_own', 'delete_count', 'delete_range', 'delete_all', 'exclude',
	'transfer', 'online', 'create_list', 'ready', 'report', 'monitor',
)
restricted = set()
changes = asyncio.Lock()


def allowed(uid, feature):
	return uid == config.OWNER_ID or (feature in FEATURES and feature not in restricted)


async def require(uid, feature):
	if allowed(uid, feature):
		return True
	name = i18n.text(uid, 'permissions.' + feature)
	await ui.send_notification(uid, i18n.text(uid, 'permissions.denied', name=name),
		topic='permission.' + feature, contact=True)
	return False


async def list_allowed(uid, row):
	if not row:
		return False
	if row['is_ready']:
		if not await require(uid, 'ready'):
			return False
		from managers import process_manager
		process_manager.tag('ready')
	return True


async def load():
	from managers import client_events
	rows = await db.fetchall('SELECT feature FROM restricted_features')
	restricted.clear()
	restricted.update(row[0] for row in rows)
	client_events.refresh_hooks()


async def toggle(feature):
	if feature not in FEATURES:
		raise ValueError('Unknown feature')
	async with changes:
		# Keep the lock until both the write and enforcement have completed.
		await db.finish(asyncio.create_task(_apply(feature)))


async def _apply(feature):
	from managers import client_events, keep_online, process_manager
	if feature in restricted:
		await db.execute('DELETE FROM restricted_features WHERE feature=?', (feature,))
		restricted.remove(feature)
		client_events.refresh_hooks()
		if feature == 'online':
			await keep_online.resume_members()
		return
	await db.execute('INSERT OR IGNORE INTO restricted_features(feature) VALUES (?)', (feature,))
	restricted.add(feature)
	client_events.refresh_hooks()
	process_manager.cancel_feature(feature)
	if feature == 'online':
		keep_online.cancel_members()
	elif feature == 'delete_range':
		from handlers.user.delete.commands import range_starts, forget
		for key in list(range_starts):
			if key[0] != config.OWNER_ID:
				forget(key)
	elif feature in ('mute', 'mute_reply', 'ready'):
		from handlers.user import mute_incoming
		mute_incoming.revoke(feature)


def state_feature(uid, state):
	from handlers.user.report import REPORT_STATES
	if state in REPORT_STATES:
		return 'report'
	if state == 'monitor_add':
		return 'monitor'
	if state in ('list_ask_name', 'list_ask_content') and not ui.get_data(uid).get('is_append'):
		return 'create_list'


def bot_feature(event):
	"""Cover old keyboards and messages in multi-step forms as well as new buttons."""
	data = getattr(event, 'data', None)
	uid = event.sender_id
	if data is None:
		if re.match(r'/start(?:\s|$)', getattr(event, 'raw_text', '') or ''):
			return None
		return state_feature(uid, ui.get_state(uid))
	if data.startswith(b'report_'):
		return 'report'
	if data.startswith(b'monitor_'):
		return 'monitor'
	if data.startswith(b'mute_remove_') or data in (b'mute_clear_all', b'mute_dashboard'):
		return 'unmute'
	if data == b'list_save' or data.startswith(b'list_save_'):
		return state_feature(uid, ui.get_state(uid))
	return {
		b'lists_ready': 'ready', b'lists_custom_create': 'create_list',
		b'settings_keep_online': 'online', b'settings_block_transfer': 'transfer',
		b'settings_mute_reply': 'mute_reply',
	}.get(data)
