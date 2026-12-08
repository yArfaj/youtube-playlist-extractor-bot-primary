"""Playlist → m4a audio conversion flow.

Entry point is the "convert to audio" button that
``handlers.telegram_handlers`` attaches to the links-completion message.

Where the work runs:

- **Vercel with GitHub dispatch configured (the normal case):** YouTube
  bot-checks Vercel's addresses, so the whole playlist is handed to
  ``.github/workflows/audio.yml``. The runner downloads through a free
  Cloudflare WARP proxy with the newest yt-dlp and deno (the same ladder
  as video downloads), so the user needs no cookies.
- **Long-running host (local polling):** the same loop runs as a
  background task; the home connection usually needs no cookies either.
- **Vercel without dispatch (legacy):** a chain of serverless
  invocations, each processing tracks until a time budget is spent, then
  firing the next through ``utils.self_invoke`` (``POST /api/convert``).
  Downloads then need the requesting user's own cookies.

Tracks are always sent strictly in order. Without a time budget the next
few tracks download and re-encode while the current one uploads
(``AUDIO_PREFETCH_TRACKS``). Each track is YouTube's own AAC stream when
it fits the Bot API's 50 MB, else re-encoded once to the best bitrate
that fits (``services.audio_service``); tracks too long even for that go
over MTProto when the host has it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import tempfile
from enum import Enum, auto
from pathlib import Path
from time import monotonic

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, ContextTypes

from config.constants import (
    AUDIO_DOWNLOAD_TIMEOUT_SECONDS,
    AUDIO_LONG_TIMEOUT_SECONDS,
    AUDIO_MAX_CONSECUTIVE_FAILURES,
    AUDIO_PREFETCH_TRACKS,
    AUDIO_SEND_DELAY_SECONDS,
    AUDIO_UPLOAD_TIMEOUT_SECONDS,
    Messages,
)
from handlers.callback_codec import encode_indexed, fits_limit, indexed_pattern, parse_indexed
from services import cookie_store, mtproto_service
from services.audio_service import AudioDownloadError, AudioFile, audio_service
from services.youtube_service import VideoInfo, youtube_service
from utils import github_dispatch
from utils.helpers import sanitize_text_for_telegram, truncate_text
from utils.job_seal import mask_in_logs
from utils.self_invoke import can_self_invoke, fire_and_forget_json

logger = logging.getLogger(__name__)

# Callback prefix for both the initial convert button and resume buttons.
_CONVERT_PREFIX = "c"
CONVERT_CALLBACK_PATTERN = indexed_pattern(_CONVERT_PREFIX)

# Internal endpoint that runs one batch of the legacy chain (api/index.py).
CONVERT_ENDPOINT_PATH = "/api/convert"

# The GitHub Actions workflow that converts a whole playlist.
AUDIO_WORKFLOW = "audio.yml"

# Telegram's caption limit (characters).
_CAPTION_LIMIT = 1024

# Marker YouTube uses when it rejects an unauthenticated / expired session.
_AUTH_ERROR_MARKER = "sign in to confirm"


class _Outcome(Enum):
    """Result of one track's download + upload attempt."""

    OK = auto()
    FAILED = auto()  # this track only; the run moves on
    AUTH_REJECTED = auto()  # cookies expired/rejected; the run must stop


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


def _uses_github() -> bool:
    """Whether this host hands conversions to GitHub Actions."""
    return bool(os.environ.get("VERCEL")) and github_dispatch.is_configured()


def _needs_cookies() -> bool:
    """Only the legacy Vercel chain downloads from a bot-checked address."""
    return bool(os.environ.get("VERCEL")) and not github_dispatch.is_configured()


# ---------------------------------------------------------------------------
# Callback handler (button press → start / resume)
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
    await start_audio_conversion(update, context, playlist_id, start_index)


async def start_audio_conversion(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    playlist_id: str,
    start_index: int,
    *,
    chosen_text: str | None = None,
) -> None:
    """Start converting from ``start_index`` (the callback is already answered).

    The pressed message loses its buttons so a double-tap can't start two
    runs; with ``chosen_text`` its text is replaced too (the links / audio
    choice shown under a new playlist link).
    """
    query = update.callback_query
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    if _needs_cookies():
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

    # Remove the button so a double-tap can't start two parallel runs.
    with contextlib.suppress(Exception):
        if chosen_text:
            await query.edit_message_text(chosen_text)
        else:
            await query.edit_message_reply_markup(reply_markup=None)

    logger.info(
        "User %d requested audio conversion of %s from index %d",
        user_id,
        playlist_id,
        start_index,
    )
    await _launch(context.application, chat_id, user_id, playlist_id, start_index)


