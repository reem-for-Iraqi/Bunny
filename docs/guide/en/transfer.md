[Guide index](README.md) · [العربية](../ar/transfer.md)

# Reject ownership transfers

When enabled, Bunny watches for new Telegram notices transferring a channel or group to your account.

> [!WARNING]
> This can permanently delete a channel or group for everyone without asking you to confirm. An unknown member count blocks deletion after three attempts.

**Settings (إدارة الإعدادات) → Reject ownership transfers (رفض نقل الملكية)**

Open Warnings in Settings to review the risk of permanent deletion before enabling this option.

1. If you intend to accept ownership, switch this setting off before the transfer.
2. When enabled, Bunny tries the rejection button on a matching original Telegram notice from `777000`. A rejection marker ends the process.
3. If the button remains, Bunny checks the transfer log, both parties, current ownership and the notice again before attempting deletion.
4. A verified count above five blocks deletion. Missing counts are retried after one second and then two seconds. With a confirmed count of five or fewer, Bunny may delete immediately if the other checks pass.
5. If Bunny cannot confirm the outcome, check the notice and ownership in Telegram yourself.

> The setting is off by default. Enabling it does not process past transfers.

## Related guides

- [Contact the previous owner](former.md)
- [Link your account](account.md)
