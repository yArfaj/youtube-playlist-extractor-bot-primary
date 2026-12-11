"""Run one long video job on several GitHub runners at once (see CLAUDE.md).

``.github/workflows/speed.yml`` runs these stages; the work directory
moves between runners as workflow artifacts:

1. ``prepare`` (one runner): download the video; a combined job (trim +
   speed and/or compress) cuts its part out first, losslessly, so only
   that part travels on and gets encoded. A trim, a job that fits
   one runner's time budget, or a compression that would not help is
   done right there, as before. Otherwise it saves the source and the
   chunk plan (``job.json``) and prints the chunk numbers.
2. ``encode`` (one runner per chunk, all at once): encode the picture of
   one chunk (``services.video_chunks.encode_chunk``).
3. ``audio`` (one runner, alongside 2): encode the whole sound once.
4. ``finish`` (one runner): join the chunks without re-encoding, add the
   sound, and send the result to the user.
5. ``fail`` (only when 2-4 failed): tell the user the job failed.

Stages 2 and 3 live in ``services.video_chunks`` (``run_encode_stage``,
``run_audio_stage``) and import no Telegram libraries, so their runners
install just ffmpeg's Python wrapper and start quickly.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from telegram import Bot, Chat, Message

from handlers.video_handlers import (
    VideoJob,
    download_source,
    edit_status,
    failure_text,
    process_video,
    remember_source,
    send_result,
    source_details,
)
from services import mtproto_service
from services.video_chunks import (
    AUDIO,
    CHUNK_BUDGET_SECONDS,
    JOB_FILE,
    OUTPUT,
    SOURCE,
    WORK,
    ChunkJob,
    chunk_count,
    chunk_path,
    join,
    layout_chunks,
    load_job_file,
    max_chunks,
    measure_fps,
    workload_seconds,
)
from services.video_speed_service import (
    compress_plan,
    compress_side,
    probe,
    smart_crf,
    speed_plan,
    video_speed_service,
)

logger = logging.getLogger(__name__)

# Compression presets to try, best picture first: the first one whose
# chunks fit the time budget (within MAX_CHUNKS runners) is used.
_COMPRESS_PRESETS = ("medium", "faster", "veryfast")


async def plan_chunks(job: VideoJob, src: Path) -> ChunkJob | None:
    """The chunk plan for ``job``, or ``None`` when one runner should do it.

    ``job`` carries no trim here (a combined job's part is already cut
    out, ``prepare``). The encode speed is timed on a sample of the real pipeline here (the
    same kind of machine as the chunk runners): decoding phone video
    (HEVC, 60 fps, HDR, 4K) can cost more than the encoding itself.
    """
    if job.is_trim or job.is_download_only:
        return None
    info = await probe(src)
    original = bool(job.original)
    if job.is_compress:
        maximum = job.is_max_compress
        share = job.share_bp / 10000
        smart = job.is_smart_compress
        squeeze = (maximum or share) and not original and not smart
        side = await compress_side(src, info, maximum, share, job.speed) if squeeze else 0
        # Smart: one quality (CRF) for every chunk, found once here.
        choice = await smart_crf(src, info, original, job.speed) if smart else None
        plans = [
            compress_plan(
                info,
                src,
                original,
                preset=preset,
                constant_rate=True,
                maximum=maximum,
                share=share,
                side=side,
                speed=job.speed,
                crf=choice.crf if choice else 0.0,
                kbps_hint=choice.kbps if choice else 0,
            )
            for preset in _COMPRESS_PRESETS
        ]
        if plans[0].copy_source:
            return None  # nothing to encode
    else:
        plans = [speed_plan(info, src, job.speed, original)]
    if max_chunks(plans[0], info) <= 1:
        return None  # too short to split
    for plan in plans:  # best picture first
        fps = await measure_fps(src, plan, info)
        count = chunk_count(plan, info, fps)
        per_chunk = workload_seconds(plan, info, fps) / count
        if per_chunk <= CHUNK_BUDGET_SECONDS:
            break
    else:
        logger.warning(
            "Job %s is over budget: %d chunks of ~%.0f s each", job.label, count, per_chunk
        )
    logger.info(
        "Job %s: %d chunk(s), preset %s, %.0f output fps, ~%.0f s per chunk",
        job.label,
        count,
        plan.preset,
        fps or 0,
        per_chunk,
    )
    if count <= 1:
        return None
    return ChunkJob(plan, await layout_chunks(src, plan, info, count))


async def prepare(bot: Bot, job: VideoJob, on_status=None) -> list[int]:
    """Stage 1: download; finish small jobs here; plan chunks for big ones.

    ``on_status`` receives the status message id as soon as it exists, so
    the workflow's ``fail`` job can still edit it if a later step of this
    runner (the artifact upload) fails.
    """
    use_mtproto = mtproto_service.is_configured()
    warm_up = asyncio.ensure_future(mtproto_service.warm_up()) if use_mtproto else None
    status = await bot.send_message(
        job.chat_id, job.text("DOWNLOADING"), reply_to_message_id=job.message_id
    )
    if on_status is not None:
        on_status(status.message_id)
    if warm_up is not None:
        await warm_up
    try:
        WORK.mkdir(parents=True, exist_ok=True)
        await download_source(bot, job, SOURCE, use_mtproto)
        await edit_status(status, job.text("PROCESSING"))
        source_size = SOURCE.stat().st_size
        work = job
        if job.has_trim and job.is_combo:
            # Cut first: seconds, lossless, and the rest only sees the part.
            cut = WORK / "cut.mp4"
            await video_speed_service.cut(SOURCE, cut, job.start, job.end)
            cut.replace(SOURCE)
            work = job.without_trim()
        chunked = await plan_chunks(work, SOURCE)
        if chunked is None:
            size = await process_video(work, SOURCE, OUTPUT)
            await send_result(bot, job, status, OUTPUT, source_size, size, use_mtproto)
            with contextlib.suppress(Exception):
                await status.delete()
            return []
        JOB_FILE.write_text(
            json.dumps(
                {
                    "job": asdict(job),
                    "chunks": chunked.to_dict(),
                    "status_message_id": status.message_id,
                    "source_size": source_size,
                    # The YouTube title/channel/streams, for the caption
                    # the ``finish`` runner writes (the job file is sealed).
                    "source": source_details(job.file_id),
                }
            ),
            encoding="utf-8",
        )
        return list(range(chunked.layout.count))
    except Exception as exc:
        logger.exception("Video job %s for message %d failed", job.label, job.message_id)
        await edit_status(status, failure_text(job, exc), html_mode=True)
        raise


def _status_message(bot: Bot, data: dict) -> Message:
    """The "processing…" message ``prepare`` sent, to edit or delete it."""
    chat = Chat(id=data["job"]["chat_id"], type=Chat.PRIVATE)
    message = Message(data["status_message_id"], datetime.now(timezone.utc), chat)
    message.set_bot(bot)
    return message


async def finish(bot: Bot) -> None:
    """Stage 4: join the chunks, add the sound and send the result."""
    data = load_job_file()
    job = VideoJob.from_mapping(data["job"])
    remember_source(job.file_id, data.get("source"))
    chunked = ChunkJob.from_dict(data["chunks"])
    status = _status_message(bot, data)
    try:
        chunks = [chunk_path(i) for i in range(chunked.layout.count)]
        missing = [chunk.name for chunk in chunks if not chunk.exists()]
        if missing:
            raise FileNotFoundError(f"missing chunks: {missing}")
        sound = AUDIO if chunked.layout.has_audio else None
        await join(chunks, sound, chunked, OUTPUT)
        size = OUTPUT.stat().st_size
        use_mtproto = mtproto_service.is_configured()
        await send_result(bot, job, status, OUTPUT, data["source_size"], size, use_mtproto)
    except Exception:
        logger.exception("Joining video job %s failed", job.label)
        await edit_status(status, job.text("FAILED"))
        raise
    with contextlib.suppress(Exception):
        await status.delete()


async def fail(bot: Bot, job: VideoJob, status_message_id: int | None = None) -> None:
    """Stage 5: an upload, a chunk, the sound or the join failed; tell the user."""
    if JOB_FILE.exists():
        status_message_id = load_job_file()["status_message_id"]
    if status_message_id:
        data = {"job": {"chat_id": job.chat_id}, "status_message_id": status_message_id}
        await edit_status(_status_message(bot, data), job.text("FAILED"))
    else:
        await bot.send_message(job.chat_id, job.text("FAILED"))
