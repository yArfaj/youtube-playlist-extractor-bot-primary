"""Shared encoder/decoder for inline-button ``callback_data`` payloads.

Every button in the bot uses one of two stateless layouts:

    "<prefix>:<payload>"           — plain    (e.g. ``a:PLxxxx``)
    "<prefix>:<index>:<payload>"   — indexed  (e.g. ``r:3:PLxxxx``)

The payload is always a YouTube playlist ID — never a pointer to
in-memory state — so any process can honour a button press. That is the
property that lets the bot run on serverless platforms such as Vercel,
where the process handling a press is usually not the one that created
the button.

Telegram rejects callback_data longer than 64 bytes; callers should
check :func:`fits_limit` before attaching a button.
"""

from __future__ import annotations

MAX_CALLBACK_DATA_BYTES = 64


# ---------------------------------------------------------------------------
# Encoding
# ---------------------------------------------------------------------------


def encode_plain(prefix: str, payload: str) -> str:
    """Encode a ``<prefix>:<payload>`` callback."""
    return f"{prefix}:{payload}"


def encode_indexed(prefix: str, index: int, payload: str) -> str:
    """Encode a ``<prefix>:<index>:<payload>`` callback."""
    return f"{prefix}:{index}:{payload}"


def fits_limit(data: str) -> bool:
    """Whether ``data`` fits Telegram's callback_data size cap."""
    return len(data.encode("utf-8")) <= MAX_CALLBACK_DATA_BYTES


# ---------------------------------------------------------------------------
# Decoding (defensive: malformed input returns None, never raises)
# ---------------------------------------------------------------------------


def parse_plain(data: str | None, prefix: str) -> str | None:
    """Return the payload of a ``<prefix>:<payload>`` callback, else ``None``."""
    if not data:
        return None
    parts = data.split(":", 1)
    if len(parts) != 2 or parts[0] != prefix or not parts[1]:
        return None
    return parts[1]


def parse_indexed(data: str | None, prefix: str) -> tuple[str, int] | None:
    """Return ``(payload, index)`` of an indexed callback, else ``None``."""
    if not data:
        return None
    parts = data.split(":", 2)
    if len(parts) != 3 or parts[0] != prefix or not parts[2]:
        return None
    try:
        index = int(parts[1])
    except ValueError:
        return None
    if index < 0:
        return None
    return parts[2], index


# ---------------------------------------------------------------------------
# Handler-registration regex patterns
# ---------------------------------------------------------------------------


def plain_pattern(prefix: str) -> str:
    """Regex matching plain callbacks for ``CallbackQueryHandler``."""
    return rf"^{prefix}:"


def indexed_pattern(prefix: str) -> str:
    """Regex matching indexed callbacks for ``CallbackQueryHandler``."""
    return rf"^{prefix}:\d+:"
