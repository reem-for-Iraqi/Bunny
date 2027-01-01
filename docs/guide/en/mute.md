<!-- Generated from docs/guide/source. Run python -m docs.build_guides -->
[Guide index](README.md) · [العربية](../ar/mute.md)

# Mute or unmute someone

Bunny tries to delete that person’s incoming messages in a specific chat, subject to your permissions.

**Settings (إدارة الإعدادات) → Mute mode (حالة الكتم)**

1. Choose Mute only (كتم بس) or Mute and reply (كتم + رد) to also reply from your active list.
2. In the target chat, reply to the person’s message with `mute`. The command is deleted and success is silent. If muting fails, the bot tells you why, for example when you cannot delete messages.
3. To undo the setting, reply with `unmute` or open Muted users (قائمة المكتومين) on the dashboard and tap their name.
4. To clear all entries, tap Unmute everyone (إلغاء كتم الكل).

Each muted person has separate progress. Deletion continues when the list runs out. With Repeat list enabled, another message starts the next cycle. Each incoming message triggers at most one reply. Switching lists or unmuting and muting again resets progress.

> If you only want silence, use Telegram’s notification settings. Unmuting cannot restore deleted messages.

## Related guides

- [Choose an active list](choose.md)
- [Group message alerts](monitor.md)
