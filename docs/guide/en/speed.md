<!-- Generated from docs/guide/source. Run python -m docs.build_guides -->
[Guide index](README.md) · [العربية](../ar/speed.md)

# Set timing and order

Choose how long to wait between messages and how to order the items.

**Dashboard → Settings (إدارة الإعدادات)**

1. Tap Sending interval (سرعة الإرسال) and enter a number in milliseconds. The default is 1,000 milliseconds, or one second.
2. Enter `2000` for two seconds. Values from `50` to `1800000` (30 minutes) are accepted. Anything else is rejected and you are asked for another number. Actual delivery depends on connectivity and Telegram.
3. Tap Sending order (حالة الإرسال) to switch between list order and shuffle.
4. Repeat list is off by default. It applies to private and ready lists for sending, mentions, interactive replies and mute replies. The command for repeating a single message stays independent.
5. Bunny checks permissions and your preference at the end of each cycle. Edits take effect in the next cycle. Shuffle runs again for each cycle. Restarting Bunny resets progress and keeps your preference.

> For replies that follow a sequence, select Sequential (بالترتيب).

## Related guides

- [Send a list continuously](send.md)
- [Reply to incoming messages](reply.md)
