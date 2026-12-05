"""Merge several videos into one (``/merge``), with a fade between clips.

Flow:

1. ``/merge`` opens a merge session for the chat (``services.merge_store``).
2. Every video sent while the session is open is added to it (in send
   order) instead of getting the speed / trim menu; each one is
   acknowledged with its position and the "merge now" / "cancel" buttons.
3. "✅ نفّذ الدمج", typing "نفذ", or ``/merge_done`` asks how to merge:
   🚗 car format with fades, 💎 original quality with fades, or 🔒
   lossless (joined bit for bit, no transition). Picking one closes the
   session and starts the job; "❌ إلغاء", typing "إلغاء", or
   ``/merge_cancel`` drops it.
4. The job (download every clip → one ffmpeg pass with crossfades →
   upload) runs off the webhook request exactly like the other video
   jobs: ``POST /api/merge`` on Vercel (or GitHub Actions'
   ``merge.yml`` when too heavy for a function), or a background task on
   long-running hosts.

The car format follows the car-screen rules in CLAUDE.md; see
``VideoSpeedService.merge`` for all three modes.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, ContextTypes

from config.constants import (
    BOT_API_MAX_UPLOAD_BYTES,
    MERGE_ENDPOINT_PATH,
    MERGE_MAX_CLIPS,
    MERGE_MIN_CLIPS,
    MTPROTO_MAX_FILE_BYTES,
    SERVERLESS_MAX_ENCODE_SECONDS,
    SERVERLESS_MAX_VIDEO_BYTES,
    VIDEO_TRANSFER_TIMEOUT_SECONDS,
    Messages,
)
from handlers.callback_codec import encode_plain, parse_plain, plain_pattern
from handlers.video_handlers import (
    _BYTES_PER_MB,
    _FHD_COST_FACTOR,
    _HD_SHORT_SIDE,
    _download,
    _edit,
    _fmt_time,
    _max_input_bytes,
    _upload,
    _video_info,
    handle_video_message,
)
from services import merge_store, mtproto_service
from services.merge_store import MergeItem
from services.video_speed_service import (
    MERGE_CAR,
    MERGE_LOSSLESS,
    MERGE_ORIGINAL,
    VideoSpeedError,
    probe,
    video_speed_service,
)
from utils import github_dispatch
from utils.self_invoke import can_self_invoke, fire_and_forget_json

logger = logging.getLogger(__name__)

_MERGE_PREFIX = "mg"
MERGE_CALLBACK_PATTERN = plain_pattern(_MERGE_PREFIX)
_RUN, _CANCEL = "r", "x"
# Mode buttons shown after "merge now" (callback payload → merge mode).
_MODES = {"c": MERGE_CAR, "o": MERGE_ORIGINAL, "l": MERGE_LOSSLESS}

_MERGE_WORKFLOW = "merge.yml"
# Rough encoder cost relative to the "superfast" speed/trim jobs: the car
# merge uses x264 "medium" (CRF 18), the original-quality one "slow".
_PRESET_COST = {MERGE_CAR: 3, MERGE_ORIGINAL: 5, MERGE_LOSSLESS: 5}
_HD_PIXELS = 1280 * 720
_UHD_PIXELS = 3840 * 2160

# Typed words that run / cancel the open merge (compared after normalising).
_RUN_WORDS = {"نفذ", "نفذ الدمج", "ادمج", "دمج", "ادمجهم", "تم", "done", "merge"}
_CANCEL_WORDS = {"الغاء", "الغاء الدمج", "الغ", "cancel"}
_DIACRITICS_RE = re.compile(r"[ً-ْـ]")  # tashkeel + tatweel
_PUNCT_RE = re.compile(r"[^\w\s]")


@dataclass(frozen=True)
class MergeJob:
    """One merge; also the /api/merge and merge.yml payload."""

    chat_id: int
    message_id: int  # the result replies to this message
    items: tuple[MergeItem, ...]
    mode: str = MERGE_CAR

    def to_payload(self) -> dict[str, Any]:
        return {
            "chat_id": self.chat_id,
            "message_id": self.message_id,
            "items": [asdict(item) for item in self.items],
            "mode": self.mode,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> MergeJob:
        """Build a job from JSON (``items`` may itself be a JSON string)."""
        raw_items = data["items"]
        if isinstance(raw_items, str):
            raw_items = json.loads(raw_items)
        items = tuple(
            MergeItem(
                message_id=int(item["message_id"]),
                file_id=str(item["file_id"]),
                size=int(item.get("size") or 0),
                duration=int(item.get("duration") or 0),
                width=int(item.get("width") or 0),
                height=int(item.get("height") or 0),
            )
            for item in raw_items
        )
        if len(items) < MERGE_MIN_CLIPS:
            raise ValueError("a merge needs at least two clips")
        mode = str(data.get("mode") or MERGE_CAR)
        if mode not in _MODES.values():
            raise ValueError(f"unknown merge mode {mode!r}")
        return cls(int(data["chat_id"]), int(data["message_id"]), items, mode)

    @property
    def total_size(self) -> int:
        return sum(item.size for item in self.items)

    @property
    def total_duration(self) -> int:
        return sum(item.duration for item in self.items)

    @property
    def encode_seconds(self) -> float:
        """Rough encoder workload in "720p superfast seconds".

        A lossless merge of same-size clips is a plain copy (no encoding);
        clips of different sizes cannot be copied, so it is costed as the
        original-quality re-encode it falls back to.
        """
        if self.mode == MERGE_LOSSLESS and len({(i.width, i.height) for i in self.items}) == 1:
            return 0
        if self.mode == MERGE_CAR:
            sides = [min(item.width, item.height) for item in self.items]
            hd_only = all(side and side <= _HD_SHORT_SIDE for side in sides)
            factor = 1 if hd_only else _FHD_COST_FACTOR
        else:
            pixels = max(item.width * item.height or _UHD_PIXELS for item in self.items)
            factor = max(1.0, pixels / _HD_PIXELS)
        return self.total_duration * factor * _PRESET_COST[self.mode]


def _keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    Messages.MERGE_RUN_BUTTON, callback_data=encode_plain(_MERGE_PREFIX, _RUN)
                ),
                InlineKeyboardButton(
                    Messages.MERGE_CANCEL_BUTTON, callback_data=encode_plain(_MERGE_PREFIX, _CANCEL)
                ),
            ]
        ]
    )


def _mode_keyboard() -> InlineKeyboardMarkup:
    rows = [
        (Messages.MERGE_MODE_CAR_BUTTON, "c"),
        (Messages.MERGE_MODE_ORIGINAL_BUTTON, "o"),
        (Messages.MERGE_MODE_LOSSLESS_BUTTON, "l"),
        (Messages.MERGE_CANCEL_BUTTON, _CANCEL),
    ]
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(text, callback_data=encode_plain(_MERGE_PREFIX, key))]
            for text, key in rows
        ]
    )


def _normalise(text: str) -> str:
    text = _DIACRITICS_RE.sub("", text or "")
    text = text.replace("إ", "ا").replace("أ", "ا").replace("آ", "ا")
    return " ".join(_PUNCT_RE.sub(" ", text).lower().split())


async def _active(chat_id: int) -> tuple[int, list[MergeItem]] | None:
    """The chat's open merge, or ``None`` (also when the store fails)."""
    try:
        return await merge_store.active(chat_id)
    except Exception as exc:  # noqa: BLE001 — never block normal video handling
        logger.error("Could not read merge session for %d: %s", chat_id, exc)
        return None


