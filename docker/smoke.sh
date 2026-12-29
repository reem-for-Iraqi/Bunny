set -eu
export BUNNY_IMAGE="${1:-bunny:check}"
project="bunnyci$$"
compose() {
	docker compose -p "$project" -f compose.yaml run --rm --no-deps -T -e OWNER_ID=1 bot "$@"
}
cleanup() {
	docker compose -p "$project" -f compose.yaml down -v
}
trap cleanup EXIT
compose python /app/prepare.py --init-key
compose python - <<'PY'
import asyncio
import os
from database import db, models
from utils import localization
from handlers.user.report import flow
from handlers.user.report import handlers as report_handlers
import main

class Bot:
	def __init__(self):
		self.handlers = []

	def add_event_handler(self, handler, event):
		self.handlers.append((handler, event))


async def check():
	assert os.getuid() == 10001
	assert main.main
	for name in ('start_report_flow', 'handle_links_input', 'resolve', 'probe_report_options', 'advance_report', 'choose', 'skip', 'comment', 'launch', 'stop'):
		assert callable(getattr(flow, name, None)), name
	assert callable(report_handlers.register_report_handlers)
	bot = Bot()
	report_handlers.register_report_handlers(bot)
	assert len(bot.handlers) == 6, len(bot.handlers)
	assert localization.text(42, 'start.settings_btn') == 'إدارة الإعدادات'
	await db.init_db()
	await models.add_user(42, 'test')
	await models.update_settings(42, language='en')
	await models.save_session(42, 'simulation')

asyncio.run(check())
PY
compose python /app/prepare.py
compose python - <<'PY'
import asyncio
from database import models
from utils import localization
asyncio.run(localization.load_preferences())
assert localization.text(42, 'start.settings_btn') == 'Settings'
assert asyncio.run(models.get_session(42)) == 'simulation'
PY
compose python - <<'PY'
import os
import tempfile
from pathlib import Path
import config
from database import archive, restore, db
from contextlib import closing

config.OWNER_ID = 42
os.environ['BACKUP_PASSWORD'] = os.urandom(32).hex()
with tempfile.TemporaryDirectory(dir='/state') as folder:
	path = Path(folder)/'smoke.bunny'
	archive.create(path)
	config.DB_PATH = str(Path(folder)/'clean.db')
	restore.apply(path,archive.digest(path),True)
	with closing(db.get_connection()) as conn:
		assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
		assert conn.execute('SELECT language FROM settings WHERE user_id=42').fetchone()[0] == 'en'
PY
