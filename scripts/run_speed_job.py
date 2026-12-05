"""Run one stage of a video speed / trim / compress job on GitHub Actions.

Invoked by ``.github/workflows/speed.yml``, which the bot dispatches for
videos too large or too long for a Vercel function (``utils.github_dispatch``).
The job arrives sealed in the ``JOB`` env var (the workflow input,
``utils.job_seal``: the repository's run logs are public); credentials
come from the repository's Actions secrets.

Stages (see ``handlers.video_chunk_jobs``)::

    run_speed_job.py prepare        # download; small jobs finish here
    run_speed_job.py encode INDEX   # one chunk's picture (parallel runners)
    run_speed_job.py audio          # the sound, once
    run_speed_job.py finish         # join, add sound, send to the user
    run_speed_job.py fail           # tell the user a later stage failed

``prepare`` writes ``chunks=[0, 1, ...]`` (or ``[]`` when it already
finished the job) to ``$GITHUB_OUTPUT`` for the workflow's matrix.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.constants import LOGGING_FORMAT  # noqa: E402


def _write_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as output:
            output.write(f"{name}={value}\n")
    print(f"{name}={value}")


async def _with_bot(stage: str) -> None:
    from telegram import Bot

    from config.constants import get_bot_token
    from handlers import video_chunk_jobs
    from handlers.video_handlers import VideoJob
    from utils.job_seal import mask_in_logs, open_job

    job = VideoJob.from_mapping(open_job(os.environ["JOB"]))
    mask_in_logs(job.chat_id, job.file_id, *(job.youtube or ())[:1])
    async with Bot(get_bot_token()) as bot:
        mask_in_logs(bot.username)  # nothing in the public logs leads to the bot
        if stage == "prepare":
            chunks = await video_chunk_jobs.prepare(
                bot, job, on_status=lambda message_id: _write_output("status", str(message_id))
            )
            _write_output("chunks", json.dumps(chunks))
        elif stage == "finish":
            await video_chunk_jobs.finish(bot)
        else:
            status = os.environ.get("STATUS_MESSAGE_ID", "")
            await video_chunk_jobs.fail(bot, job, int(status) if status.isdigit() else None)


async def main(argv: list[str]) -> None:
    stage = argv[0] if argv else "prepare"
    if stage == "encode":
        # No Telegram libraries here: these runners install only ffmpeg.
        from services.video_chunks import run_encode_stage

        await run_encode_stage(int(argv[1]))
    elif stage == "audio":
        from services.video_chunks import run_audio_stage

        await run_audio_stage()
    elif stage in ("prepare", "finish", "fail"):
        await _with_bot(stage)
    else:
        raise SystemExit(f"unknown stage {stage!r}")


if __name__ == "__main__":
    logging.basicConfig(format=LOGGING_FORMAT, level=logging.INFO)
    asyncio.run(main(sys.argv[1:]))
