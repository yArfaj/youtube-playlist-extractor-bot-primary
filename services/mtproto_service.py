"""Large-file transfer for the bot over MTProto (Telethon, bot login).

The plain Bot API lets a bot download at most 20 MB and upload at most
50 MB, far too little for hour-long videos. Logging in to MTProto *as
the same bot* (``TELEGRAM_API_ID`` / ``TELEGRAM_API_HASH`` from
my.telegram.org plus the existing bot token) lifts both limits to 2 GB.

Only file transfer goes through here; every other interaction stays on
``python-telegram-bot``. Messages are addressed by ``(chat_id,
message_id)`` — bots may fetch messages by ID in their own private
chats, and Telethon resolves a user the bot has talked to with
``access_hash=0``, so no session state has to be persisted.

Speed: Telethon's own ``download_media`` / ``send_file`` move one 512 KB
part per round trip, so a 200 MB file needs ~400 sequential round
trips. Here big files move ``_PARALLEL_PARTS`` parts at a time over the
same connection (MTProto multiplexes requests), which turns a latency-
bound transfer into a bandwidth-bound one — several times faster.

One client is created lazily per process (per warm serverless instance)
and reused. ``cryptg`` provides native AES; without it Telethon falls
back to pure-Python crypto, which is far too slow for 200 MB files.
"""

from __future__ import annotations

import asyncio
import logging
import math
from pathlib import Path

from config.constants import get_bot_token, get_mtproto_credentials

logger = logging.getLogger(__name__)

# Telegram's maximum part size, for both directions.
_PART_SIZE = 512 * 1024
# Parts in flight at once. Higher stops helping on one connection and
# invites FLOOD_WAITs.
_PARALLEL_PARTS = 8
# Telegram requires "big file" uploads (SaveBigFilePart) above 10 MB;
# below that a sequential transfer is already quick.
_BIG_FILE_BYTES = 10 * 1024 * 1024
_PART_RETRIES = 3


class MTProtoError(RuntimeError):
    """Raised when MTProto is unavailable or a transfer fails."""


_client = None
_client_lock = asyncio.Lock()


def is_configured() -> bool:
    """Whether MTProto credentials are present in the environment."""
    return get_mtproto_credentials() is not None


async def _get_client():
    """Return a connected, bot-authorised Telethon client."""
    global _client
    credentials = get_mtproto_credentials()
    if credentials is None:
        raise MTProtoError("TELEGRAM_API_ID / TELEGRAM_API_HASH are not set")

    async with _client_lock:
        if _client is not None and _client.is_connected():
            return _client

        from telethon import TelegramClient
        from telethon.sessions import MemorySession

        api_id, api_hash = credentials
        client = TelegramClient(MemorySession(), api_id, api_hash)
        await client.start(bot_token=get_bot_token())
        _client = client
        return client


async def warm_up() -> None:
    """Connect and log in ahead of time (best effort).

    A fresh serverless invocation spends a second or two on the MTProto
    handshake; starting it alongside other work hides that delay.
    """
    try:
        await _get_client()
    except Exception as exc:  # noqa: BLE001 — the real call will report it
        logger.warning("MTProto warm-up failed: %s", exc)


async def download_message_media(chat_id: int, message_id: int, dest: Path) -> Path:
    """Download the media attached to ``message_id`` in ``chat_id``."""
    client = await _get_client()
    message = await client.get_messages(chat_id, ids=message_id)
    if message is None or message.media is None:
        raise MTProtoError(f"message {message_id} in {chat_id} has no media")

    size = message.file.size if message.file else 0
    if size and size > _BIG_FILE_BYTES:
        await _parallel_download(client, message.media, size, dest)
        return dest

    result = await client.download_media(message, file=str(dest))
    if result is None:
        raise MTProtoError(f"download of message {message_id} returned nothing")
    return Path(result)


