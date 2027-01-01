<!-- Generated from docs/guide/source. Run python -m docs.build_guides -->
[Guide index](README.md) · [العربية](../ar/report.md)

# Report messages

Report several messages from the same channel or group in one go. The bot sends the report in automatic rounds over the same messages until it is complete.

**Dashboard → Report (البلاغات)**

1. Copy the message links from Telegram. Check that they point to messages rather than a chat invitation.
2. Tap Report (البلاغات) and send the links in one message, one link per line. Extra spaces, blank lines and duplicate links are removed automatically.
3. All links must belong to the same channel, even when the forms differ: `t.me/c/…`, `@username` and `t.me/…`.
4. If a link is invalid or your account cannot open it, the bot shows it and asks you to correct it, while the valid links stay saved. Send the corrected links only, or send the whole list again.
5. Choose one reason from Telegram's options, then enter one comment or tap Skip (تخطي) when it is offered.
6. Sending starts right after the comment or skip. The bot sends the report in automatic rounds and updates the progress screen with the message count and the rounds done out of the total. Stop halts the request, and buttons stop responding after the first press so the report is not sent twice.
7. The bot reports acceptance only after Telegram confirms it explicitly. If Telegram asks to wait, the request stops and the wait time is shown.

> Acceptance confirms receipt only. It does not guarantee removal or action against the sender.

## Related guides

- [Link your account](account.md)
- [Why didn’t my command work?](help.md)
