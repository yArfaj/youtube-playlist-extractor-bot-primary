"""Playlist → m4a audio conversion flow (per-user cookies, serverless-chained).

Entry point is the "convert to audio" button that
``handlers.telegram_handlers`` attaches to the links-completion message.
Downloading and uploading dozens of tracks can never fit inside one
serverless invocation, so the work runs as a **chain**:

- Each invocation processes tracks sequentially until a time budget is
  spent, then fires the next invocation through ``utils.self_invoke``
  (handled by ``POST /api/convert`` in ``api/index.py``).
- Order is preserved because every link starts exactly where the
  previous one stopped, and each link processes strictly in-order.
- On long-running hosts (local polling) there is no time limit, so the
  same loop simply runs to completion as a background task.
- If a chain link cannot be fired, the user gets a "resume" button that
  restarts the chain from the exact track where it stopped.

YouTube requires a signed-in session for media downloads from cloud
IPs, so every download is authenticated with the **requesting user's
own cookies** (``services.cookie_store``): the chain refuses to start
until that user has uploaded a ``cookies.txt``, and their Telegram user
ID travels through the chain payload so each batch loads exactly — and
only — their cookie jar.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import tempfile
from enum import Enum, auto
from pathlib import Path
from time import monotonic

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, ContextTypes

from config.constants import (
    AUDIO_DOWNLOAD_TIMEOUT_SECONDS,
    AUDIO_MAX_CONSECUTIVE_FAILURES,
    AUDIO_SEND_DELAY_SECONDS,
    AUDIO_UPLOAD_TIMEOUT_SECONDS,
    Messages,
)
from handlers.callback_codec import encode_indexed, fits_limit, indexed_pattern, parse_indexed
from services import cookie_store
from services.audio_service import AudioDownloadError, audio_service
from services.youtube_service import VideoInfo, youtube_service
from utils.helpers import sanitize_text_for_telegram, truncate_text
from utils.self_invoke import can_self_invoke, fire_and_forget_json

logger = logging.getLogger(__name__)

# Callback prefix for both the initial convert button and resume buttons.
_CONVERT_PREFIX = "c"
CONVERT_CALLBACK_PATTERN = indexed_pattern(_CONVERT_PREFIX)

# Internal endpoint that runs one batch of the chain (see api/index.py).
CONVERT_ENDPOINT_PATH = "/api/convert"

# Marker YouTube uses when it rejects an unauthenticated / expired session.
_AUTH_ERROR_MARKER = "sign in to confirm"


class _Outcome(Enum):
    """Result of one track's download + upload attempt."""

    OK = auto()
    FAILED = auto()  # this track only; the chain moves on
    AUTH_REJECTED = auto()  # cookies expired/rejected; the chain must stop


# ---------------------------------------------------------------------------
# Keyboard builders (public: telegram_handlers attaches the first one)
# ---------------------------------------------------------------------------


def build_convert_keyboard(playlist_id: str) -> InlineKeyboardMarkup | None:
    """The "convert whole playlist to audio" button (index 0 = start)."""
    return _convert_keyboard(playlist_id, 0, Messages.CONVERT_TO_AUDIO_BUTTON)


def _resume_keyboard(playlist_id: str, start_index: int) -> InlineKeyboardMarkup | None:
    return _convert_keyboard(playlist_id, start_index, Messages.AUDIO_RESUME_BUTTON)


def _convert_keyboard(
    playlist_id: str, start_index: int, label: str
) -> InlineKeyboardMarkup | None:
    """Build a one-button keyboard, or ``None`` if the ID can't fit."""
    data = encode_indexed(_CONVERT_PREFIX, start_index, playlist_id)
    if not fits_limit(data):
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=data)]])


# ---------------------------------------------------------------------------
# Callback handler (button press → start / resume the chain)
# ---------------------------------------------------------------------------


