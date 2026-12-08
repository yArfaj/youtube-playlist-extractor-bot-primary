"""Telegram handlers (python-telegram-bot v21 async API).

Responsibilities, in flow order:

1. ``/start`` and ``/help`` reply with the welcome and help text.
2. Text messages are scanned for a YouTube playlist URL; if one is found
   the playlist is extracted and the user picks what they want
   (``k:…``): the links (sent at once for small lists, or a
   range-selection keyboard for large ones) or m4a audio files
   (``handlers.audio_handlers``).
3. Callback queries from the range buttons (``r:…`` for a range, ``a:…``
   for "all videos") drive subsequent sends.

The handlers are deliberately **stateless**: callback buttons carry the
playlist ID itself (not a pointer to in-memory session data), and a button
press re-reads the playlist through the service's TTL cache. This is what
allows the bot to run on serverless platforms such as Vercel, where each
update may be handled by a brand-new process.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable

from telegram import (
    CallbackQuery,
    Chat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from config.constants import (
    ALL_VIDEOS_OPTION_THRESHOLD,
    ENABLE_ALL_VIDEOS_OPTION,
    MAX_RANGES_PER_ROW,
    MESSAGE_DELAY_BATCH_SIZE,
    MESSAGE_DELAY_SECONDS,
    RANGE_SIZE,
    Messages,
)
from handlers.audio_handlers import build_convert_keyboard, start_audio_conversion
from handlers.callback_codec import (
    encode_indexed,
    encode_plain,
    fits_limit,
    indexed_pattern,
    parse_indexed,
    parse_plain,
    plain_pattern,
)
from handlers.merge_handlers import (
    handle_merge_text,
    merge_cancel_command,
    merge_command,
    merge_done_command,
)
from handlers.video_handlers import handle_unreplied_trim
from handlers.youtube_handlers import handle_youtube_link
from services.youtube_download import extract_video_id
from services.youtube_service import VideoInfo, youtube_service
from utils.helpers import sanitize_text_for_telegram, truncate_text

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Callback-data encoding (stateless, serverless-safe — see callback_codec)
# ---------------------------------------------------------------------------

# Callback-data prefixes (kept short to stay under Telegram's 64-byte cap).
_RANGE_PREFIX = "r"
_ALL_PREFIX = "a"
_CHOICE_PREFIX = "k"
# The choice buttons' index: what the user wants from the playlist.
_CHOICE_LINKS = 0
_CHOICE_AUDIO = 1

# Pattern strings exported for registration with CallbackQueryHandler.
RANGE_CALLBACK_PATTERN = indexed_pattern(_RANGE_PREFIX)
ALL_CALLBACK_PATTERN = plain_pattern(_ALL_PREFIX)
CHOICE_CALLBACK_PATTERN = indexed_pattern(_CHOICE_PREFIX)


def _keyboard_fits_callback_limit(playlist_id: str, num_chunks: int) -> bool:
    """Whether every range button for this playlist fits Telegram's cap.

    Regular playlist IDs are well under the limit; only exotic
    auto-generated IDs (e.g. long radio/mix lists) can overflow, in which
    case the caller falls back to sending everything directly.
    """
    longest = encode_indexed(_RANGE_PREFIX, max(num_chunks - 1, 0), playlist_id)
    return fits_limit(longest)


def _chunk_bounds(chunk_index: int, total: int) -> tuple[int, int]:
    """Return the ``(start, end)`` slice indices for a range chunk."""
    start_idx = chunk_index * RANGE_SIZE
    end_idx = min(start_idx + RANGE_SIZE, total)
    return start_idx, end_idx


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


def main_keyboard() -> ReplyKeyboardMarkup:
    """The buttons always shown under the message box (sent with /start, /help)."""
    return ReplyKeyboardMarkup(
        [
            [Messages.KEYBOARD_MERGE],
            [Messages.KEYBOARD_MERGE_RUN, Messages.KEYBOARD_MERGE_CANCEL],
            [Messages.KEYBOARD_HELP],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder=Messages.KEYBOARD_PLACEHOLDER,
    )


async def start_command(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/start``."""
    logger.info("User %s started the bot", update.effective_user.id)
    await update.message.reply_text(Messages.WELCOME_MSG, reply_markup=main_keyboard())


