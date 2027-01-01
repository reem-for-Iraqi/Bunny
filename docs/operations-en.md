# Running and updating Bunny

[العربية](operations-ar.md) · [Project](../README.md) · [User guide](guide/en/README.md)

## Individual permissions

Keep both files with the installation when moving servers. The member restrictions live in `data/member_permissions.db`. The empty file `data/member_permissions.db.initialized` records that the store has been initialized. Both stay outside portable restores. If only the marker remains, recover the original permissions database before starting. Deleting both files makes the installation indistinguishable from first use.

Ownership reminders live in a separate file, `data/transfer_reminders.json`. It is not part of backups or restores. To keep pending reminders on a new server, copy the file yourself while the bot is stopped. A damaged file is kept aside with `damaged` in its name and a new one is started.

## Choose your starting point

| Situation | First step |
|---|---|
| New installation with no data | Use a launcher or follow the fresh Docker instructions. |
| Existing encrypted database | Stop the old service and preserve the original database and key. |
| Legacy database that has never been encrypted | Read “First upgrade of an unencrypted database” before creating a key. |
| Missing or zero-byte database | Stop. Skip `prepare.py` and key creation. Follow “Missing database” below. |

## Review before enabling

Transfer protection watches new messages from 777000. After a reconnect it reads the latest ones once, handles transfers up to three minutes old and only alerts about older ones within 24 hours. A notice with the same official shape in another language is rejected only when the admin log proves the transfer of a single chat named in its title. A matching notification triggers one rejection attempt. If its button remains unchanged, the fallback can permanently delete a channel or supergroup for everyone. It checks the current owner, a matching pair of admin events near the notification, the notification again and the setting. **Deletion requires two successful counts of at most six, the second one right before the request, within three reads for the whole operation. A count above six, or a count that cannot be confirmed, never deletes the chat.** Bunny contains it instead: it demotes every administrator including bots, cancels the scheduled messages the account can access and, in supergroups, locks the general member permissions. Bunny does not undo these changes after confirmation. If ownership cannot be proven, nothing is changed and the account holder is alerted. Membership can change between checks. Turn the feature off before an intentional transfer. Use only disposable chats for live tests.

After containment, the account holder gets one alert at once and then every 30 seconds, combining all pending chats of that account. The check button closes only its own chat. Each repeat first verifies ownership in one batched request and closes a chat automatically once lost ownership or deletion is proven. A failed check does not close it. Pausing the session, removing the membership or revoking the feature suspends reminders. Restored members need verified ownership before reminders resume. Logging out or removing a member with data erases them. A temporary disconnect, a restart or the member turning the option off does not stop pending reminders, and containment is never repeated. Basic groups that are not supergroups only get the rejection attempt and the alert.

The service allows five simultaneous operations per user, one per chat. The send interval is between 50 ms and 30 minutes. A list is sent once, and repeats until stopped when Repeat list is on. Changing reply mode applies to new operations. Shared deletion exclusions are scoped to the chat. Range starts expire after 15 minutes. An unqualified delete targets the entire history in groups and channels and is disabled in private chats. Deletion and removal ask for confirmation first, and the question expires after two minutes. The deletion question appears in the chat through inline mode, which the owner enables once in BotFather with `/setinline`. Without it, or where a chat blocks it, the question arrives in the bot chat. Removal sends up to four requests at a time and leaves removed members banned. Test moderation only in a chat you control.

An internal watchdog exits with code 70 when the event loop stops for three minutes, and the Docker restart policy starts the bot again. Without Docker, use a service that restarts it. Network loss does not count. At startup, media files that no list references are deleted after 24 hours, unless a restore is incomplete or a list cannot be read. `data/notices.json` keeps the ID, time and text fingerprint of recent notices without their text. It is outside backups, and losing it only leaves old notices visible. `python -m tests.probe_transfer` is an observation-only tool for a test account. It shows when the channel update and the transfer notice arrive, without names or IDs.

## First run without Docker

Extract the project into a private folder. On Windows, double-click `Start.cmd`. On Ubuntu or Debian, run `bash start.sh` from that folder. The launcher checks for Python 3.11–3.15 and offers installation through WinGet or apt if needed. It prepares `.venv` and installs the pinned dependencies.

Choose a language, enter your settings and confirm initialization only for an empty installation. Keep the window open. Reuse the same launcher next time. To check the environment without starting the bot, run `Start.cmd --check` or `bash start.sh --check`. This can install missing dependencies.

### Manual Python setup

Use one of these sequences from the project root with a supported interpreter.

**Linux**

~~~sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.lock
~~~

**Windows Command Prompt**

~~~bat
python -m venv .venv
.venv\Scripts\activate.bat
python -m pip install -r requirements.lock
~~~

For a fresh installation, run `python main.py`. Automatic setup can create `.env` or complete missing fields in it. If interrupted, rerun the same launcher to resume pending setup. For an existing installation, restore the original files before startup.

## Configuration

API_ID and OWNER_ID are positive decimal IDs. API_HASH belongs to the Telegram application, BOT_TOKEN to the bot, and ADMIN_USERNAME_TO_CONNECT is the support username. Do not post these values. Leave the Compose key path unchanged.

