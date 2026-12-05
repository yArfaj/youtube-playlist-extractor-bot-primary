"""Per-user YouTube cookie intake (document uploads).

A user sends their exported ``cookies.txt`` to the bot as a Telegram
document. The handler validates that it is a Netscape cookie export for
YouTube, stores it encrypted under *that user's* Telegram ID via
``services.cookie_store``, and best-effort deletes the user's message so
the credentials don't linger in the chat history.

The audio-conversion flow (``handlers.audio_handlers``) refuses to start
until the requesting user has cookies stored, and only ever downloads
with that same user's cookies — strict per-user isolation.
"""

from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import ContextTypes

from config.constants import MAX_COOKIE_FILE_BYTES, Messages
from services.cookie_store import (
    CookieStoreError,
    is_configured,
    looks_like_youtube_cookies,
    save_cookies,
)

logger = logging.getLogger(__name__)


async def handle_cookie_document(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    """Validate and store an uploaded cookies.txt for the sending user."""
    message = update.message
    user_id = update.effective_user.id
    document = message.document

    if not is_configured():
        logger.error("Cookie upload received but the cookie store is not configured")
        await message.reply_text(Messages.COOKIES_UNAVAILABLE)
        return

    # Cheap pre-checks before downloading anything from Telegram.
    if document.file_size and document.file_size > MAX_COOKIE_FILE_BYTES:
        await message.reply_text(Messages.COOKIES_INVALID)
        return

    try:
        tg_file = await document.get_file()
        raw = await tg_file.download_as_bytearray()
        text = bytes(raw).decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001 — Telegram download edge cases
        logger.error("Failed to fetch cookie document from user %d: %s", user_id, exc)
        await message.reply_text(Messages.ERROR_OCCURRED_TRY_AGAIN)
        return

    if not looks_like_youtube_cookies(text):
        await message.reply_text(Messages.COOKIES_INVALID)
        return

    try:
        await save_cookies(user_id, text)
    except CookieStoreError as exc:
        logger.error("Failed to store cookies for user %d: %s", user_id, exc)
        await message.reply_text(Messages.ERROR_OCCURRED_TRY_AGAIN)
        return

    # Remove the user's upload so credentials don't sit in the chat.
    # Bots may delete private-chat messages younger than 48h; if it
    # fails the user can delete it themselves.
    reply = Messages.COOKIES_SAVED
    try:
        await message.delete()
        reply = f"{reply}\n{Messages.COOKIES_MESSAGE_DELETED_NOTE}"
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not delete cookie message of user %d: %s", user_id, exc)

    await update.effective_chat.send_message(reply)
    logger.info("Cookies stored for user %d", user_id)