async def help_command(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/help``."""
    logger.info("User %s requested help", update.effective_user.id)
    await update.message.reply_text(
        Messages.HELP_MSG,
        parse_mode=ParseMode.HTML,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
        reply_markup=main_keyboard(),
    )


# Main-keyboard button text → the command it stands for.
_KEYBOARD_ACTIONS = {
    Messages.KEYBOARD_MERGE: merge_command,
    Messages.KEYBOARD_MERGE_RUN: merge_done_command,
    Messages.KEYBOARD_MERGE_CANCEL: merge_cancel_command,
    Messages.KEYBOARD_HELP: help_command,
}


# ---------------------------------------------------------------------------
# Message + callback handlers
# ---------------------------------------------------------------------------


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """React to any text message; extract a playlist URL if present."""
    message_text = update.message.text or ""
    action = _KEYBOARD_ACTIONS.get(message_text.strip())
    if action is not None:
        await action(update, context)
        return
    playlist_id = _find_playlist_id(message_text.split())

    if not playlist_id:
        # A single video link: download it and offer the video tools.
        video_id = extract_video_id(message_text)
        if video_id:
            await handle_youtube_link(update, context, video_id)
            return
        # "نفذ" / "إلغاء" for an open /merge.
        if await handle_merge_text(update, context):
            return
        # A bare "34:00 37:20" after a trim prompt (sent without the reply).
        if await handle_unreplied_trim(update, context):
            return
        await update.message.reply_text(Messages.FAILED_EXTRACT_PLAYLIST_ID)
        return

    user_id = update.effective_user.id
    logger.info("User %s requested playlist %s", user_id, playlist_id)

    status = await update.message.reply_text(Messages.EXTRACTING_VIDEOS)

    try:
        videos = await youtube_service.get_playlist_videos(playlist_id)
    except Exception as exc:  # noqa: BLE001 — yt-dlp raises many types
        logger.error("Playlist extraction failed for %s: %s", playlist_id, exc)
        await status.edit_text(Messages.FAILED_EXTRACT_VIDEOS_PRIVATE_EMPTY)
        return

    if not videos:
        await status.edit_text(Messages.FAILED_EXTRACT_VIDEOS_PRIVATE_EMPTY)
        return

    total = len(videos)
    keyboard = _choice_keyboard(playlist_id)
    if keyboard is None:
        # An exotic ID too long for buttons: the links, as before.
        await _deliver_links(status.edit_text, update.effective_chat, videos, playlist_id)
        return
    # Ask once: the links, or the whole list as audio files.
    await status.edit_text(Messages.PLAYLIST_CHOICE_PROMPT.format(total), reply_markup=keyboard)


async def handle_choice_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the links / audio choice shown under a new playlist link."""
    query = update.callback_query
    await query.answer()

    parsed = parse_indexed(query.data, _CHOICE_PREFIX)
    if parsed is None:
        logger.error("Invalid choice callback data: %r", query.data)
        return
    playlist_id, choice = parsed

    videos = await _reload_playlist(query, playlist_id)
    if videos is None:
        return
    total = len(videos)

    if choice == _CHOICE_AUDIO:
        await start_audio_conversion(
            update, context, playlist_id, 0, chosen_text=Messages.CHOSEN_AUDIO.format(total)
        )
        return

    # The choice stays readable above what follows; the buttons go.
    await query.edit_message_text(Messages.CHOSEN_LINKS.format(total))
    await _deliver_links(
        update.effective_chat.send_message, update.effective_chat, videos, playlist_id
    )


def _choice_keyboard(playlist_id: str) -> InlineKeyboardMarkup | None:
    """The two buttons: links or audio (``None`` if the ID can't fit)."""
    links = encode_indexed(_CHOICE_PREFIX, _CHOICE_LINKS, playlist_id)
    audio = encode_indexed(_CHOICE_PREFIX, _CHOICE_AUDIO, playlist_id)
    if not fits_limit(audio):
        return None
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(Messages.CHOICE_LINKS_BUTTON, callback_data=links)],
            [InlineKeyboardButton(Messages.CHOICE_AUDIO_BUTTON, callback_data=audio)],
        ]
    )


