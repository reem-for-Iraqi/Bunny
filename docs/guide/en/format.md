<!-- Generated from docs/guide/source. Run python -m docs.build_guides -->
[Guide index](README.md) · [العربية](../ar/format.md)

# Add a prefix or suffix

Attach text when sending without editing the saved list.

**Target chat**

1. For a prefix, try `start_ Reminder`. The space after the underscore puts a space between Reminder and the item.
2. For a suffix, try `start/!` to append an exclamation mark.
3. Combine both with `start_【/】`. The item “Today” becomes “【Today】”.
4. Send `stop` to end the task.

> The default symbols are underscore for a prefix and slash for a suffix. Use the owner’s symbols if customized.
> Write `//` to put a literal slash inside the text instead of starting the suffix. A slash inside a link such as `https://example.org` is not read as a separator.
>
> If your symbols overlap, such as `__` for the prefix and `_` for the suffix, the prefix is read first and the suffix is searched after it, so `start__abc` gives the prefix `abc`.

## Related guides

- [Send a list continuously](send.md)
- [Reply to incoming messages](reply.md)
