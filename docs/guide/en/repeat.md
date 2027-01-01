<!-- Generated from docs/guide/source. Run python -m docs.build_guides -->
[Guide index](README.md) · [العربية](../ar/repeat.md)

# Repeat a single message

Repeat text without creating a list.

**Target chat**

1. Set the sending interval first.
2. Send `repeat Meeting reminder` with your own text after the command.
3. Send `stop` in the same chat when finished.

If you use the command as a reply and the original message disappears after Bunny identifies its sender, it looks for their latest message in the same chat. If none exists, it uses a mention. If the original sender cannot be identified, the command does not start.

> Repetition continues until stopped. Use it only with the recipients’ agreement.

## Related guides

- [Set timing and order](speed.md)
- [Stop one task or all tasks](stop.md)
