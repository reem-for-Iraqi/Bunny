set -eu
export TELYX_IMAGE="${1:-telyx:check}"
project="telyxci$$"
compose() {
	docker compose -p "$project" -f compose.yaml run --rm --no-deps -T bot "$@"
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
import main

async def check():
	assert os.getuid() == 10001
	assert main.main and flow.request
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
