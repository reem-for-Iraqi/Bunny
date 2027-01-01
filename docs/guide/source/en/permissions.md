[Guide index](README.md) · [العربية](../ar/permissions.md)

# {advanced.permissions}

You can let members delete their own messages while reserving full history deletion for the owner. Each feature has its own switch.

**Owner dashboard → {advanced.title} → {advanced.permissions}**

1. Find {permissions.delete_all}. The label next to it shows the current setting.
2. If the button shows {permissions.short_all}, tap once to switch to {permissions.short_owner} ({permissions.owner}). The change saves immediately.
3. Leave {permissions.delete_own} on {permissions.short_all}. Members still need the appropriate Telegram permissions.
4. To restore access, tap the restricted feature again and check that it says {permissions.short_all}.

> {permissions.short_all} means all approved members whose access is active. The same policy applies to all of them. The owner retains access in both modes.

## What happens when you restrict a feature?

Restricting Continuous sending stops active member sends and preserves their lists. Messages already sent stay in the chat. Members must restart sending after you restore access. {settings.keep_online} resumes automatically for connected, active sessions that had it enabled.

There is no group announcement. A button can remain visible. Members who try to use a restricted feature get a private notice with a {permissions.contact} button if a support username is configured.

Blocking {permissions.repeat_list} for everyone or for one member prevents the next cycle. The button shows off while blocked and the saved preference is preserved.

## The 20 controls

1. {permissions.send}, {permissions.interaction}, {permissions.repeat}, {permissions.repeat_list}, {permissions.mention}.
2. {permissions.kick}, {permissions.mute}, {permissions.unmute}, {permissions.mute_reply}.
3. {permissions.delete_own}, {permissions.delete_count}, {permissions.delete_range}, {permissions.delete_all}, {permissions.exclude}.
4. {permissions.transfer}, {permissions.online}.
5. {permissions.create_list}, {permissions.ready}.
6. {permissions.report}, {permissions.monitor}.

## To pause one member

- [Manage membership](members.md)
- [{advanced.title}](advanced.md)
