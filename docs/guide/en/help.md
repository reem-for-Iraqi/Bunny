<!-- Generated from docs/guide/source. Run python -m docs.build_guides -->
[Guide index](README.md) · [العربية](../ar/help.md)

# Why didn’t my command work?

Find the symptom that matches what you see.

**Quick checks**

1. Seeing Request membership (طلب عضوية)? Contact the owner. The owner can also resume suspended access.
2. If the command stayed visible, check your session and the current keyword. Type it yourself in the target chat. Forwarded commands and chat commands typed inside the bot are ignored.
3. Did the command disappear without a reply? Check the active list and its contents. Interactive mode waits for a new message, possibly from one specific person.
4. At the task limit? Stop another task first. If one is running in this chat, stop it before starting another here.
5. Missing range start? Check the chat and the 15-minute timeout. Avoid repeating a deletion command when its outcome is uncertain.
6. An Owner only notice means the owner has restricted this feature for all members. Contact the owner to request access.

The bot chat keeps only the latest notice for each kind of task, such as deletion or removal. A notice with Run again (إعادة العملية) stays until a new one arrives for the same chat.

> When asking for help, share the button name or command and the error text. Remove private details and account secrets.

## Related guides

- [Link your account](account.md)
- [Choose an active list](choose.md)
- [Stop one task or all tasks](stop.md)