# ---------------------------------------------------------------------------
# Telegram handlers
# ---------------------------------------------------------------------------


async def merge_command(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    """``/merge``: open a new merge session (replacing any open one)."""
    chat_id = update.effective_chat.id
    session = await _active(chat_id)
    if session is not None:
        with contextlib.suppress(Exception):
            await merge_store.end(chat_id, session[0])
    await merge_store.start(chat_id, update.message.message_id)
    logger.info("Merge session %d opened in %d", update.message.message_id, chat_id)
    await update.message.reply_text(
        Messages.MERGE_STARTED.format(MERGE_MAX_CLIPS), reply_markup=_keyboard()
    )


async def merge_done_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/merge_done``: merge the collected clips now."""
    await _run_merge(context.application, update.effective_chat.id, update.message.message_id)


async def merge_cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/merge_cancel``: drop the open merge."""
    await _cancel_merge(context.bot, update.effective_chat.id)


async def handle_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Any video: add it to the open merge, else show the usual video menu."""
    message = update.message
    info = _video_info(message)
    if info is None:
        return
    chat_id = update.effective_chat.id
    session = await _active(chat_id)
    if session is None:
        await handle_video_message(update, context)
        return

    session_id, items = session
    limit = _max_input_bytes()
    if info.size > limit:
        await message.reply_text(
            Messages.SPEED_TOO_LARGE.format(info.size // _BYTES_PER_MB, limit // _BYTES_PER_MB),
            do_quote=True,
        )
        return
    if len(items) >= MERGE_MAX_CLIPS:
        await message.reply_text(
            Messages.MERGE_FULL.format(MERGE_MAX_CLIPS), reply_markup=_keyboard(), do_quote=True
        )
        return

    item = MergeItem(
        message_id=message.message_id,
        file_id=info.file_id,
        size=info.size,
        duration=info.duration,
        width=info.width,
        height=info.height,
    )
    try:
        count = await merge_store.add(chat_id, session_id, item)
    except Exception as exc:  # noqa: BLE001
        logger.error("Could not add clip %d to merge in %d: %s", item.message_id, chat_id, exc)
        await message.reply_text(Messages.ERROR_OCCURRED_TRY_AGAIN, do_quote=True)
        return
    await message.reply_text(
        Messages.MERGE_ADDED.format(count), reply_markup=_keyboard(), do_quote=True
    )


async def handle_merge_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The merge-now / cancel buttons."""
    query = update.callback_query
    choice = parse_plain(query.data, _MERGE_PREFIX)
    await query.answer()
    chat_id = update.effective_chat.id
    reply_to = query.message.message_id if query.message else 0
    if choice == _RUN:
        await _run_merge(context.application, chat_id, reply_to)
    elif choice in _MODES:
        # Drop the mode buttons so the same merge is not started twice.
        with contextlib.suppress(Exception):
            await query.edit_message_reply_markup(reply_markup=None)
        await _start_merge(context.application, chat_id, reply_to, _MODES[choice])
    elif choice == _CANCEL:
        await _cancel_merge(context.bot, chat_id)


async def handle_merge_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Typed "نفذ" / "إلغاء"; ``True`` if the text was a merge word."""
    word = _normalise(update.message.text)
    chat_id = update.effective_chat.id
    if word in _RUN_WORDS:
        await _run_merge(context.application, chat_id, update.message.message_id)
        return True
    if word in _CANCEL_WORDS:
        if await _active(chat_id) is None:
            return False
        await _cancel_merge(context.bot, chat_id)
        return True
    return False


async def _cancel_merge(bot: Bot, chat_id: int) -> None:
    session = await _active(chat_id)
    if session is None:
        await bot.send_message(chat_id, Messages.MERGE_NOT_ACTIVE)
        return
    await merge_store.end(chat_id, session[0])
    logger.info("Merge session %d cancelled in %d", session[0], chat_id)
    await bot.send_message(chat_id, Messages.MERGE_CANCELLED)


async def _run_merge(application: Application, chat_id: int, reply_to: int) -> None:
    """ "Merge now": check the collected clips, then ask how to merge."""
    if await _ready_job(application.bot, chat_id, reply_to, MERGE_CAR) is None:
        return
    session = await _active(chat_id)
    count = len(session[1]) if session else 0
    await application.bot.send_message(
        chat_id, Messages.MERGE_MODE_PROMPT.format(count), reply_markup=_mode_keyboard()
    )


async def _ready_job(bot: Bot, chat_id: int, reply_to: int, mode: str) -> MergeJob | None:
    """The open merge as a job, or ``None`` after telling the user why not."""
    session = await _active(chat_id)
    if session is None:
        await bot.send_message(chat_id, Messages.MERGE_NOT_ACTIVE)
        return None
    _, items = session
    if len(items) < MERGE_MIN_CLIPS:
        await bot.send_message(
            chat_id, Messages.MERGE_NEED_MORE.format(len(items)), reply_markup=_keyboard()
        )
        return None

    job = MergeJob(chat_id, reply_to or items[-1].message_id, tuple(items[:MERGE_MAX_CLIPS]), mode)
    limit = _max_input_bytes() if not os.environ.get("VERCEL") else _vercel_total_limit()
    if job.total_size > limit:
        await bot.send_message(
            chat_id,
            Messages.MERGE_TOO_LARGE.format(
                job.total_size // _BYTES_PER_MB, limit // _BYTES_PER_MB
            ),
        )
        return None
    return job


async def _start_merge(application: Application, chat_id: int, reply_to: int, mode: str) -> None:
    """Close the open merge and launch the job in ``mode``."""
    bot = application.bot
    session = await _active(chat_id)
    job = await _ready_job(bot, chat_id, reply_to, mode)
    if job is None or session is None:
        return
    session_id = session[0]

    # Close first, so a second press cannot start the same merge twice.
    await merge_store.end(chat_id, session_id)
    logger.info("Merge (%s) of %d clips started in %d", mode, len(job.items), chat_id)
    await bot.send_message(chat_id, Messages.MERGE_ANSWER_STARTED.format(len(job.items)))
    await _launch(application, job)


def _vercel_total_limit() -> int:
    """Largest total input a Vercel deployment can merge."""
    if github_dispatch.is_configured() and mtproto_service.is_configured():
        return MTPROTO_MAX_FILE_BYTES
    return SERVERLESS_MAX_VIDEO_BYTES


def _too_heavy_for_serverless(job: MergeJob) -> bool:
    # Visually lossless re-encodes can outgrow their sources; /tmp holds both.
    limit = SERVERLESS_MAX_VIDEO_BYTES if job.mode == MERGE_CAR else SERVERLESS_MAX_VIDEO_BYTES // 2
    if job.total_size > limit:
        return True
    if not github_dispatch.is_configured():
        return False  # no runner to hand it to; try anyway
    unknown = any(not item.duration for item in job.items)
    return unknown or job.encode_seconds > SERVERLESS_MAX_ENCODE_SECONDS


async def _launch(application: Application, job: MergeJob) -> None:
    """Run the merge in the right mode for this host."""
    bot = application.bot
    if os.environ.get("VERCEL") and _too_heavy_for_serverless(job):
        if github_dispatch.is_configured() and await github_dispatch.dispatch(
            job.to_payload(), workflow=_MERGE_WORKFLOW
        ):
            await bot.send_message(
                job.chat_id,
                Messages.MERGE_QUEUED.format(len(job.items)),
                reply_to_message_id=job.message_id,
            )
        else:
            await bot.send_message(job.chat_id, Messages.MERGE_FAILED)
        return

    if can_self_invoke():
        if not await fire_and_forget_json(MERGE_ENDPOINT_PATH, job.to_payload()):
            await bot.send_message(job.chat_id, Messages.MERGE_FAILED)
        return

    application.create_task(run_merge_job(bot, job))


# ---------------------------------------------------------------------------
# Job runner (/api/merge on Vercel, GitHub Actions, or a background task)
# ---------------------------------------------------------------------------


async def run_merge_job(bot: Bot, job: MergeJob) -> None:
    """Download every clip, merge them, and send the result back."""
    use_mtproto = mtproto_service.is_configured()
    warm_up = asyncio.ensure_future(mtproto_service.warm_up()) if use_mtproto else None
    total = len(job.items)
    status = await bot.send_message(
        job.chat_id,
        Messages.MERGE_DOWNLOADING.format(1, total),
        reply_to_message_id=job.message_id,
    )
    if warm_up is not None:
        await warm_up

    try:
        with tempfile.TemporaryDirectory(prefix="merge_") as tmp:
            sources = []
            for index, item in enumerate(job.items, start=1):
                if index > 1:
                    await _edit(status, Messages.MERGE_DOWNLOADING.format(index, total))
                path = Path(tmp) / f"clip_{index:03d}.mp4"
                await asyncio.wait_for(
                    _download(bot, job.chat_id, item.message_id, item.file_id, path, use_mtproto),
                    timeout=VIDEO_TRANSFER_TIMEOUT_SECONDS,
                )
                sources.append(path)

            await _edit(status, Messages.MERGE_PROCESSING.format(total))
            out = Path(tmp) / "merged.mp4"
            size, copied = await video_speed_service.merge(sources, out, job.mode)
            for path in sources:
                path.unlink(missing_ok=True)  # free /tmp space before uploading

            upload_limit = MTPROTO_MAX_FILE_BYTES if use_mtproto else BOT_API_MAX_UPLOAD_BYTES
            if size > upload_limit:
                raise VideoSpeedError(f"output too large to upload ({size} bytes)")

            info_duration = round((await probe(out)).duration or job.total_duration)
            caption = Messages.MERGE_DONE_CAPTION.format(total, _fmt_time(info_duration))
            caption = f"{caption}\n{_merge_tag(job.mode, copied)}"
            await _edit(status, Messages.MERGE_UPLOADING)
            await asyncio.wait_for(
                _upload(bot, job.chat_id, job.message_id, out, caption, use_mtproto),
                timeout=VIDEO_TRANSFER_TIMEOUT_SECONDS,
            )
    except Exception as exc:  # noqa: BLE001 — report any failure to the user
        logger.error("Merge of %d clips in %d failed: %s", total, job.chat_id, exc)
        await _edit(status, Messages.MERGE_FAILED)
        return

    with contextlib.suppress(Exception):
        await status.delete()


def _merge_tag(mode: str, copied: bool) -> str:
    """Caption line naming the quality the merge was made in."""
    if mode == MERGE_CAR:
        return Messages.MERGE_TAG_CAR
    if mode == MERGE_ORIGINAL:
        return Messages.MERGE_TAG_ORIGINAL
    return Messages.MERGE_TAG_LOSSLESS if copied else Messages.MERGE_TAG_LOSSLESS_FALLBACK
