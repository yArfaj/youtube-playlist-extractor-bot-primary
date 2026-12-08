"""Application factory shared by every entry point.

Both the long-running server (``main.py``) and the Vercel serverless
function (``api/index.py``) need an identically configured
``python-telegram-bot`` ``Application``. Building it here keeps handler
registration in exactly one place, so the two deployment styles can never
drift apart.
"""

from __future__ import annotations

import logging

from telegram import Bot, BotCommand
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from handlers.audio_handlers import CONVERT_CALLBACK_PATTERN, handle_convert_callback
from handlers.cookie_handlers import handle_cookie_document
from handlers.merge_handlers import (
    MERGE_CALLBACK_PATTERN,
    handle_merge_callback,
    handle_video,
    merge_cancel_command,
    merge_command,
    merge_done_command,
)
from handlers.telegram_handlers import (
    ALL_CALLBACK_PATTERN,
    CHOICE_CALLBACK_PATTERN,
    RANGE_CALLBACK_PATTERN,
    error_handler,
    handle_all_callback,
    handle_choice_callback,
    handle_message,
    handle_range_callback,
    help_command,
    start_command,
)
from handlers.video_handlers import (
    MENU_CALLBACK_PATTERN,
    SPEED_CALLBACK_PATTERN,
    TRIM_REPLY_FILTER,
    handle_menu_callback,
    handle_speed_callback,
    handle_trim_reply,
)

logger = logging.getLogger(__name__)

# The bot's command menu (the "/" button in Telegram), set on startup.
BOT_COMMANDS = (
    BotCommand("start", "بدء البوت والترحيب"),
    BotCommand("help", "دليل الاستخدام وكل الأوامر"),
    BotCommand("merge", "بدء دمج عدة مقاطع في مقطع واحد"),
    BotCommand("merge_done", "تنفيذ دمج المقاطع المرسلة"),
    BotCommand("merge_cancel", "إلغاء الدمج الحالي"),
)


async def register_commands(bot: Bot) -> None:
    """Publish ``BOT_COMMANDS`` as the bot's menu (best-effort, idempotent)."""
    try:
        if tuple(await bot.get_my_commands()) != BOT_COMMANDS:
            await bot.set_my_commands(BOT_COMMANDS)
            logger.info("Bot command menu updated")
    except Exception as exc:  # noqa: BLE001 — the menu is cosmetic; never block startup
        logger.warning("Could not register bot commands: %s", exc)


def build_application(token: str) -> Application:
    """Create the ``Application`` and register every handler exactly once."""
    application = ApplicationBuilder().token(token).build()

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("merge", merge_command))
    application.add_handler(CommandHandler("merge_done", merge_done_command))
    application.add_handler(CommandHandler("merge_cancel", merge_cancel_command))
    # Replies to a trim prompt ("34:00 37:20") must precede the text handler.
    application.add_handler(MessageHandler(TRIM_REPLY_FILTER, handle_trim_reply))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    # Any video (inline or sent as a file) → added to an open /merge, else
    # the speed / trim menu. Must precede the catch-all document handler.
    application.add_handler(MessageHandler(filters.VIDEO | filters.Document.VIDEO, handle_video))
    # cookies.txt uploads for the per-user audio-conversion authentication.
    application.add_handler(MessageHandler(filters.Document.ALL, handle_cookie_document))
    application.add_handler(
        CallbackQueryHandler(handle_range_callback, pattern=RANGE_CALLBACK_PATTERN)
    )
    application.add_handler(
        CallbackQueryHandler(handle_convert_callback, pattern=CONVERT_CALLBACK_PATTERN)
    )
    application.add_handler(
        CallbackQueryHandler(handle_speed_callback, pattern=SPEED_CALLBACK_PATTERN)
    )
    application.add_handler(
        CallbackQueryHandler(handle_menu_callback, pattern=MENU_CALLBACK_PATTERN)
    )
    application.add_handler(CallbackQueryHandler(handle_all_callback, pattern=ALL_CALLBACK_PATTERN))
    application.add_handler(
        CallbackQueryHandler(handle_choice_callback, pattern=CHOICE_CALLBACK_PATTERN)
    )
    application.add_handler(
        CallbackQueryHandler(handle_merge_callback, pattern=MERGE_CALLBACK_PATTERN)
    )
    application.add_error_handler(error_handler)
    return application
