<!-- Generated from docs/guide/source. Run python -m docs.build_guides -->
[Guide index](README.md) · [العربية](../ar/delete.md)

# Delete by count or reply

Choose recent messages or everything from one message onward, subject to your permissions.

> [!WARNING]
> Deletion can include other people’s messages and cannot be undone. Check the chat and count before you proceed.

**Target chat**

1. To target the five most recent messages, send `delete 5` on its own. An album may count as one item.
2. To delete from a message up to the command, reply to it with `delete`. This includes everyone’s messages and the replied message itself.
3. Sending `delete` with no count and no reply targets the entire history in groups and channels. It is disabled in private chats. Use a range to specify both endpoints.
4. A message from your account appears in the chat with the count and exclusions. Tap Proceed (تنفيذ) or Cancel (إلغاء). Only you can use the buttons, and the message disappears after two minutes. Others in the chat can see it until then.
5. Send `stop` to interrupt a running task.
6. If Telegram asks for a wait longer than 15 minutes, deletion stops and you get the reason. Tap Run again (إعادة العملية) afterwards to delete the rest.

> Exclusions and permissions affect the result. Check the chat if Bunny cannot confirm the count.

## Related guides

- [Protect a message from deletion](exclude.md)
- [Delete between two messages](range.md)
- [Delete one person’s messages](person.md)
- [Delete your own messages](mine.md)
