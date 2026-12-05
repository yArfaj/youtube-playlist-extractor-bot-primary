"""Per-chat state for ``/merge``: which videos the user collected, in order.

Telegram delivers the videos of an album concurrently, and on Vercel each
may land on a different instance, so the state is never read-modify-
written. Every fact is its own tiny private blob and the state is
rebuilt from one LIST of pathnames (Blob contents are CDN-cached after an
overwrite, but listings are not):

- ``merge/<chat>/s/<session>``  a session started (session = the
  ``/merge`` message id, so a newer session always has a larger id);
- ``merge/<chat>/e/<session>``  that session ended (merged or cancelled);
- ``merge/<chat>/i/<session>/<message_id>.<size>.<duration>.<width>.<height>.<file_id>``
  one collected video (file ids never contain dots).

The active session is the newest started one with no end marker. Without
a blob token (local / long-running hosts) a process-local dict is used.
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass, field

from services import cookie_store

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MergeItem:
    message_id: int
    file_id: str
    size: int
    duration: int
    width: int
    height: int


@dataclass
class _MemorySession:
    session_id: int
    items: dict[int, MergeItem] = field(default_factory=dict)


_memory: dict[int, _MemorySession] = {}


def _root(chat_id: int) -> str:
    return f"merge/{chat_id}/"


def _item_path(chat_id: int, session_id: int, item: MergeItem) -> str:
    name = (
        f"{item.message_id}.{item.size}.{item.duration}.{item.width}.{item.height}.{item.file_id}"
    )
    return f"{_root(chat_id)}i/{session_id}/{name}"


def _parse_item(name: str) -> MergeItem | None:
    parts = name.split(".", 5)
    if len(parts) != 6:
        return None
    try:
        message_id, size, duration, width, height = (int(p) for p in parts[:5])
    except ValueError:
        return None
    return MergeItem(message_id, parts[5], size, duration, width, height)


def _session_of(pathname: str, chat_id: int) -> tuple[str, int, str] | None:
    """Split ``merge/<chat>/<kind>/<session>[/<name>]`` → ``(kind, session, name)``."""
    rest = pathname[len(_root(chat_id)) :].split("/", 2)
    if len(rest) < 2 or not rest[1].isdigit():
        return None
    return rest[0], int(rest[1]), rest[2] if len(rest) == 3 else ""


async def start(chat_id: int, session_id: int) -> None:
    """Open a new session (any older one stops being active)."""
    if not cookie_store.blob_configured():
        _memory[chat_id] = _MemorySession(session_id)
        return
    await cookie_store.put_blob(f"{_root(chat_id)}s/{session_id}", b"1")


async def add(chat_id: int, session_id: int, item: MergeItem) -> int:
    """Record one video; return how many the session now holds."""
    if not cookie_store.blob_configured():
        session = _memory.get(chat_id)
        if session is None or session.session_id != session_id:
            return 0
        session.items[item.message_id] = item
        return len(session.items)
    await cookie_store.put_blob(_item_path(chat_id, session_id, item), b"1")
    prefix = f"{_root(chat_id)}i/{session_id}/"
    # The clip's position in send order: videos sent together (an album)
    # each get their own number instead of all reporting the same total.
    position = 0
    for blob in await cookie_store.list_blobs(prefix):
        name = (blob.get("pathname") or "")[len(prefix) :]
        head = name.split(".", 1)[0]
        if head.isdigit() and int(head) <= item.message_id:
            position += 1
    return max(position, 1)


async def active(chat_id: int) -> tuple[int, list[MergeItem]] | None:
    """The active session and its videos in send order, or ``None``."""
    if not cookie_store.blob_configured():
        session = _memory.get(chat_id)
        if session is None:
            return None
        return session.session_id, sorted(session.items.values(), key=lambda i: i.message_id)

    started: set[int] = set()
    ended: set[int] = set()
    items: dict[int, dict[int, MergeItem]] = {}
    for blob in await cookie_store.list_blobs(_root(chat_id)):
        parsed = _session_of(blob.get("pathname") or "", chat_id)
        if parsed is None:
            continue
        kind, session_id, name = parsed
        if kind == "s":
            started.add(session_id)
        elif kind == "e":
            ended.add(session_id)
        elif kind == "i" and (item := _parse_item(name)) is not None:
            items.setdefault(session_id, {})[item.message_id] = item
    live = started - ended
    if not live:
        return None
    session_id = max(live)
    if session_id < max(ended, default=0):
        return None  # a newer session already ended; this one is stale
    found = items.get(session_id, {})
    return session_id, [found[k] for k in sorted(found)]


async def end(chat_id: int, session_id: int) -> None:
    """Close the session, then best-effort delete its (and older) blobs."""
    if not cookie_store.blob_configured():
        session = _memory.get(chat_id)
        if session is not None and session.session_id <= session_id:
            del _memory[chat_id]
        return
    await cookie_store.put_blob(f"{_root(chat_id)}e/{session_id}", b"1")
    with contextlib.suppress(Exception):
        stale = [
            blob["url"]
            for blob in await cookie_store.list_blobs(_root(chat_id))
            if (parsed := _session_of(blob.get("pathname") or "", chat_id)) is not None
            and parsed[1] <= session_id
            and blob.get("url")
        ]
        await cookie_store.delete_blobs(stale)
