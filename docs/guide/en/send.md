<!-- Generated from docs/guide/source. Run python -m docs.build_guides -->
[Guide index](README.md) · [العربية](../ar/send.md)

# Send a list continuously

Bunny sends the list once by default. To start another cycle after the last item, enable Repeat list under Sending order (حالة الإرسال) in Settings (إدارة الإعدادات).

**Settings (إدارة الإعدادات) → Reply mode (حالة الرد)**

1. Choose a list and set the sending interval.
2. Select Continuous (طول الوقت).
3. Send `start` on its own to post to the chat. Send it as a reply to target a specific message.
4. Send `stop` in the same chat to end the loop.

If the message disappears after Bunny identifies the sender, it looks for their latest message in the same chat. If none exists, it uses a mention. If the original sender cannot be identified, the command does not start.

If Telegram asks for a wait, Bunny waits up to 15 minutes and continues. If the wait is longer, you lose permission to write or three messages in a row cannot be confirmed, sending stops and you get the reason.

> Only use this where repeated messages are welcome. Turning off Repeat list lets the current cycle finish.

## Related guides

- [Stop one task or all tasks](stop.md)
- [Set timing and order](speed.md)
- [Add a prefix or suffix](format.md)
