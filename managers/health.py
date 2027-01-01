import asyncio
import logging
import time
from collections import deque
from pathlib import Path
from typing import Any

import psutil

import config
from database import db
from managers import backups, client_events, process_manager, session_link
from managers import session_manager as sessions
from managers.alerts import critical
from utils import localization as i18n
from utils import ui
from utils.kinds import Client

started = time.monotonic()
previous = started, time.process_time()
samples: deque[Any] = deque(maxlen=2016)
integrity = None
disk = 0

def memory_mb() -> float | None:
	try:
		return round(psutil.Process().memory_info().rss / 1048576, 1)
	except (OSError, psutil.Error):
		return None

def measure() -> Any:
	global previous
	now = time.monotonic()
	cpu = time.process_time()
	percent = (cpu-previous[1])*100/max(0.001,now-previous[0])
	previous = now, cpu
	return round(now-started), round(percent, 1), memory_mb(), len(sessions.clients), len(process_manager.kinds), len(asyncio.all_tasks())

faults: dict[Any, Any] = {}


def note_disconnect(uid: int, kind: str) -> None:
	# البند 125: لا استدراك تلقائي؛ يُسجَّل الانقطاع ويظهر في حالة النظام عند المالك.
	faults[uid] = (time.time(), kind)


def stopped_reason(uid: int) -> str:
	# البند 135: سبب توقّف العامل يظهر للمالك بدل الاختفاء الصامت.
	from managers import session_manager
	return session_manager.stopped.get(uid, '-')


def last_fault(uid: int) -> str:
	stamp, kind = faults.get(uid, (None, None))
	if stamp is None:
		return '-'
	return f"{kind} · {int((time.time() - stamp) / 60)}m"


def session_status(uid: int) -> tuple[str, str]:
	from managers import session_manager
	if uid != config.OWNER_ID:
		return last_fault(uid), stopped_reason(uid)
	latest = max(faults, key=lambda account: faults[account][0], default=None)
	disconnected = f'{latest} · {last_fault(latest)}' if latest is not None else '-'
	stopped = list(session_manager.stopped)[-5:]
	return disconnected, ', '.join(f'{account} · {stopped_reason(account)}' for account in stopped) or '-'


def report(uid: int) -> str:
	disconnect, stopped = session_status(uid)
	sample = measure()
	samples.append(sample)
	elapsed, cpu, memory, _users, _tasks, total = sample
	missing = i18n.text(uid, 'advanced.unavailable')
	# البند 157: أعلى استهلاك مسجّل عند فتح التقرير، مع عمر أقدم/أحدث قياس.
	peak_sample = max((s for s in samples if s[2] is not None), key=lambda s: s[2], default=None)
	peak = peak_sample[2] if peak_sample else missing
	uptime = int((time.monotonic()-started)/60)
	# R14: عمر القياس فرق ثوانٍ بين الآن ولحظة القياس ثم يُحوَّل إلى دقائق، لا طرح ثوانٍ من دقائق.
	peak_age = str(max(0, elapsed - peak_sample[0]) // 60) if peak_sample else missing
	try:
		entries = backups.state().get('entries', [])
		age = int((time.time()-entries[-1]['stamp'])/60) if entries else '-'
	except (OSError, ValueError, KeyError):
		age = '?'
	return i18n.text(uid, 'advanced.report', uptime=uptime, cpu=cpu,
		memory=missing if memory is None else memory, peak=peak, users=len(sessions.clients),
		tasks=len(process_manager.kinds), total=total, disk=disk, age=age, disconnect=disconnect, stopped=stopped, peak_age=peak_age,
		status={None:'-',True:'OK',False:'ERROR'}[integrity])

def sizes() -> float:
	folders = [Path('data/media'), Path(config.LOG_FILE).parent, Path(config.DB_PATH).parent]
	return round(sum(f.stat().st_size for p in folders for f in p.rglob('*') if f.is_file() and not f.is_symlink())/1048576, 1)

def cleanup() -> None:
	from handlers.user.list_editor import editing
	now = time.monotonic()
	for key, stamp in list(ui.touched.items()):
		if key not in editing and now-stamp >= 900 and ui.get_state(key) in ('list_ask_name','list_ask_content'):
			ui.set_state(key, None)
	for mapping in (ui.recent,client_events.seen):
		for key, expiry in list(mapping.items()):
			if expiry <= now:
				mapping.pop(key,None)

async def daily() -> None:
	global disk, integrity
	try:
		row = await db.complete(check)
		integrity = row == 'ok'
	except Exception:
		integrity = False
	if not integrity:
		await critical('owner.integrity_fault', None)
	disk = await db.complete(sizes)

def check() -> str:
	from contextlib import closing
	with closing(db.get_connection()) as conn:
		return conn.execute('PRAGMA quick_check').fetchone()[0]

async def monitor() -> None:
	tick = 0
	while True:
		try:
			await sessions.retry_stalled()
			if tick % 3 == 0:
				cleanup()
			if tick % 288 == 0:
				await daily()
			now = asyncio.get_running_loop().time()
			if sum(now-stamp >= 300 for stamp in session_link.offline.values()) >= 2:
				await critical('owner.outage', None)
			if tick % 72 == 0:
				state = backups.state()
				if state and time.time()-state['next'] > 600:
					await critical('owner.backup_fault', None)
		except Exception as exc:
			logging.warning('Health check failed: %s',type(exc).__name__)
		tick += 1
		await asyncio.sleep(300)

async def network(bot: Client) -> None:
	session_link.network = asyncio.Event()
	connected = bot.is_connected()
	try:
		while True:
			await asyncio.sleep(1 if session_link.offline else 5)
			current = bot.is_connected()
			if current and not connected:
				session_link.network.set()
				session_link.network.clear()
			connected = current
	finally:
		session_link.network = None
