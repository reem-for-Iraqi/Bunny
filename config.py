import os

def load_env():
	try:
		with open(".env", "r", encoding="utf-8") as f:
			for line in f:
				line = line.strip()
				if line and not line.startswith("#"):
					parts = line.split("=", 1)
					if len(parts) == 2:
						os.environ[parts[0].strip()] = parts[1].strip()
	except FileNotFoundError:
		pass

load_env()

API_ID = int(os.getenv("API_ID", 0))
API_HASH = os.getenv("API_HASH", "")
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
from utils.setup_env import numeric_id
OWNER_ID = numeric_id(os.environ["OWNER_ID"]) if os.getenv("OWNER_ID") else 0
ADMIN_USERNAME_TO_CONNECT = os.getenv("ADMIN_USERNAME_TO_CONNECT", "your_admin_username")
DB_PATH = "database/account_manager.db"
MEMBER_PERMISSIONS = "data/member_permissions.db"
TRANSFER_REMINDERS = "data/transfer_reminders.json"
NOTICES = "data/notices.json"

DELETE_BATCH_SIZE = 50
DELETE_BATCH_DELAY = 2
DELETE_CONFIRM_WAIT = 5

REPORT_MAX_COUNT = 10
REPORT_UPDATE_EVERY = 1
# البند 190: مدة عشوائية بين الجولات بالملي ثانية، بخطوات من مئة.
REPORT_DELAY_MS = (100, 3000)
REPORT_DELAY_STEP_MS = 100
REPORT_MAX_LINKS = 100

KEEP_ONLINE_INTERVAL_MINUTES = 2

LOG_FILE = "logs/bot.log"

