"""A YouTube video link → one message: quality + operations, then one result.

The user sends one link (watch, youtu.be, shorts, live). The bot answers
it with the operations message every video gets, plus a quality row
(1080p / 720p / 480p / 360p). "▶️ ابدأ" starts **one** job that
downloads at that quality and then trims, speeds up and compresses as
picked, so only the finished video comes back (or the video itself
when nothing else was picked).

The link is the job's source: ``file_id`` = ``yt:<id>:<height>``
(``services.youtube_download``), so the whole video pipeline works on it
unchanged (``handlers.video_handlers``, ``handlers.video_chunk_jobs``).
YouTube refuses Vercel's addresses, so these jobs always run on GitHub
Actions (``speed.yml``), whose prepare runner downloads through a free
Cloudflare WARP proxy.
"""

from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import ContextTypes

from handlers.video_handlers import reply_youtube_menu

logger = logging.getLogger(__name__)


async def handle_youtube_link(update: Update, _: ContextTypes.DEFAULT_TYPE, video_id: str) -> None:
    """Answer a YouTube link with the quality + operations message."""
    logger.info("User %s sent YouTube video %s", update.effective_user.id, video_id)
    await reply_youtube_menu(update.message)
