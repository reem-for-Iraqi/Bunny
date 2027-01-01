<!-- Generated from docs/guide/source. Run python -m docs.build_guides -->
[Guide index](README.md) · [العربية](../ar/permissions.md)

# Manage permissions

You can let members delete their own messages while reserving full history deletion for the owner. Each feature has its own switch.

**Owner dashboard → Advanced settings → Manage permissions**

1. Find Delete entire history. The label next to it shows the current setting.
2. If the button shows All, tap once to switch to Owner (Owner only). The change saves immediately.
3. Leave Delete my messages on All. Members still need the appropriate Telegram permissions.
4. To restore access, tap the restricted feature again and check that it says All.

> All means all approved members whose access is active. The same policy applies to all of them. The owner retains access in both modes.

## What happens when you restrict a feature?

Restricting Continuous sending stops active member sends and preserves their lists. Messages already sent stay in the chat. Members must restart sending after you restore access. Keep online resumes automatically for connected, active sessions that had it enabled.

There is no group announcement. A button can remain visible. Members who try to use a restricted feature get a private notice with a Contact owner button if a support username is configured.

Blocking Repeat list for everyone or for one member prevents the next cycle. The button shows off while blocked and the saved preference is preserved.

## The 20 controls

1. Continuous sending, Auto-reply, Repeat, Repeat list, Mentions.
2. Remove all members, Mute, Unmute, Reply when muted.
3. Delete my messages, Delete by count, Delete by range, Delete entire history, Deletion exclusions.
4. Reject transfers, Keep online.
5. Create private lists, Use shared lists.
6. Reports, Monitoring.

## To pause one member

- [Manage membership](members.md)
- [Advanced settings](advanced.md)
