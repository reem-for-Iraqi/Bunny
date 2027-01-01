<!-- Generated from docs/guide/source. Run python -m docs.build_guides -->
[Guide index](README.md) · [العربية](../ar/person.md)

# Delete one person’s messages

Delete everything one person sent in the chat, old and new, without touching anyone else’s messages.

> [!WARNING]
> Deleted messages cannot be recovered. Check the name and count in the confirmation first.

**Target chat**

1. Reply to any message from that person with `deluser` to delete all their messages.
2. To delete only their last fifty, reply with `deluser 50`.
3. Without a reply nothing is deleted, and you get a notice.
4. Inside a topic, deletion stays in that topic.
5. Send `stop` to interrupt a running task.

> Protected messages stay. The command needs the Delete by range (الحذف بالنطاق) permission.

## Related guides

- [Delete by count or reply](delete.md)
- [Protect a message from deletion](exclude.md)
