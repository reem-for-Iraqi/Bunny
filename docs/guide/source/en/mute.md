[Guide index](README.md) · [العربية](../ar/mute.md)

# Mute or unmute someone

Bunny tries to delete that person’s incoming messages in a specific chat, subject to your permissions.

**{start.settings_btn|ar} → {settings.mute_reply|ar}**

1. Choose {settings.mute_reply_off|ar} or {settings.mute_reply_on|ar} to also reply from your active list.
2. In the target chat, reply to the person’s message with `mute`. The command is deleted and success is silent. If muting fails, the bot tells you why, for example when you cannot delete messages.
3. To undo the setting, reply with `unmute` or open {mute.btn|ar} on the dashboard and tap their name.
4. To clear all entries, tap {mute.unmute_all|ar}.

Each muted person has separate progress. Deletion continues when the list runs out. With {permissions.repeat_list} enabled, another message starts the next cycle. Each incoming message triggers at most one reply. Switching lists or unmuting and muting again resets progress.

> If you only want silence, use Telegram’s notification settings. Unmuting cannot restore deleted messages.

## Related guides

- [Choose an active list](choose.md)
- [Group message alerts](monitor.md)
