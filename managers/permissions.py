"""One shared member policy. Only restrictions are stored; the owner is exempt."""
import asyncio
import logging
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import config
from database import db
from utils import localization as i18n
from utils import ui

FEATURES = (
	'send', 'interaction', 'repeat_list', 'repeat', 'mention', 'kick', 'mute', 'unmute', 'mute_reply',
	'delete_own', 'delete_count', 'delete_range', 'delete_all', 'exclude',
	'transfer', 'online', 'create_list', 'ready', 'report', 'monitor',
)
restricted = set()
member_restricted = set()
changes = asyncio.Lock()
loaded_store = None


def store_path():
	"""البند 18: مخزن مستقل للقيود الفردية خارج قاعدة التشغيل، فلا يدخل الأرشيف ولا الاستعادة."""
	return Path(config.MEMBER_PERMISSIONS).resolve()


def store_connect():
	path = store_path()
	path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
	marker = path.with_name(path.name + '.initialized')
	if loaded_store == path or marker.exists() or path.exists():
		conn = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)
		try:
			if conn.execute("SELECT value FROM meta WHERE key='initialized'").fetchone() != ('1',):
				raise sqlite3.DatabaseError('Invalid permissions metadata')
			conn.execute('SELECT db_user_id, feature FROM member_restrictions LIMIT 0')
			if not marker.exists():
				marker.touch(mode=0o600)
			return conn
		except BaseException:
			conn.close()
			raise
	conn = sqlite3.connect(path)
	conn.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)')
	conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('initialized', '1')")
	conn.execute('''CREATE TABLE IF NOT EXISTS member_restrictions (
		db_user_id INTEGER NOT NULL, feature TEXT NOT NULL,
		PRIMARY KEY (db_user_id, feature))''')
	conn.commit()
	marker.touch(mode=0o600)
	return conn


def store_read():
	with closing(store_connect()) as conn:
		return {(row[0], row[1]) for row in conn.execute('SELECT db_user_id, feature FROM member_restrictions')}


def store_clear(uid):
	with closing(store_connect()) as conn, conn:
		conn.execute('DELETE FROM member_restrictions WHERE db_user_id = ?', (uid,))


def store_write(uid, feature, restricted_state):
	with closing(store_connect()) as conn, conn:
		if restricted_state:
			conn.execute('INSERT OR IGNORE INTO member_restrictions (db_user_id, feature) VALUES (?, ?)', (uid, feature))
		else:
			conn.execute('DELETE FROM member_restrictions WHERE db_user_id = ? AND feature = ?', (uid, feature))


def allowed(uid, feature):
	if uid == config.OWNER_ID:
		return True
	if feature not in FEATURES or feature in restricted:
		return False
	return (uid, feature) not in member_restricted


async def require(uid, feature):
	if allowed(uid, feature):
		return True
	name = i18n.text(uid, 'permissions.' + feature)
	await ui.send_notification(uid, i18n.text(uid, 'permissions.denied', name=name),
		topic='permission.' + feature, contact=True, group='work')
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
	global loaded_store
	from managers import client_events
	async with changes:
		rows = await db.fetchall('SELECT feature FROM restricted_features')
		try:
			individual = await asyncio.to_thread(store_read)
		except (OSError, sqlite3.Error):
			if loaded_store != store_path():
				raise
			logging.error('Permission store unavailable, retaining last loaded restrictions')
			individual = member_restricted.copy()
		loaded_store = store_path()
		restricted.clear()
		restricted.update(row[0] for row in rows)
		member_restricted.clear()
		member_restricted.update(individual)
	client_events.refresh_hooks()


async def toggle(feature):
	if feature not in FEATURES:
		raise ValueError('Unknown feature')
	async with changes:
		# Keep the lock until both the write and enforcement have completed.
		await db.finish(asyncio.create_task(_apply(feature)))


async def clear_member(uid):
	# البند 19: الحذف مع البيانات يصفّر قيود العضو الفردية، ولا تعيدها نسخة قديمة لأنها خارج الأرشيف.
	async with changes:
		return await db.finish(asyncio.create_task(_clear_member(uid)))


async def _clear_member(uid):
	await asyncio.to_thread(store_clear, uid)
	keys = {key for key in member_restricted if key[0] == uid}
	member_restricted.difference_update(keys)
	return len(keys)


async def set_member(uid, feature, restricted_state=None):
	# البنود 17 و22: قيد فردي دائم لا يتجاوز المنع المركزي، ولا يمحو تفضيل العضو عند المنع المركزي.
	if feature not in FEATURES:
		raise ValueError('Unknown feature')
	async with changes:
		if restricted_state is None:
			restricted_state = (uid, feature) not in member_restricted
		await db.finish(asyncio.create_task(_persist_member(uid, feature, restricted_state)))


async def _persist_member(uid, feature, restricted_state):
	await asyncio.to_thread(store_write, uid, feature, restricted_state)
	key = (uid, feature)
	if restricted_state:
		member_restricted.add(key)
	else:
		member_restricted.discard(key)
	await _apply_member(uid, feature, restricted_state)


async def _apply_member(uid, feature, restricted_state):
	# R03: الكتابة صارت قبل نشر الحالة في الذاكرة؛ هنا يبقى فرض القيد فقط.
	# R04: نفس مسار الفرض بعد كل تغيير مُلتزم، مقصوراً على هذا العضو وحده.
	if not restricted_state:
		# R04: رفع المنع الفردي يعيد فقط العمليات الخلفية الاختيارية المؤهلة لهذا العضو.
		if feature == 'online':
			from managers import keep_online
			await keep_online.resume_member(uid)
		elif feature == 'transfer':
			from managers import ownership
			await ownership.resume(uid)
		return
	from managers import keep_online, process_manager
	process_manager.cancel_feature(feature, only=uid)
	if feature == 'online':
		await keep_online.stop(uid)
	elif feature == 'delete_range':
		from handlers.user.delete.commands import forget, range_starts
		for key in list(range_starts):
			if key[0] == uid:
				forget(key)
	if feature in ('mute', 'mute_reply', 'ready'):
		from handlers.user import mute_incoming
		mute_incoming.revoke(feature, only=uid)


async def _apply(feature):
	from managers import client_events, keep_online, process_manager
	if feature in restricted:
		await db.execute('DELETE FROM restricted_features WHERE feature=?', (feature,))
		restricted.remove(feature)
		client_events.refresh_hooks()
		if feature == 'online':
			await keep_online.resume_members()
		elif feature == 'transfer':
			from managers import ownership
			await ownership.resume_members()
		return
	await db.execute('INSERT OR IGNORE INTO restricted_features(feature) VALUES (?)', (feature,))
	restricted.add(feature)
	client_events.refresh_hooks()
	process_manager.cancel_feature(feature)
	if feature == 'online':
		keep_online.cancel_members()
	elif feature == 'delete_range':
		from handlers.user.delete.commands import forget, range_starts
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
	if data.startswith((b'monitor_', b'page_monitor_')):
		return 'monitor'
	if data.startswith(b'page_ready_'):
		return 'ready'
	if data.startswith((b'mute_remove_', b'page_muted_')) or data in (b'mute_clear_all', b'mute_dashboard'):
		return 'unmute'
	if data == b'list_save' or data.startswith(b'list_save_'):
		return state_feature(uid, ui.get_state(uid))
	return {
		b'lists_ready': 'ready', b'lists_custom_create': 'create_list',
		b'settings_keep_online': 'online', b'settings_block_transfer': 'transfer',
		b'settings_mute_reply': 'mute_reply', b'settings_repeat_list': 'repeat_list',
	}.get(data)
