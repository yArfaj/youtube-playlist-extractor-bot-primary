"""Small, stateless text-processing helpers used by the Telegram handlers."""

from __future__ import annotations

# Markdown control characters that would otherwise cause Telegram's parser
# to throw a BadRequest when present in a video title or channel name.
_MARKDOWN_SPECIALS: tuple[str, ...] = ("*", "_", "`", "[", "]")


def sanitize_text_for_telegram(text: str) -> str:
    """Strip markdown control characters that confuse Telegram parsing.

    We send messages without an explicit parse_mode, so a bare title is
    usually fine; but a stray ``*`` or ``_`` still occasionally trips the
    auto-parser, so we strip them defensively.
    """
    if not text:
        return ""
    for char in _MARKDOWN_SPECIALS:
        text = text.replace(char, "")
    return text


def truncate_text(text: str, max_length: int = 100) -> str:
    """Truncate ``text`` to ``max_length`` characters, ellipsising if cut."""
    if not text:
        return ""
    if len(text) <= max_length:
        return text
    # Reserve three characters for the ellipsis so the output never exceeds
    # the requested limit.
    return text[: max_length - 3] + "..."