async def _parallel_download(client, media, size: int, dest: Path) -> None:
    """Fetch ``media`` into ``dest`` as parallel contiguous part ranges.

    Each worker runs Telethon's public ``iter_download`` over its own
    range (it handles DC migration and file-reference refreshes), and
    writes at that range's offset of a preallocated file.
    """
    total_parts = math.ceil(size / _PART_SIZE)
    workers = min(_PARALLEL_PARTS, total_parts)
    per_worker = math.ceil(total_parts / workers)

    with dest.open("wb") as out:
        out.truncate(size)

        async def fetch(first_part: int) -> None:
            count = min(per_worker, total_parts - first_part)
            offset = first_part * _PART_SIZE
            async for chunk in client.iter_download(
                media,
                offset=offset,
                limit=count,
                request_size=_PART_SIZE,
                file_size=size,
            ):
                # No await between seek and write, so workers never interleave.
                out.seek(offset)
                out.write(chunk)
                offset += len(chunk)

        await asyncio.gather(*(fetch(first) for first in range(0, total_parts, per_worker)))

    if dest.stat().st_size != size:
        raise MTProtoError(f"downloaded {dest.stat().st_size} of {size} bytes")


async def _parallel_upload(client, path: Path):
    """Upload ``path`` as a big file, ``_PARALLEL_PARTS`` parts at a time."""
    from telethon.helpers import generate_random_long
    from telethon.tl.functions.upload import SaveBigFilePartRequest
    from telethon.tl.types import InputFileBig

    size = path.stat().st_size
    total_parts = math.ceil(size / _PART_SIZE)
    file_id = generate_random_long()

    with path.open("rb") as src:

        async def send_parts(first: int) -> None:
            for index in range(first, total_parts, _PARALLEL_PARTS):
                src.seek(index * _PART_SIZE)
                data = src.read(_PART_SIZE)
                for attempt in range(1, _PART_RETRIES + 1):
                    try:
                        ok = await client(SaveBigFilePartRequest(file_id, index, total_parts, data))
                        if ok:
                            break
                        raise MTProtoError(f"part {index} rejected")
                    except Exception:
                        if attempt == _PART_RETRIES:
                            raise
                        await asyncio.sleep(attempt)

        workers = min(_PARALLEL_PARTS, total_parts)
        await asyncio.gather(*(send_parts(first) for first in range(workers)))

    return InputFileBig(file_id, total_parts, path.name)


async def send_video(
    chat_id: int,
    path: Path,
    *,
    caption: str,
    reply_to: int | None,
    duration: int,
    width: int,
    height: int,
) -> int:
    """Upload ``path`` to ``chat_id`` as a streamable video; return its message id."""
    from telethon.tl.types import DocumentAttributeVideo

    # Without known dimensions let Telethon infer them rather than
    # declaring a 0×0 video.
    attributes = None
    if width and height:
        attributes = [
            DocumentAttributeVideo(duration=duration, w=width, h=height, supports_streaming=True)
        ]

    client = await _get_client()
    file = path
    if path.stat().st_size > _BIG_FILE_BYTES:
        file = await _parallel_upload(client, path)
    message = await client.send_file(
        chat_id,
        file,
        caption=caption,
        reply_to=reply_to,
        supports_streaming=True,
        attributes=attributes,
        mime_type="video/mp4",
        parse_mode=None,  # plain text: a YouTube title may hold * or _
    )
    return message.id


async def send_audio(
    chat_id: int, path: Path, *, caption: str, title: str, performer: str, duration: int
) -> int:
    """Upload ``path`` to ``chat_id`` as an audio track; return its message id."""
    from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeFilename

    client = await _get_client()
    file = path
    if path.stat().st_size > _BIG_FILE_BYTES:
        file = await _parallel_upload(client, path)
    message = await client.send_file(
        chat_id,
        file,
        caption=caption,
        attributes=[
            DocumentAttributeAudio(duration=duration, title=title, performer=performer),
            DocumentAttributeFilename(path.name),
        ],
        mime_type="audio/mp4",
        parse_mode=None,  # the caption is plain text, as the Bot API sends it
    )
    return message.id
