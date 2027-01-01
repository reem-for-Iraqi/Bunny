<!-- Generated from docs/guide/source. Run python -m docs.build_guides -->
[Guide index](README.md) · [العربية](../ar/transfer.md)

# Reject ownership transfers

When you turn on Reject transfers, Bunny automatically tries to reject transfers of channel or group ownership to your account.

> [!WARNING]
> The channel or group may be permanently deleted for everyone without asking you to confirm.

After trying to reject the transfer, Bunny sends you the result. It deletes the chat only after confirming six members or fewer.

If the count is larger or cannot be confirmed, the chat is not deleted. Bunny turns on preventive protection: it demotes the administrators, cancels the scheduled messages it can access and locks general member permissions in groups. It then reminds you every 30 seconds until you open the chat and tap I checked (تحققت). Bunny does not undo these changes afterwards.

If you intend to accept ownership of a channel or group, turn this option off before accepting it.

**Settings (إدارة الإعدادات) → Reject transfers (رفض نقل الملكية)**

## Related guides

- [Contact the previous owner](former.md)
- [Link your account](account.md)