async def handle_convert_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle a "convert to audio" or "resume" button press."""
    query = update.callback_query
    await query.answer()

    parsed = parse_indexed(query.data, _CONVERT_PREFIX)
    if parsed is None:
        logger.error("Invalid convert callback data: %r", query.data)
        return
    playlist_id, start_index = parsed

    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    # Gate on this user's cookies BEFORE consuming the button, so they
    # can upload a cookies.txt and simply tap the same button again.
    try:
        cookies = await cookie_store.load_cookies(user_id)
    except cookie_store.CookieStoreError as exc:
        logger.error("Cookie store unavailable for user %d: %s", user_id, exc)
        message = (
            Messages.ERROR_OCCURRED_TRY_AGAIN
            if cookie_store.is_configured()
            else Messages.COOKIES_UNAVAILABLE
        )
        await context.bot.send_message(chat_id, message)
        return
    if cookies is None:
        await context.bot.send_message(chat_id, Messages.COOKIES_REQUIRED)
        return

    # Remove the button so a double-tap can't start two parallel chains.
    with contextlib.suppress(Exception):
        await query.edit_message_reply_markup(reply_markup=None)

    logger.info(
        "User %d requested audio conversion of %s from index %d",
        user_id,
        playlist_id,
        start_index,
    )
    await _launch_chain(context.application, chat_id, user_id, playlist_id, start_index)


async def _launch_chain(
    application: Application, chat_id: int, user_id: int, playlist_id: str, start_index: int
) -> None:
    """Kick off batch processing in the right mode for this host."""
    if can_self_invoke():
        # Serverless: hand the work to a fresh invocation so the webhook
        # request (this one) can return immediately.
        fired = await fire_and_forget_json(
            CONVERT_ENDPOINT_PATH,
            _chain_payload(chat_id, user_id, playlist_id, start_index, sent=0),
        )
        if not fired:
            await _send_resume_prompt(application.bot, chat_id, playlist_id, start_index)
        return

    # Long-running host: no invocation limits, just process in the
    # background so the callback handler can return promptly.
    application.create_task(
        run_audio_batches(
            application.bot,
            chat_id,
            user_id,
            playlist_id,
            start_index,
            sent_so_far=0,
            time_budget=None,
        )
    )


# ---------------------------------------------------------------------------
# Batch runner (called by /api/convert on Vercel, or inline locally)
# ---------------------------------------------------------------------------


async def run_audio_batches(
    bot: Bot,
    chat_id: int,
    user_id: int,
    playlist_id: str,
    start_index: int,
    sent_so_far: int,
    *,
    time_budget: float | None,
) -> None:
    """Send playlist tracks as m4a files, starting at ``start_index``.

    Processes strictly in order, authenticating every download with
    ``user_id``'s own cookies. With a ``time_budget`` (serverless) it
    stops starting new tracks once the budget elapses and fires the next
    chain link; with ``None`` (long-running host) it runs to completion.
    """
    started_at = monotonic()

    cookies = await _load_cookies_or_notify(bot, chat_id, user_id, playlist_id, start_index)
    if cookies is None:
        return

    try:
        videos = await youtube_service.get_playlist_videos(playlist_id)
    except Exception as exc:  # noqa: BLE001 — yt-dlp raises many types
        logger.error("Audio chain: playlist reload failed for %s: %s", playlist_id, exc)
        videos = []
    if not videos:
        await _notify(bot, chat_id, Messages.PLAYLIST_DATA_NOT_FOUND)
        return

    total = len(videos)
    if start_index == 0 and sent_so_far == 0:
        await _notify(bot, chat_id, Messages.AUDIO_CONVERSION_STARTED.format(total))

    cookie_path = _materialise_cookies(user_id, cookies)
    sent = sent_so_far
    index = start_index
    consecutive_failures = 0

    try:
        while index < total:
            if time_budget is not None and monotonic() - started_at > time_budget:
                break  # Out of time — hand the rest to the next chain link.

            outcome = await _send_one_audio(
                bot, chat_id, videos[index], index + 1, total, str(cookie_path)
            )
            if outcome is _Outcome.AUTH_REJECTED:
                # The user's cookies no longer work; asking for a fresh
                # file beats burning through the rest of the playlist.
                keyboard = _resume_keyboard(playlist_id, index)
                await _notify(bot, chat_id, Messages.COOKIES_EXPIRED, reply_markup=keyboard)
                return

            if outcome is _Outcome.OK:
                sent += 1
                consecutive_failures = 0
            else:
                consecutive_failures += 1
            index += 1

            if consecutive_failures >= AUDIO_MAX_CONSECUTIVE_FAILURES:
                # Likely host-level throttling by YouTube; stop spamming
                # failure messages and let the user retry later.
                keyboard = _resume_keyboard(playlist_id, index)
                await _notify(bot, chat_id, Messages.AUDIO_ABORTED_FAILURES, reply_markup=keyboard)
                return

            await asyncio.sleep(AUDIO_SEND_DELAY_SECONDS)
    finally:
        await _write_back_cookies(user_id, cookie_path, cookies)

    if index < total:
        await _continue_chain(bot, chat_id, user_id, playlist_id, index, sent)
    else:
        await _notify(bot, chat_id, Messages.AUDIO_ALL_SENT.format(sent, total))


async def _continue_chain(
    bot: Bot, chat_id: int, user_id: int, playlist_id: str, next_index: int, sent: int
) -> None:
    """Fire the next chain link; fall back to a manual resume button."""
    if can_self_invoke():
        fired = await fire_and_forget_json(
            CONVERT_ENDPOINT_PATH,
            _chain_payload(chat_id, user_id, playlist_id, next_index, sent),
        )
        if fired:
            return
    await _send_resume_prompt(bot, chat_id, playlist_id, next_index)


def _chain_payload(chat_id: int, user_id: int, playlist_id: str, index: int, sent: int) -> dict:
    """JSON body understood by ``POST /api/convert`` (see api/index.py)."""
    return {
        "chat_id": chat_id,
        "user_id": user_id,
        "playlist_id": playlist_id,
        "index": index,
        "sent": sent,
    }


async def _send_resume_prompt(bot: Bot, chat_id: int, playlist_id: str, next_index: int) -> None:
    keyboard = _resume_keyboard(playlist_id, next_index)
    await _notify(
        bot, chat_id, Messages.AUDIO_RESUME_PROMPT.format(next_index + 1), reply_markup=keyboard
    )


# ---------------------------------------------------------------------------
# Per-user cookie plumbing
# ---------------------------------------------------------------------------


async def _load_cookies_or_notify(
    bot: Bot, chat_id: int, user_id: int, playlist_id: str, index: int
) -> str | None:
    """Fetch the user's cookies; message them (with resume) when missing."""
    try:
        cookies = await cookie_store.load_cookies(user_id)
    except cookie_store.CookieStoreError as exc:
        logger.error("Cookie store failed for user %d: %s", user_id, exc)
        await _notify(bot, chat_id, Messages.ERROR_OCCURRED_TRY_AGAIN)
        return None

    if cookies is None:
        keyboard = _resume_keyboard(playlist_id, index)
        await _notify(bot, chat_id, Messages.COOKIES_REQUIRED, reply_markup=keyboard)
        return None
    return cookies


