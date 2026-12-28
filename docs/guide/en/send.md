[Guide index](README.md) · [العربية](../ar/send.md)

# Send a list continuously

Bunny cycles through the list until you stop it.

**Settings (إدارة الإعدادات) → Reply mode (حالة الرد)**

1. Choose a list and set the sending interval.
2. Select Send until stopped (يرسل طول الوقت).
3. Send `start` on its own to post to the chat. Send it as a reply to target a specific message.
4. Send `stop` in the same chat to end the loop.

If the message disappears after Bunny identifies the sender, it looks for their latest message in the same chat. If none exists, it uses a mention. If the original sender cannot be identified, the command does not start.

> Only use this where repeated messages are welcome. A one-item list will also loop.

## Related guides

- [Stop one task or all tasks](stop.md)
- [Set timing and order](speed.md)
- [Add a prefix or suffix](format.md)