`BACKUP_PASSWORD` is optional for normal operation and required for channel backups and recovery. `BUNNY_KEY_FILE` points to the session key. Its local default is `~/.bunny/session.key`. Keep `/keys/session.key` in Docker. Keep credentials, keys and data out of Git.

## First run with Docker

Use Docker Engine with Compose v2 on Linux. Run commands from the repository root. Skip this section when upgrading.

~~~sh
python3 utils/setup_env.py
~~~

Choose 1 for Arabic or 2 for English. The wizard hides the hash, token and optional backup password, checks formats offline and creates `.env` with mode 600 on Linux. It never replaces an existing file. Without Python on the host, copy `.env.example` to `.env` with mode 600 and edit it locally. Continue with the Docker initialization below.

Replace all example values, including the zero IDs. To build locally, run the following in the same shell. Skip just the build block if you selected a prebuilt image.

~~~sh
export BUNNY_IMAGE=bunny:local
docker build --pull -t "$BUNNY_IMAGE" .
~~~

The following initialization commands are for an empty installation. The key creation command also prepares the database.

~~~sh
docker compose config -q
docker compose run --rm bot python /app/prepare.py --init-key
docker compose up -d
docker compose logs --tail 40 bot
~~~

The runtime uses UID 10001, a read-only root filesystem and separate named volumes for `/state` and `/keys`. No public ports are needed. Never run `docker compose down -v` on a live installation. Keep the project name stable. To reuse an image selection across shells, set `BUNNY_IMAGE` in `.env`.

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
| database/recovery/channel.json | /state/database/recovery/ |
| database/backups/ | /state/database/backups/ |

For Docker, set `COMPOSE_PROJECT_NAME` in `.env` to the previous project name and verify the state and key mounts. Outside Docker, extract a fresh copy, follow the manual environment setup above and copy the original `.env` and data into their original relative locations. Keep the old source code separate. Never run two instances with the same sessions.

### Existing encrypted database

Use the original owner ID and key. Set `BUNNY_KEY_FILE` to the correct local path if needed. A replacement key cannot decrypt existing sessions. Confirm that the original database is present and nonempty before running `python prepare.py` locally or `docker compose run --rm bot python /app/prepare.py` in Docker. Explicit preparation can initialize an empty database at a missing path. Check existing member records before starting.

### First upgrade of an unencrypted database

Only use this exception if you have verified that the old database has never contained encrypted sessions and there is no previous key. Back up the original and test on a separate copy. Run `python prepare.py --init-key` once, or `docker compose run --rm bot python /app/prepare.py --init-key` in Docker. If unsure, stop and check the previous installation first.

### What migration changes

Before a schema upgrade or adding the mute constraint, Bunny saves an encrypted snapshot in `database/backups` and tests the migration on a temporary copy. It can add columns, encrypt legacy sessions or update their storage label while preserving the original session value. Duplicate mutes for the same account, chat and target become one active record. Valid sessions do not need to be linked again because of this upgrade.

Start with your usual launcher, `python main.py` or `docker compose up -d`. In-memory tasks do not resume after restart.

### Update the Docker image

Once main is published, authenticate Docker to ghcr.io on the host with package read access. Remove the local BUNNY_IMAGE override. Pin a known commit tag in .env for reproducible upgrades or follow main. Back up before updating.

~~~sh
unset BUNNY_IMAGE
docker compose pull
docker compose up -d
docker compose logs --tail 40 bot
~~~

For rollback, stop the service and restore the prior image tag with its matching backup and key. Keep image and data backups independent. If startup fails, check volume ownership and the original key before retrying. Never regenerate a key for an existing encrypted database.

## Missing database

1. Stop the service and check paths and volume mounts. An existing zero-byte database stops startup. Preserve it and any SQLite sidecars separately before recovery.
2. If you have the original files, restore them with their key first. To recover from a `.bunny` file, keep the original key, owner ID and backup password. The target database and its SQLite sidecars must be absent.
3. With the key present and database absent, normal startup stops without `BACKUP_PASSWORD`. With it configured, start without running preparation. Send `/start` from the owner account, select a backup or upload the file if the index is missing. Check the preview and confirm within 15 minutes.
4. Verify the service restarts after recovery, or start it manually. Review the restored sessions, memberships and permissions.

## Backups and permissions

Channel backups include the database and available list media. Preserve the key, backup password, configuration and channel index separately. Missing or empty media makes a backup partial. Rotation protects the last complete backup. Complete backups appear first. Restoring a partial backup skips unavailable media.

[Manage data and system health](guide/en/advanced.md) · [Manage permissions](guide/en/permissions.md)

## Verification

Run the checks in the project README with Python 3.12. The stress test simulates traffic. CI builds the Linux image, checks non-root execution, loads a simulated encrypted session across disposable containers and scans the image. No test contacts Telegram. Publishing is restricted to main after `verify`, `image` and `launcher` succeed. A successful build does not deploy a server. View runs under Actions → Bunny.

## Name and alerts

On startup the bot tries to set its default, Arabic and English display name to Bunny. The username stays unchanged.

Routine reports are silent. Busy and task limit reminders are limited to one per minute per user, language and reason. Unexpected session failures and unconfirmed ownership protection outcomes trigger generic owner alerts, limited to one per issue type every 15 minutes while running. These alerts omit chat names and contents.
