[Guide index](README.md) · [العربية](../ar/range.md)

# Delete between two messages

Select a range that includes both the first and last message.

> [!WARNING]
> The end command starts deletion without a preview. Stopping cannot recover deleted messages.

**Within the same chat**

1. Reply to the first message with `delstart`. This saves the starting point only.
2. To correct it, set a new starting point. To let the selection expire, leave it unfinished for 15 minutes.
3. Within that time, reply to the last message with `delend` to start deletion.
4. Selecting messages three and six targets messages three, four, five and six, subject to exclusions.

> You can select in either order. Without a reply, the command’s position becomes that endpoint. Start again if the selection expires.

## Related guides

- [Protect a message from deletion](exclude.md)
- [Delete by count or reply](delete.md)
- [Stop one task or all tasks](stop.md)
