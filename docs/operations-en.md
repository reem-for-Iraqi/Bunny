# Bunny 1.0 · Operations


## Upgrading an existing installation

Stop the previous service and back up the data and key first. In Docker, set `COMPOSE_PROJECT_NAME` in `.env` to the previous Compose project name to reuse its volumes. Verify the state and keys mounts before startup. Use `BUNNY_IMAGE` for image overrides. Outside Docker, set `BUNNY_KEY_FILE` to the original key path. Do not initialize a new key. Database initialization updates the session label.

[العربية](operations-ar.md) · [Project](../README.md)

## Review before enabling

Transfer protection watches new messages from 777000. A matching notification triggers one rejection attempt. If its button remains unchanged, the fallback can permanently delete a channel or supergroup for everyone. It checks the current owner, a matching pair of admin events near the notification, the notification again and the setting. A known count above five blocks deletion. **When a count is unavailable, retry after one second and then two seconds. An unknown count blocks deletion.** Membership can change between checks. Turn the feature off before an intentional transfer. Use only disposable chats for live tests.

The service allows five simultaneous operations per user, one per chat. The minimum send interval is 100 ms. Continuous lists repeat until stopped. Changing reply mode applies to new operations. Shared deletion exclusions are scoped to the chat. Range starts expire after 15 minutes. An unqualified delete can target the entire history. Test moderation only in a chat you control.

## New installation

Use Docker Engine with Compose v2, a private Linux host and the repository root. Keep credentials, user data and recovery copies outside Git. Run the wizard once on the host before Compose reads the project.

~~~sh
python3 utils/setup_env.py
~~~

Choose 1 for Arabic or 2 for English. The wizard hides the hash, token and optional backup password, checks formats offline and creates `.env` with mode 600 on Linux. It never replaces an existing file. Without Python on the host, copy `.env.example` to `.env` with mode 600 and edit it locally. Continue with the Docker initialization below.

**Direct Python installation** After installing dependencies, run `python main.py` from the repository root. The wizard opens in a terminal when no file or configuration values are present. Confirm with `y` only for an empty installation to create the key and database. Restore the original configuration and key for upgrades. If preparation stops after saving the file, check for an existing key before resuming with `python prepare.py`. Use `--init-key` only for a fresh installation with no key or database.

API_ID and OWNER_ID are positive decimal IDs. API_HASH belongs to the Telegram application, BOT_TOKEN to the bot, and ADMIN_USERNAME_TO_CONNECT is the support username. Do not post these values. Leave the Compose key path unchanged.

Build locally before the first registry release. Use the same shell for the following commands.

~~~sh
export BUNNY_IMAGE=bunny:local
docker build --pull -t "$BUNNY_IMAGE" .
docker compose config -q
docker compose run --rm bot python /app/prepare.py --init-key
docker compose run --rm bot python /app/prepare.py
docker compose up -d
docker compose logs --tail 40 bot
~~~

Use --init-key only on a new, empty installation. The runtime uses UID 10001, a read-only root filesystem and separate named volumes for /state and /keys. No public ports are needed. Do not use docker compose down -v on a real installation. Keep the Compose project name stable.

Approved members link their own account in the bot with Add session (phone, code, then the two-step password if set), with no restart. These details pass through the bot server, so protect the server and the session key. Never share server credentials.

## Existing data and updates

Stop the old service. Keep a verified independent backup of the original database including SQLite sidecars, media, bot session, logs, configuration and encryption key. Restore copies into the volumes before first startup. Preserve relative paths and make them writable by UID 10001. Keep a separate protected copy of the key.

| Source | Container |
|---|---|
| database/account_manager.db and sidecars | /state/database/ |
| data/media/ | /state/data/media/ |
| bot_session.session and sidecars | /state/ |
| logs/ | /state/logs/ |
| Existing BUNNY_KEY_FILE | /keys/session.key |

Check that the original database exists before running prepare.py without --init-key. Verify existing user records before starting. If the database is missing, normal startup stops or enters owner-confirmed recovery when a backup password is configured. Running prepare.py explicitly can initialize an empty database. Do not run two instances with the same sessions. Valid encrypted sessions retain their format. Processes in memory do not resume after a restart.

Once main is published, authenticate Docker to ghcr.io on the host with package read access. Remove the local BUNNY_IMAGE override. Pin a known commit tag in .env for reproducible upgrades or follow main. Back up before updating.

~~~sh
unset BUNNY_IMAGE
docker compose pull
docker compose up -d
docker compose logs --tail 40 bot
~~~

For rollback, stop the service and restore the prior image tag with its matching backup and key. Keep image and data backups independent. If startup fails, check volume ownership and the original key before retrying. Never regenerate a key for an existing encrypted database.

## Verification

Run the checks in the project README with Python 3.12. The stress test simulates traffic. CI builds the Linux image, checks non-root execution, loads a simulated encrypted session across disposable containers and scans the image. No test contacts Telegram. Publishing is restricted to main after both jobs succeed. A successful build does not deploy a server. View runs under Actions → Bunny.

## Name and alerts

On startup the bot tries to set its default, Arabic and English display name to Bunny. The username stays unchanged.

Routine reports are silent. Busy and task limit reminders are limited to one per minute per user, language and reason. Unexpected session failures and unconfirmed ownership protection outcomes trigger generic owner alerts, limited to one per issue type every 15 minutes while running. These alerts omit chat names and contents.

## [Advanced settings](guide/en/advanced.md)

Set BACKUP_PASSWORD and keep it and a separate protected copy of the original BUNNY_KEY_FILE off the server. Restoration requires both and the original owner ID. Never send secrets in chat. Backups cover the application database and registered list media. Keep deployment settings, the session key and the channel index separately.

Backups with missing or empty media are marked partial. Rotation protects the last complete backup. Restore lists complete backups first and requires confirmation. A partial restore skips unavailable media. The first upgrade merges duplicate mute records by account, chat and target, after taking an encrypted snapshot.

The channel index lives in `database/recovery/channel.json`. For disaster recovery the database and SQLite sidecars must be absent. Keep the original key, owner ID and password. Skip fresh initialization. The service supervisor should restart Bunny after file recovery. Take an independent backup before restoring.
