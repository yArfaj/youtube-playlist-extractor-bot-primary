"""Convert one YouTube playlist to m4a files on a GitHub Actions runner.

Invoked by ``.github/workflows/audio.yml``, which the bot dispatches when
the "convert to audio" button is pressed (``handlers.audio_handlers``):
YouTube bot-checks Vercel's addresses, the runner downloads through WARP.
The job arrives sealed in the ``JOB`` env var (``utils.job_seal``: the
repository's run logs are public).
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from telegram import Bot  # noqa: E402

from config.constants import LOGGING_FORMAT, get_bot_token  # noqa: E402
from handlers.audio_handlers import run_audio_batches  # noqa: E402
from utils.job_seal import mask_in_logs, open_job  # noqa: E402


async def main() -> None:
    job = open_job(os.environ["JOB"])
    chat_id, user_id = int(job["chat_id"]), int(job["user_id"])
    playlist_id, index = str(job["playlist_id"]), int(job.get("index", 0))
    mask_in_logs(chat_id, user_id, playlist_id)
    async with Bot(get_bot_token()) as bot:
        mask_in_logs(bot.username)  # nothing in the public logs leads to the bot
        await run_audio_batches(
            bot, chat_id, user_id, playlist_id, index, sent_so_far=0, time_budget=None
        )


if __name__ == "__main__":
    logging.basicConfig(format=LOGGING_FORMAT, level=logging.INFO)
    # yt-dlp/httpx would otherwise log the tracks' URLs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main())