async def _deliver_links(say, chat: Chat, videos: list[VideoInfo], playlist_id: str) -> None:
    """Send the links: all at once for small lists, else the range keyboard.

    ``say`` posts the status line (edit the status message, or send anew).
    """
    total = len(videos)
    num_chunks = (total + RANGE_SIZE - 1) // RANGE_SIZE  # ceil div
    if total > RANGE_SIZE and _keyboard_fits_callback_limit(playlist_id, num_chunks):
        # Large playlist — let the user pick a chunk.
        await say(
            Messages.RANGE_SELECTION_PROMPT.format(total),
            reply_markup=InlineKeyboardMarkup(_build_range_keyboard(playlist_id, total)),
        )
    else:
        # Small playlist (or an exotic ID too long for buttons) — send
        # everything right away.
        await say(Messages.FOUND_VIDEOS_SENDING.format(total))
        await _send_video_range(chat, videos, 0, total, playlist_id)


async def handle_range_callback(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle a "send videos in range X-Y" button press."""
    query = update.callback_query
    await query.answer()

    parsed = parse_indexed(query.data, _RANGE_PREFIX)
    if parsed is None:
        logger.error("Invalid range callback data: %r", query.data)
        return
    playlist_id, chunk_index = parsed

    videos = await _reload_playlist(query, playlist_id)
    if videos is None:
        return

    total = len(videos)
    start_idx, end_idx = _chunk_bounds(chunk_index, total)
    if start_idx >= end_idx:
        # Stale button beyond the playlist's current size.
        await query.edit_message_text(Messages.PLAYLIST_DATA_NOT_FOUND)
        return

    await query.edit_message_text(
        Messages.SENDING_RANGE_VIDEOS.format(start_idx + 1, end_idx, total)
    )
    await _send_video_range(update.effective_chat, videos, start_idx, end_idx, playlist_id)

    # Resurface the keyboard so the user can immediately jump to the next
    # chunk without resending the playlist URL.
    if total > RANGE_SIZE:
        await update.effective_chat.send_message(Messages.NEXT_RANGE_PROMPT)
        await _send_range_selection_keyboard(update.effective_chat, playlist_id, total)


async def handle_all_callback(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the "send all videos" shortcut button press."""
    query = update.callback_query
    await query.answer()

    playlist_id = parse_plain(query.data, _ALL_PREFIX)
    if playlist_id is None:
        logger.error("Invalid all-videos callback data: %r", query.data)
        return

    videos = await _reload_playlist(query, playlist_id)
    if videos is None:
        return

    total = len(videos)
    await query.edit_message_text(Messages.SENDING_RANGE_VIDEOS.format(1, total, total))
    await _send_video_range(update.effective_chat, videos, 0, total, playlist_id)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Application-wide error handler.

    Logs the exception with a full traceback and best-effort notifies the
    user; never raises.
    """
    logger.error("Bot error: %s", context.error, exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(Messages.ERROR_OCCURRED_TRY_AGAIN)
        except Exception as notify_err:  # noqa: BLE001
            logger.error("Failed to notify user of error: %s", notify_err)


# ---------------------------------------------------------------------------
# Internal helpers — playlist reloading
# ---------------------------------------------------------------------------


async def _reload_playlist(query: CallbackQuery, playlist_id: str) -> list[VideoInfo] | None:
    """Re-read the playlist backing a button press.

    Served from the service's TTL cache when warm; otherwise re-extracted
    from YouTube. Because the playlist ID travels inside the button's
    callback_data, this works even when the press is handled by a
    different process than the original message (serverless platforms).
    Notifies the user and returns ``None`` when nothing comes back.
    """
    try:
        videos = await youtube_service.get_playlist_videos(playlist_id)
    except Exception as exc:  # noqa: BLE001 — yt-dlp raises many types
        logger.error("Playlist reload failed for %s: %s", playlist_id, exc)
        videos = []

    if not videos:
        await query.edit_message_text(Messages.PLAYLIST_DATA_NOT_FOUND)
        return None
    return videos


# ---------------------------------------------------------------------------
# Internal helpers — message sending
# ---------------------------------------------------------------------------


async def _send_video_range(
    chat: Chat,
    videos: list[VideoInfo],
    start_idx: int,
    end_idx: int,
    playlist_id: str,
) -> None:
    """Send ``videos[start_idx:end_idx]`` one Telegram message per video.

    Bounded to in-list indices, with light rate limiting to stay below
    Telegram's flood thresholds, and a fallback to a minimal "video N: URL"
    message if the formatted one is rejected. The completion message
    offers the "convert whole playlist to audio" button, which is why
    ``playlist_id`` is threaded through.
    """
    total = len(videos)
    start_idx = max(0, start_idx)
    end_idx = min(end_idx, total)
    if start_idx >= end_idx:
        return

    sent = 0
    started_at = time.time()
    for offset, video in enumerate(videos[start_idx:end_idx]):
        display_idx = start_idx + offset + 1  # 1-based for users
        if not video.url:
            continue

        if await _send_video_message(chat, video, display_idx, total):
            sent += 1

        # After every Nth successful send, pause to respect Telegram's
        # rate limits. The pause grows slightly for long batches.
        if sent and sent % MESSAGE_DELAY_BATCH_SIZE == 0:
            await asyncio.sleep(MESSAGE_DELAY_SECONDS * (1.5 if sent > 10 else 1.0))

    duration = time.time() - started_at
    logger.info(
        "Sent %d/%d videos for range %d-%d (%.2fs)",
        sent,
        end_idx - start_idx,
        start_idx + 1,
        end_idx,
        duration,
    )

    try:
        # Completion message doubles as the entry point to the audio flow;
        # the keyboard is None only for exotic over-long playlist IDs.
        await chat.send_message(
            Messages.ALL_VIDEOS_SENT.format(sent),
            reply_markup=build_convert_keyboard(playlist_id),
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to send completion message: %s", exc)


async def _send_video_message(chat: Chat, video: VideoInfo, idx: int, total: int) -> bool:
    """Send one video; on failure retry with a minimal fallback message."""
    safe_title = truncate_text(sanitize_text_for_telegram(video.title), 200)
    safe_channel = truncate_text(sanitize_text_for_telegram(video.channel), 100)
    body = f"🎥 {idx}/{total}: {safe_title}\n👤 Channel: {safe_channel}\n\n🔗 {video.url}"

    try:
        await chat.send_message(body, disable_web_page_preview=False)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to send video %d: %s", idx, exc)

    # Fallback — strip everything but the URL so a single misbehaving
    # title can't drop the whole video.
    try:
        await chat.send_message(f"🎥 Video {idx}: {video.url}", disable_web_page_preview=False)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("Fallback send for video %d also failed: %s", idx, exc)
        return False


async def _send_range_selection_keyboard(chat: Chat, playlist_id: str, total_videos: int) -> None:
    """Send the inline keyboard listing every available range."""
    keyboard = _build_range_keyboard(playlist_id, total_videos)
    try:
        await chat.send_message(
            Messages.RANGE_SELECTION_PROMPT.format(total_videos),
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to send range selection keyboard: %s", exc)


def _build_range_keyboard(playlist_id: str, total_videos: int) -> list[list[InlineKeyboardButton]]:
    """Build the 2D list of range buttons (plus optional "all" button)."""
    num_ranges = (total_videos + RANGE_SIZE - 1) // RANGE_SIZE  # ceil div

    keyboard: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for i in range(num_ranges):
        start_disp = i * RANGE_SIZE + 1
        end_disp = min((i + 1) * RANGE_SIZE, total_videos)
        row.append(
            InlineKeyboardButton(
                Messages.RANGE_BUTTON_TEMPLATE.format(start_disp, end_disp),
                callback_data=encode_indexed(_RANGE_PREFIX, i, playlist_id),
            )
        )
        if len(row) >= MAX_RANGES_PER_ROW or i == num_ranges - 1:
            keyboard.append(row)
            row = []

    if ENABLE_ALL_VIDEOS_OPTION and total_videos <= ALL_VIDEOS_OPTION_THRESHOLD:
        keyboard.append(
            [
                InlineKeyboardButton(
                    Messages.ALL_VIDEOS_BUTTON,
                    callback_data=encode_plain(_ALL_PREFIX, playlist_id),
                )
            ]
        )
    return keyboard


# ---------------------------------------------------------------------------
# Internal helpers — parsing
# ---------------------------------------------------------------------------


def _find_playlist_id(words: Iterable[str]) -> str | None:
    """Return the first playlist ID found in any of the given words."""
    for word in words:
        playlist_id = youtube_service.extract_playlist_id(word)
        if playlist_id:
            return playlist_id
    return None
