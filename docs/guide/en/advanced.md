# Advanced settings

Set BACKUP_PASSWORD and keep it and a separate protected copy of the original BUNNY_KEY_FILE off the server. Restoration requires both and the original owner ID. Never send secrets in chat. Backups cover the application database and registered list media. Keep deployment settings, the session key and the channel index separately.

Open Advanced settings and select Manage data in the owner dashboard. Create a private channel you own and give the bot permission to post and delete messages.

Choose Set backup channel. Forward a post or send the full channel ID or a private post link. Choose Back up now to create the first backup immediately. Check the latest timestamp in UTC.

Bunny backs up every six hours and keeps four verified downloads. Changing channels leaves prior files in the old channel.

Choose Restore backup and pick a date or upload a .bunny file. Check the member and file counts and confirm within 15 minutes. Back up first. Restoration stops tasks and replaces data. When a working database exists, current sessions and membership decisions take precedence. Members added after the snapshot retain access and sessions with automation disabled and settings reset.

If the database is missing, send /start and restore by file if the index is missing. In this case sessions and permissions return to their state at backup time. Review them immediately after restart.

System health shows memory, CPU, sessions, tasks and database health. Performance samples update every five minutes and remain in memory for up to a week or until restart.

Stop member tasks cancels tasks active at confirmation. Members can start again immediately. Transfer protection and owner tasks continue. Use Stop my tasks on the main dashboard for your own tasks.

[Guide index](README.md)
