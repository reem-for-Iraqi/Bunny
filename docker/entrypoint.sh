set -eu
umask 077
mkdir -p database data/media logs
if [ "${2:-}" = /app/main.py ]; then
	: "${API_ID:?missing API_ID}" "${API_HASH:?missing API_HASH}" "${BOT_TOKEN:?missing BOT_TOKEN}" "${OWNER_ID:?missing OWNER_ID}"
	case "$API_ID:$OWNER_ID" in
		0:*|*:0|*[!0-9:]*) echo 'Invalid Telegram ID' >&2; exit 1 ;;
	esac
	if [ ! -s "$TELYX_KEY_FILE" ] || { [ ! -s database/account_manager.db ] && [ -z "${BACKUP_PASSWORD:-}" ]; }; then
		echo 'Restore the database and key or run initial setup.' >&2
		exit 1
	fi
fi
exec "$@"