async def _launch(
    application: Application, chat_id: int, user_id: int, playlist_id: str, start_index: int
) -> None:
    """Kick off the conversion in the right mode for this host."""
    if _uses_github():
        job = {
            "chat_id": chat_id,
            "user_id": user_id,
            "playlist_id": playlist_id,
            "index": start_index,
        }
        if await github_dispatch.dispatch(job, workflow=AUDIO_WORKFLOW):
            await _notify(application.bot, chat_id, Messages.AUDIO_QUEUED)
        else:
            await _send_resume_prompt(application.bot, chat_id, playlist_id, start_index)
        return

    if can_self_invoke():
        # Legacy serverless chain: hand the work to a fresh invocation so
        # the webhook request (this one) can return immediately.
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
# Batch runner (GitHub Actions, /api/convert on Vercel, or inline locally)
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

    Processes strictly in order. With a ``time_budget`` (legacy
    serverless chain) it stops starting new tracks once the budget
    elapses and fires the next chain link, one track at a time; with
    ``None`` it runs to completion and prepares the next tracks while
    the current one uploads.
    """
    started_at = monotonic()
    require_cookies = time_budget is not None and _needs_cookies()

    cookies = await _load_cookies(bot, chat_id, user_id, playlist_id, start_index, require_cookies)
    if cookies is False:
        return

    try:
        videos = await youtube_service.get_playlist_videos(playlist_id)
    except Exception as exc:  # noqa: BLE001 — yt-dlp raises many types
        logger.error("Audio run: playlist reload failed for %s: %s", playlist_id, exc)
        videos = []
    if not videos:
        await _notify(bot, chat_id, Messages.PLAYLIST_DATA_NOT_FOUND)
        return

    # Public GitHub logs: nothing there may show what the user listens to.
    mask_in_logs(*(video.url for video in videos), *(_video_id(video.url) for video in videos))

    total = len(videos)
    if start_index == 0 and sent_so_far == 0:
        await _notify(bot, chat_id, Messages.AUDIO_CONVERSION_STARTED.format(total))

    use_mtproto = mtproto_service.is_configured()
    if use_mtproto:
        with contextlib.suppress(Exception):
            await mtproto_service.warm_up()
    prefetch = 1 if time_budget is not None else AUDIO_PREFETCH_TRACKS
    timeout = (
        AUDIO_DOWNLOAD_TIMEOUT_SECONDS if time_budget is not None else AUDIO_LONG_TIMEOUT_SECONDS
    )

    cookie_path = _materialise_cookies(user_id, cookies) if cookies else None
    work_root = Path(tempfile.mkdtemp(prefix="audio_"))
    pending: dict[int, asyncio.Task[AudioFile]] = {}
    sent = sent_so_far
    index = start_index
    consecutive_failures = 0

    def fill_window() -> None:
        for ahead in range(index, min(total, index + prefetch)):
            if ahead not in pending:
                pending[ahead] = asyncio.create_task(
                    _prepare_track(
                        videos[ahead], ahead, work_root, cookie_path, use_mtproto, timeout
                    )
                )

    try:
        while index < total:
            if time_budget is not None and monotonic() - started_at > time_budget:
                break  # Out of time — hand the rest to the next chain link.

            fill_window()
            outcome = await _send_one_audio(
                bot,
                chat_id,
                videos[index],
                index + 1,
                total,
                pending.pop(index),
                stop_on_auth=require_cookies,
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
                # Likely YouTube throttling the host; stop spamming failure
                # messages and let the user retry later from this track.
                keyboard = _resume_keyboard(playlist_id, index)
                await _notify(bot, chat_id, Messages.AUDIO_ABORTED_FAILURES, reply_markup=keyboard)
                return

            await asyncio.sleep(AUDIO_SEND_DELAY_SECONDS)
    finally:
        for task in pending.values():
            task.cancel()
        await asyncio.gather(*pending.values(), return_exceptions=True)
        shutil.rmtree(work_root, ignore_errors=True)
        if cookie_path is not None and cookies:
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


async def _load_cookies(
    bot: Bot, chat_id: int, user_id: int, playlist_id: str, index: int, required: bool
) -> str | None | bool:
    """The user's cookies, ``None`` if absent (and optional), ``False`` to stop.

    Optional cookies are only the download ladder's last rung, so any
    trouble reading them is logged and ignored.
    """
    if not required and not cookie_store.is_configured():
        return None
    try:
        cookies = await cookie_store.load_cookies(user_id)
    except cookie_store.CookieStoreError as exc:
        logger.error("Cookie store failed for user %d: %s", user_id, exc)
        if not required:
            return None
        await _notify(bot, chat_id, Messages.ERROR_OCCURRED_TRY_AGAIN)
        return False

    if cookies is None and required:
        keyboard = _resume_keyboard(playlist_id, index)
        await _notify(bot, chat_id, Messages.COOKIES_REQUIRED, reply_markup=keyboard)
        return False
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


async def _prepare_track(
    video: VideoInfo,
    position: int,
    work_root: Path,
    cookiefile: Path | None,
    use_mtproto: bool,
    timeout: float,
) -> AudioFile:
    """Download (and if needed re-encode) one track into its own folder."""
    track_dir = work_root / f"{position:04d}"
    track_dir.mkdir(parents=True, exist_ok=True)
    return await asyncio.wait_for(
        audio_service.download_m4a(
            video.url,
            str(track_dir),
            cookiefile=str(cookiefile) if cookiefile else None,
            allow_mtproto=use_mtproto,
        ),
        timeout=timeout,
    )


async def _send_one_audio(
    bot: Bot,
    chat_id: int,
    video: VideoInfo,
    idx: int,
    total: int,
    prepared: asyncio.Task[AudioFile],
    *,
    stop_on_auth: bool,
) -> _Outcome:
    """Upload one prepared track; notify the user on failure."""
    safe_title = truncate_text(sanitize_text_for_telegram(video.title), 100)
    # The title exactly as on YouTube, then the channel (plain text: no
    # parse mode, so nothing in a title is read as formatting).
    caption = f"{video.title.strip()}\n\n{video.channel.strip()}"[:_CAPTION_LIMIT]

    audio: AudioFile | None = None
    try:
        audio = await prepared
        # The filename Telegram shows: numbered so saved files sort in order.
        named = audio.path.with_name(_audio_filename(safe_title, idx))
        audio.path.replace(named)
        if audio.needs_mtproto:
            await mtproto_service.send_audio(
                chat_id,
                named,
                caption=caption,
                title=video.title,
                performer=video.channel,
                duration=audio.duration,
            )
        else:
            with open(named, "rb") as audio_stream:
                await bot.send_audio(
                    chat_id=chat_id,
                    audio=audio_stream,
                    filename=named.name,
                    title=video.title,
                    performer=video.channel,
                    duration=audio.duration or None,
                    caption=caption,
                    connect_timeout=20,
                    read_timeout=60,
                    write_timeout=AUDIO_UPLOAD_TIMEOUT_SECONDS,
                )
        logger.info(
            "Sent audio %d/%d (%d bytes, %s kbit/s%s)",
            idx,
            total,
            audio.size_bytes,
            audio.kbps or "original",
            ", MTProto" if audio.needs_mtproto else "",
        )
        return _Outcome.OK
    except AudioDownloadError as exc:
        if stop_on_auth and _AUTH_ERROR_MARKER in str(exc).lower():
            logger.error("Audio %d/%d rejected by YouTube auth: %s", idx, total, exc)
            return _Outcome.AUTH_REJECTED
        logger.error("Audio %d/%d failed: %s", idx, total, exc)
    except (TimeoutError, asyncio.TimeoutError) as exc:
        logger.error("Audio %d/%d timed out: %s", idx, total, exc)
    except Exception as exc:  # noqa: BLE001 — network/Telegram edge cases
        logger.error("Audio %d/%d failed unexpectedly: %s", idx, total, exc)
    finally:
        if audio is not None:
            shutil.rmtree(audio.path.parent, ignore_errors=True)

    await _notify(bot, chat_id, Messages.AUDIO_ITEM_FAILED.format(idx, safe_title, video.url))
    return _Outcome.FAILED


def _video_id(url: str) -> str:
    """The 11-character id at the end of a watch URL ("" when absent)."""
    _, _, tail = url.partition("v=")
    return tail[:11]


def _audio_filename(safe_title: str, idx: int) -> str:
    """Zero-padded, path-safe filename so saved files sort in order."""
    cleaned = safe_title.replace("/", "-").replace("\\", "-").strip() or "audio"
    return f"{idx:03d} - {truncate_text(cleaned, 60)}.m4a"


async def _notify(bot: Bot, chat_id: int, text: str, reply_markup=None) -> None:
    """Best-effort user notification; the run never dies on a message."""
    try:
        await bot.send_message(chat_id, text, reply_markup=reply_markup)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to notify chat %d: %s", chat_id, exc)
