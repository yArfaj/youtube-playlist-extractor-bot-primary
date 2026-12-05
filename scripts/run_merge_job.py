"""Run one video merge job on a GitHub Actions runner.

Invoked by ``.github/workflows/merge.yml``, which the bot dispatches for
merges too heavy for a Vercel function (see ``handlers.merge_handlers``).
The job arrives sealed in the ``JOB`` env var (the workflow input,
``utils.job_seal``: the repository's run logs are public);
credentials come from the repository's Actions secrets.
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
from handlers.merge_handlers import MergeJob, run_merge_job  # noqa: E402
from utils.job_seal import mask_in_logs, open_job  # noqa: E402


async def main() -> None:
    job = MergeJob.from_mapping(open_job(os.environ["JOB"]))
    mask_in_logs(job.chat_id, *(item.file_id for item in job.items))
    async with Bot(get_bot_token()) as bot:
        mask_in_logs(bot.username)  # nothing in the public logs leads to the bot
        await run_merge_job(bot, job)


if __name__ == "__main__":
    logging.basicConfig(format=LOGGING_FORMAT, level=logging.INFO)
    asyncio.run(main())
