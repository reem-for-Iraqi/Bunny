[Guide index](README.md) · [العربية](../ar/reply.md)

# Reply to incoming messages

Send one item each time a matching message arrives.

**{start.settings_btn|ar} → {settings.reply_status|ar}**

1. Choose a list and switch the mode to {settings.status_interaction|ar}.
2. Send `start` on its own to reply to each new eligible message, whoever sends it. To follow one person, send the command as a reply to their message.
3. Each reply uses one list item. With {permissions.repeat_list} enabled, the next eligible message starts a new cycle. Otherwise the task ends when the list runs out. To stop early, send `stop`.

> When targeting one person, other senders do not consume items. If the matching message disappears, Bunny looks for the same sender’s latest message in that chat, then falls back to a mention if none exists. If it cannot identify the original sender, the command does not start.

## Related guides

- [Try one automatic reply](demo.md)
- [Set timing and order](speed.md)
- [Send a list continuously](send.md)