def _materialise_cookies(user_id: int, cookies_text: str) -> Path:
    """Write the cookie jar where yt-dlp can read it (per-user filename)."""
    path = Path(tempfile.gettempdir()) / f"yt_cookies_{user_id}.txt"
    path.write_text(cookies_text, encoding="utf-8")
    return path


async def _write_back_cookies(user_id: int, cookie_path: Path, original_text: str) -> None:
    """Persist rotated cookies and drop the temp file (best-effort).

    yt-dlp saves refreshed cookie values back into the file after each
    download; storing them again materially extends how long the user's
    export keeps working.
    """
    try:
        current = cookie_path.read_text(encoding="utf-8")
        if current != original_text:
            await cookie_store.save_cookies(user_id, current)
    except Exception as exc:  # noqa: BLE001 — freshness is optional
        logger.warning("Cookie write-back failed for user %d: %s", user_id, exc)
    finally:
        with contextlib.suppress(OSError):
            cookie_path.unlink()


# ---------------------------------------------------------------------------
# Single-track download + upload
# ---------------------------------------------------------------------------


async def _send_one_audio(
    bot: Bot, chat_id: int, video: VideoInfo, idx: int, total: int, cookiefile: str
) -> _Outcome:
    """Download one track as m4a and upload it; notify the user on failure."""
    safe_title = truncate_text(sanitize_text_for_telegram(video.title), 100)
    safe_channel = truncate_text(sanitize_text_for_telegram(video.channel), 60)

    try:
        # One temp dir per track: the file is deleted right after upload,
        # keeping serverless /tmp usage to a single track at a time.
        with tempfile.TemporaryDirectory() as tmp_dir:
            audio = await asyncio.wait_for(
                audio_service.download_m4a(video.url, tmp_dir, cookiefile=cookiefile),
                timeout=AUDIO_DOWNLOAD_TIMEOUT_SECONDS,
            )
            with open(audio.path, "rb") as audio_stream:
                await bot.send_audio(
                    chat_id=chat_id,
                    audio=audio_stream,
                    filename=_audio_filename(safe_title, idx),
                    title=safe_title,
                    performer=safe_channel,
                    caption=f"🎧 {idx}/{total}",
                    connect_timeout=20,
                    read_timeout=60,
                    write_timeout=AUDIO_UPLOAD_TIMEOUT_SECONDS,
                )
        logger.info("Sent audio %d/%d (%d bytes)", idx, total, audio.size_bytes)
        return _Outcome.OK
    except AudioDownloadError as exc:
        if _AUTH_ERROR_MARKER in str(exc).lower():
            logger.error("Audio %d/%d rejected by YouTube auth: %s", idx, total, exc)
            return _Outcome.AUTH_REJECTED
        logger.error("Audio %d/%d failed: %s", idx, total, exc)
    except (TimeoutError, asyncio.TimeoutError) as exc:
        logger.error("Audio %d/%d timed out: %s", idx, total, exc)
    except Exception as exc:  # noqa: BLE001 — network/Telegram edge cases
        logger.error("Audio %d/%d failed unexpectedly: %s", idx, total, exc)

    await _notify(bot, chat_id, Messages.AUDIO_ITEM_FAILED.format(idx, safe_title, video.url))
    return _Outcome.FAILED


def _audio_filename(safe_title: str, idx: int) -> str:
    """Zero-padded, path-safe filename so saved files sort in order."""
    cleaned = safe_title.replace("/", "-").replace("\\", "-").strip() or "audio"
    return f"{idx:03d} - {truncate_text(cleaned, 60)}.m4a"


async def _notify(bot: Bot, chat_id: int, text: str, reply_markup=None) -> None:
    """Best-effort user notification; the chain never dies on a message."""
    try:
        await bot.send_message(chat_id, text, reply_markup=reply_markup)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to notify chat %d: %s", chat_id, exc)
