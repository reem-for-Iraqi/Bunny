<!-- Generated from docs/guide/source. Run python -m docs.build_guides -->
[Guide index](README.md) · [العربية](../ar/exclude.md)

# Protect a message from deletion

Exclude a particular message from Bunny deletion commands.

**Target chat → Reply to a message**

1. Reply with `delexclude` before running a deletion command.
2. Check the notification to see whether protection was added or removed. For an album, the exclusion covers the entire album.
3. To remove the exclusion, reply with the same command again.

> Exclusions are shared across Bunny accounts in that chat. They cannot prevent manual deletion in Telegram.

## Related guides

- [Delete between two messages](range.md)
- [Delete by count or reply](delete.md)
- [Delete your own messages](mine.md)
