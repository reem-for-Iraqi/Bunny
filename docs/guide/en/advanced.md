<!-- Generated from docs/guide/source. Run python -m docs.build_guides -->
[Guide index](README.md) · [العربية](../ar/advanced.md)

# Advanced settings

Open Advanced settings on the owner dashboard. To control access to individual features, see [Manage permissions](permissions.md).

## Set up backups

1. Configure `BACKUP_PASSWORD`. Keep the backup password and a protected copy of the original key file identified by `BUNNY_KEY_FILE` off the server. You will need both and the original owner ID to restore.
2. Create a private channel you own. Make the bot an administrator with permission to post and delete messages.
3. Open Manage data → Set backup channel. Forward a channel post or send the full channel ID or a private post link.
4. Select Back up now and check the latest timestamp in UTC. Scheduled backups run every six hours.

Once linked, the channel name appears with a Change backup channel button. The progress bar shows when the backup starts and when verification begins. Check the final status for missing files.

Backups include the database and available list media. Save the settings, key and channel index `database/recovery/channel.json` separately. Changing channels leaves existing backups in the previous channel.

## What does Partial mean?

A media file was missing or empty. Bunny saves the available data and alerts you. Rotation keeps four verified backups and protects the last complete one if available. After one complete backup and four partial ones, you keep the complete backup and the three newest partial ones.

## Restore data

1. If your database is working, make a fresh backup first. Open Manage data → Restore backup.
2. Complete backups appear first. Choose a date or upload a `.bunny` file. A partial backup cannot restore missing media.
3. Check the member and file counts. Confirm within 15 minutes. Restoring stops tasks and replaces data.

With a working database, current sessions, membership decisions and feature permissions take precedence. Members added after the snapshot retain their membership and sessions. Their settings reset to defaults and automation is disabled.

Deletion exclusions are combined: those in the backup and your current ones. If an exclusion you removed comes back, remove it again with `delexclude`.

> If the database is missing, skip initialization. Start recovery with the original key, backup password and owner ID. Send `/start` from the owner account and upload the file if the index is missing. Verify that Bunny restarts after recovery. Review memberships, sessions and feature permissions, which revert to their state at backup time.

## System health

Opening System health samples memory and CPU usage. Peak memory is the highest available reading among the last 2,016 samples since startup. Restarting clears the samples. Unavailable means the reading failed. Database and disk checks run separately.

## Stopping tasks

Stop my tasks on the dashboard stops your own tasks. Stop member tasks cancels member tasks active at confirmation. Transfer protection and owner tasks continue. Members with permission can start new tasks immediately.
