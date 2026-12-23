[Guide index](README.md) · [العربية](../ar/transfer.md)

# Reject ownership transfers

When enabled, Bunny watches for new Telegram notices transferring a channel or group to your account.

> [!WARNING]
> This can permanently delete a channel or group for everyone without asking you to confirm. If the member count stays unavailable, even a chat with more than five members could be deleted.

**Settings (إدارة الإعدادات) → Reject ownership transfers (رفض نقل الملكية)**

1. If you intend to accept ownership, switch this setting off before the transfer.
2. When enabled, Bunny tries the rejection button on a matching original Telegram notice from `777000`. A rejection marker ends the process.
3. If the button remains, Bunny checks the transfer log, both parties, current ownership and the notice again before attempting deletion.
4. A verified count above five blocks deletion. With five or fewer members, or if the count remains unknown after a retry, Bunny may delete immediately if the other checks pass.
5. If Bunny cannot confirm the outcome, check the notice and ownership in Telegram yourself.

> The setting is off by default. Enabling it does not process past transfers.

## Related guides

- [Contact the previous owner](former.md)
- [Link your account](account.md)
