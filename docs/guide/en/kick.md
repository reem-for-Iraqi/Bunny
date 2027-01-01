<!-- Generated from docs/guide/source. Run python -m docs.build_guides -->
[Guide index](README.md) · [العربية](../ar/kick.md)

# Remove group members

Your account needs permission to remove members in the group.

> [!WARNING]
> This affects every member, including real ones. Removed members cannot return until you unban them.

**Group you manage**

1. Check the group name and your permissions. Avoid testing this in an active community.
2. Send `kickall` in the chat. The bot messages you the number of members to remove and admins to skip. Tap Proceed (تنفيذ) or Cancel (إلغاء). The message expires after two minutes.
3. Bunny demotes the admins you are allowed to demote, then removes members. It skips your account, the owner, bots and admins you cannot demote.
4. Send `stopkick` in the same group to halt removal.
5. If the connection drops or Telegram asks for a wait longer than 15 minutes, removal stops and you get the reason and count. Tap Run again (إعادة العملية) to remove the rest.

> Stopping does not bring back removed members or restore demoted admins.

## Related guides

- [Stop one task or all tasks](stop.md)
