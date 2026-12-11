"""Video tools: any video sent to the bot → menu → speed, trim or compress.

Flow:

1. The user sends (or forwards) a video. The bot replies to it with a
   menu: "speed" or "trim".
2. "Speed" swaps the menu for a keyboard of speeds
   (``config.constants.VIDEO_SPEED_OPTIONS``). A press carries only the
   speed (``v:<hundredths>``); the video is found statelessly through the
   keyboard message's ``reply_to_message`` — the user's original video.
3. "Trim" sends a ForceReply prompt asking for ``start end`` (e.g.
   ``34:00 37:20``). The prompt carries the video's details in a hidden
   link, so the user's reply alone is enough to start the job, statelessly.
4. "Compress" starts a job straight away (a fraction of the size).
   "Several at once" turns the menu into a builder (trim + speed +
   compress, any mix); its buttons carry the whole choice, and "start"
   launches one job that cuts first and then speeds up and compresses
   in a single encode (``process_video``), for one final result.
   The menu's top row picks the output quality for all of the above:
   "🚗 car" (exactly 30 fps, H.264 Main, ≤1080p — CLAUDE.md) or
   "💎 original" (the source's own resolution and frame rate; trims are
   copied without re-encoding). The choice travels in every button's
   callback data and in the trim prompt's hidden link, statelessly.
5. The job (download → ffmpeg → upload) runs off the webhook request:
   on Vercel it is handed to ``POST /api/speed`` through
   ``utils.self_invoke`` (or to GitHub Actions for videos over
   ``SERVERLESS_MAX_VIDEO_BYTES``); on long-running hosts it runs as a
   background task.

Transfers use MTProto (``services.mtproto_service``, up to 2 GB) when
``TELEGRAM_API_ID`` / ``TELEGRAM_API_HASH`` are configured, and the
plain Bot API (20 MB down / 50 MB up) otherwise.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import logging
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode

from telegram import (
    Bot,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    MessageEntity,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import Application, ContextTypes, filters

from config.constants import (
    BOT_API_MAX_DOWNLOAD_BYTES,
    BOT_API_MAX_UPLOAD_BYTES,
    MTPROTO_MAX_FILE_BYTES,
    SERVERLESS_MAX_ENCODE_SECONDS,
    SERVERLESS_MAX_VIDEO_BYTES,
    SPEED_ENDPOINT_PATH,
    VIDEO_SPEED_OPTIONS,
    VIDEO_SPEEDS_PER_ROW,
    VIDEO_TRANSFER_TIMEOUT_SECONDS,
    Messages,
)
from handlers.callback_codec import encode_plain, parse_plain, plain_pattern
from services import cookie_store, mtproto_service, youtube_download
from services.video_speed_service import (
    VideoProbe,
    VideoSpeedError,
    probe,
    video_speed_service,
)
from services.youtube_download import QUALITY_CHOICES, YouTubeDownloadError
from utils import github_dispatch
from utils.self_invoke import can_self_invoke, fire_and_forget_json

logger = logging.getLogger(__name__)

_SPEED_PREFIX = "v"
SPEED_CALLBACK_PATTERN = plain_pattern(_SPEED_PREFIX)
_MENU_PREFIX = "vm"
MENU_CALLBACK_PATTERN = plain_pattern(_MENU_PREFIX)
_MENU_SPEED, _MENU_TRIM, _MENU_COMPRESS, _MENU_BACK = "s", "t", "c", "b"
_MENU_COMPRESS_MAX = "x"
# Under a compressed result: compress the original again, smaller.
_MENU_AGAIN = "a"
# Each "compress again" aims at this share of the last result's size,
# encoded from the original (re-encoding the result would stack losses).
_AGAIN_STEP = 0.30
# VideoJob.compress: 1 = ~80% smaller, 2 = maximum (~90% smaller),
# 3 = smart (the smallest size whose picture still scores VMAF 90).
_COMPRESS_STRONG, _COMPRESS_MAXIMUM, _COMPRESS_SMART = 1, 2, 3
_COMPRESS_LEVELS = (_COMPRESS_STRONG, _COMPRESS_MAXIMUM, _COMPRESS_SMART)
# Picks the output quality on the menu ("m0" car, "m1" original).
_MENU_MODE = "m"
# Several operations at once: "k" + action + the whole choice (_Combo).
_MENU_COMBO = "k"
# Builder actions: show it, pick a speed, ask for the trim range, start.
_COMBO_SHOW, _COMBO_SPEEDS, _COMBO_TRIM, _COMBO_GO = "r", "v", "t", "g"
# Every menu / speed button ends with the quality: "0" car, "1" original.
# Buttons from before the choice existed carry none and mean car.
_CAR, _ORIGINAL = 0, 1

# Speeds travel as integer hundredths ("125" = ×1.25) to avoid float text.
_ALLOWED_HUNDREDTHS = {round(speed * 100) for speed in VIDEO_SPEED_OPTIONS}

# Hidden link in the trim prompt that carries the source video's details.
_TRIM_LINK = "https://t.me/?trim&"
# ...and in the "compress again" prompt under a compressed result: the
# original video's details plus the result's size ("r").
_AGAIN_LINK = "https://t.me/?again&"
# ...and in the builder's trim prompt: the video, the choice so far ("k")
# and the builder message to replace ("b").
_COMBO_LINK = "https://t.me/?combo&"
# ":" or "." (or the Arabic decimal mark) between parts; any digits, Arabic too.
_TIME_RE = re.compile(r"\d+(?:[:.٫]\d+){0,2}")

_BYTES_PER_MB = 1024 * 1024

# Outputs keep the source resolution up to 1080p; above 720p each second
# costs about this many times more encoder time than at 720p.
_FHD_COST_FACTOR = 2.25
_HD_SHORT_SIDE = 720
_HD_PIXELS = 1280 * 720
_UHD_PIXELS = 3840 * 2160
# Original-quality speed changes (x264 "veryfast", CRF 16) are roughly
# this many times slower than the "superfast" car-format encodes.
_ORIGINAL_PRESET_COST = 2
# Compression uses "medium" (both qualities): ~2.6x "superfast".
_COMPRESS_PRESET_COST = 2.6


@dataclass(frozen=True)
class VideoJob:
    """One video job; also the /api/speed and workflow payload.

    ``compress`` = 1 marks a compression (2: maximum, 3: smart; ``share_bp``, when
    set, is an explicit size target in 1/10000 of the source, for
    "compress again"); ``end > 0`` a trim of ``start``–``end`` seconds;
    ``hundredths`` a speed change to ``hundredths`` / 100. A job may hold
    several of them at once (``is_combo``): they then run in the fastest
    order, the cut first (``process_video``).
    """

    chat_id: int
    message_id: int  # the user's original video message
    file_id: str
    duration: int
    width: int
    height: int
    hundredths: int = 0
    start: int = 0
    end: int = 0
    compress: int = 0
    original: int = 0  # 1 = keep the source's quality (not the car format)
    share_bp: int = 0  # "compress again": target size, 1/10000 of the source

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> VideoJob:
        """Build a job from JSON / workflow inputs (all values may be strings)."""
        values = {}
        for field in fields(cls):
            if field.name in data and data[field.name] not in (None, ""):
                raw = data[field.name]
                values[field.name] = str(raw) if field.name == "file_id" else int(raw)
        return cls(**values)

    @property
    def has_trim(self) -> bool:
        return self.end > 0

    @property
    def youtube(self) -> tuple[str, int] | None:
        """``(video_id, max height)`` when the source is a YouTube link."""
        return youtube_download.parse_source(self.file_id)

    @property
    def is_download_only(self) -> bool:
        """A YouTube link with no operation: the video itself is the result."""
        return bool(self.youtube) and not (self.has_trim or self.has_speed or self.is_compress)

    @property
    def has_speed(self) -> bool:
        return self.hundredths > 0

    @property
    def is_combo(self) -> bool:
        """Two or three of trim, speed and compress in one job."""
        return self.has_trim + self.has_speed + self.is_compress >= 2

    @property
    def is_compress(self) -> bool:
        return bool(self.compress)

    @property
    def is_max_compress(self) -> bool:
        return self.compress == _COMPRESS_MAXIMUM

    @property
    def is_smart_compress(self) -> bool:
        return self.compress == _COMPRESS_SMART

    @property
    def is_trim(self) -> bool:
        """A trim and nothing else."""
        return self.has_trim and not self.is_combo

    @property
    def speed(self) -> float:
        return self.hundredths / 100 if self.hundredths else 1.0

    def without_trim(self) -> VideoJob:
        """The rest of a combined job, once its part has been cut out."""
        return replace(self, start=0, end=0)

    @property
    def range_label(self) -> str:
        return f"{_fmt_time(self.start)}–{_fmt_end(self.end)}"

    @property
    def label(self) -> str:
        if self.is_combo:
            return _combo_label(self.start, self.end, self.hundredths, self.compress)
        if self.is_compress:
            return ""
        if self.is_trim:
            return self.range_label
        return f"{self.speed:g}"

    @property
    def output_duration(self) -> int:
        span = self.duration
        if self.has_trim:
            span = self.end - self.start
            if self.duration:
                span = min(span, self.duration - self.start)
        return round(span / self.speed)

    def text(self, name: str) -> str:
        """The SPEED_* / TRIM_* / COMPRESS_* / COMBO_* / YOUTUBE_* message ``name``."""
        if self.is_download_only:
            return getattr(Messages, "YOUTUBE_" + name).format(self.youtube[1])
        if self.is_combo:
            return getattr(Messages, "COMBO_" + name).format(self.label)
        prefix = "COMPRESS_" if self.is_compress else "TRIM_" if self.is_trim else "SPEED_"
        template = getattr(Messages, prefix + name)
        # Compression messages have no label to fill in.
        return template if self.is_compress else template.format(self.label)

    @property
    def encode_seconds(self) -> float:
        """Rough encoder workload, in "720p seconds" (see serverless routing).

        Unknown dimensions (videos sent as files) count as 1080p in the
        car format and 4K at original quality. Original-quality trims copy
        the streams (no encoding); original-quality speed changes use the
        slower, visually lossless settings at full resolution.
        """
        if self.original:
            if self.is_trim:
                return 0
            pixels = self.width * self.height or _UHD_PIXELS
            cost = _COMPRESS_PRESET_COST if self.is_compress else _ORIGINAL_PRESET_COST
            return self.output_duration * max(1.0, pixels / _HD_PIXELS) * cost
        cost = _COMPRESS_PRESET_COST if self.is_compress else 1
        short_side = min(self.width, self.height)
        if short_side and short_side <= _HD_SHORT_SIDE:
            return self.output_duration * cost
        return self.output_duration * _FHD_COST_FACTOR * cost

    @property
    def quality_tag(self) -> str:
        return Messages.QUALITY_TAG_ORIGINAL if self.original else Messages.QUALITY_TAG_CAR


def _fmt_time(seconds: int) -> str:
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _fmt_end(seconds: int) -> str:
    """A trim's end; "to the end" when the video's length was unknown."""
    return Messages.TRIM_TO_END if seconds >= OPEN_END else _fmt_time(seconds)


def _combo_label(start: int, end: int, hundredths: int, compress: int) -> str:
    """The chosen operations in the order they run, e.g. "✂️ 30:00–… + ⚡ ×1.2"."""
    parts = []
    if end:
        parts.append(f"✂️ {_fmt_time(start)}–{_fmt_end(end)}")
    if hundredths:
        parts.append(f"⚡ ×{hundredths / 100:g}")
    if compress:
        labels = {
            _COMPRESS_MAXIMUM: Messages.COMBO_MAX_LABEL,
            _COMPRESS_SMART: Messages.COMBO_SMART_LABEL,
        }
        parts.append(labels.get(compress, Messages.COMBO_COMPRESS_LABEL))
    return " + ".join(parts)


# "From here to the end" (a single time, or a time and an end word):
# clamped to the video's length when it is known.
OPEN_END = 100 * 3600
_END_WORDS = ("النهاية", "نهاية", "الأخير", "الاخير", "آخر", "اخر", "end")


def parse_time_range(text: str, open_end: bool = False) -> tuple[int, int] | None:
    """Parse ``"34:00 37:20"`` / ``"1:05:00-1:10:30"`` / ``"90 120"`` into seconds.

    ``"30:00 النهاية"`` (or just ``"30:00"`` when ``open_end``) means from
    30:00 to the end: ``(1800, OPEN_END)``.
    """
    tokens = _TIME_RE.findall(text or "")
    to_end = any(word in (text or "").lower() for word in _END_WORDS)
    if len(tokens) == 1 and (open_end or to_end):
        tokens.append(str(OPEN_END))
    if len(tokens) != 2:
        return None
    times = []
    for token in tokens:
        parts = [int(part) for part in re.split(r"[:.٫]", token)]
        if any(part >= 60 for part in parts[1:]):
            return None
        seconds = 0
        for part in parts:
            seconds = seconds * 60 + part
        times.append(seconds)
    start, end = times
    return (start, end) if end > start else None


@dataclass(frozen=True)
class _VideoInfo:
    file_id: str
    size: int
    duration: int
    width: int
    height: int


def _video_info(message: Message | None) -> _VideoInfo | None:
    """Extract the video from a message (inline video or video document)."""
    if message is None:
        return None
    if message.video:
        video = message.video
        return _VideoInfo(
            video.file_id, video.file_size or 0, video.duration or 0, video.width, video.height
        )
    document = message.document
    if document and (document.mime_type or "").startswith("video/"):
        return _VideoInfo(document.file_id, document.file_size or 0, 0, 0, 0)
    return None


def _max_input_bytes() -> int:
    """Largest video this deployment can process end to end."""
    if not mtproto_service.is_configured():
        return BOT_API_MAX_DOWNLOAD_BYTES
    if os.environ.get("VERCEL") and not github_dispatch.is_configured():
        return SERVERLESS_MAX_VIDEO_BYTES
    return MTPROTO_MAX_FILE_BYTES


def _menu_button(text: str, choice: str, mode: int) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data=encode_plain(_MENU_PREFIX, f"{choice}{mode}"))


def _quality_labels(mode: int) -> tuple[str, str]:
    """The car / original button texts; the chosen one is ticked."""
    car = Messages.QUALITY_CAR_BUTTON
    original = Messages.QUALITY_ORIGINAL_BUTTON
    if mode == _ORIGINAL:
        return car, f"✅ {original}"
    return f"✅ {car}", original


def _parse_menu(data: str | None) -> tuple[str | None, int]:
    """``(choice, mode)`` from a menu button (old buttons mean car)."""
    payload = parse_plain(data, _MENU_PREFIX)
    if not payload:
        return None, _CAR
    mode = _ORIGINAL if payload[1:] == str(_ORIGINAL) else _CAR
    return payload[0], mode


# ---------------------------------------------------------------------------
# Trim prompt: the video's details ride along in a hidden link
# ---------------------------------------------------------------------------


def _trim_link(message_id: int, info: _VideoInfo, mode: int) -> str:
    query = urlencode(
        {
            "q": mode,
            "m": message_id,
            "f": info.file_id,
            "s": info.size,
            "d": info.duration,
            "w": info.width,
            "h": info.height,
        }
    )
    return _TRIM_LINK + query


def _trim_source(prompt: Message | None) -> tuple[int, _VideoInfo, int] | None:
    """Recover ``(video message_id, info, mode)`` from a bot trim prompt."""
    if prompt is None or not prompt.from_user or not prompt.from_user.is_bot:
        return None
    for entity in prompt.entities or ():
        url = entity.url or ""
        if entity.type == MessageEntity.TEXT_LINK and url.startswith(_TRIM_LINK):
            query = {key: values[0] for key, values in parse_qs(url[len(_TRIM_LINK) :]).items()}
            try:
                info = _VideoInfo(
                    query["f"],
                    int(query.get("s", 0)),
                    int(query.get("d", 0)),
                    int(query.get("w", 0)),
                    int(query.get("h", 0)),
                )
                mode = _ORIGINAL if query.get("q") == str(_ORIGINAL) else _CAR
                return int(query["m"]), info, mode
            except (KeyError, ValueError):
                return None
    return None


def _again_link(job: VideoJob, source_size: int, result_size: int) -> str:
    query = urlencode(
        {
            "q": job.original,
            "m": job.message_id,
            "f": job.file_id,
            "s": source_size,
            "d": job.duration,
            "w": job.width,
            "h": job.height,
            "r": result_size,
            "a": job.start,
            "e": job.end,
            "v": job.hundredths,
        }
    )
    return _AGAIN_LINK + query


async def _send_again_prompt(
    bot: Bot, job: VideoJob, result_id: int, source_size: int, size: int
) -> None:
    """Offer, under a compressed result, to compress the original smaller."""
    link = f'<a href="{html.escape(_again_link(job, source_size, size))}">🔁</a>'
    keyboard = InlineKeyboardMarkup(
        [[_menu_button(Messages.COMPRESS_AGAIN_BUTTON, _MENU_AGAIN, job.original)]]
    )
    await bot.send_message(
        job.chat_id,
        Messages.COMPRESS_AGAIN_PROMPT.format(link),
        parse_mode=ParseMode.HTML,
        reply_to_message_id=result_id,
        reply_markup=keyboard,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


def _again_source(prompt: Message | None) -> tuple[int, _VideoInfo, int, dict] | None:
    """``(original message_id, original info, last result size, extras)``.

    ``extras`` holds the trim (``start``, ``end``) and ``hundredths`` of a
    combined job, so compressing again keeps them.
    """
    if prompt is None or not prompt.from_user or not prompt.from_user.is_bot:
        return None
    for entity in prompt.entities or ():
        url = entity.url or ""
        if entity.type == MessageEntity.TEXT_LINK and url.startswith(_AGAIN_LINK):
            query = {key: values[0] for key, values in parse_qs(url[len(_AGAIN_LINK) :]).items()}
            try:
                info = _VideoInfo(
                    query["f"],
                    int(query["s"]),
                    int(query.get("d", 0)),
                    int(query.get("w", 0)),
                    int(query.get("h", 0)),
                )
                extras = {
                    "start": int(query.get("a", 0)),
                    "end": int(query.get("e", 0)),
                    "hundredths": int(query.get("v", 0)),
                }
                return int(query["m"]), info, int(query["r"]), extras
            except (KeyError, ValueError):
                return None
    return None


def _reply_source(message: Message) -> tuple[int, _VideoInfo, int] | None:
    """The video a text reply points at: a trim prompt, or the video itself."""
    reply = message.reply_to_message
    if (source := _trim_source(reply)) is not None:
        return source
    if reply is not None and (info := _video_info(reply)) is not None:
        return reply.message_id, info, _CAR
    return None


class _TrimReplyFilter(filters.MessageFilter):
    """Text replies to a trim prompt, or a time range replying to a video."""

    def filter(self, message: Message) -> bool:
        reply = message.reply_to_message
        if _trim_source(reply) is not None or _combo_source(reply) is not None:
            return True
        return _video_info(reply) is not None and parse_time_range(message.text) is not None


# Some Telegram clients send the typed range without attaching the reply,
# so the last trim prompt per chat is also remembered (in memory, and in
# Vercel Blob so another serverless instance can find it).
# A builder's prompt also keeps "<choice>/<builder message id>".
_pending_trims: dict[int, tuple[int, _VideoInfo, int, str]] = {}


def _pending_path(chat_id: int) -> str:
    return f"pending-trim/{chat_id}.json"


async def _remember_trim(
    chat_id: int, video_message_id: int, info: _VideoInfo, mode: int, combo: str = ""
) -> None:
    _pending_trims[chat_id] = (video_message_id, info, mode, combo)
    if cookie_store.blob_configured():
        data = json.dumps({"m": video_message_id, "q": mode, "k": combo, **asdict(info)}).encode()
        try:
            await cookie_store.put_blob(_pending_path(chat_id), data)
        except Exception as exc:  # noqa: BLE001 — memory copy still works
            logger.warning("Could not store pending trim for %d: %s", chat_id, exc)


async def _pending_trim(chat_id: int) -> tuple[int, _VideoInfo, int, str] | None:
    if chat_id in _pending_trims:
        return _pending_trims[chat_id]
    if not cookie_store.blob_configured():
        return None
    try:
        data = await cookie_store.get_blob(_pending_path(chat_id))
        if data is None:
            return None
        raw = json.loads(data)
        mode = _ORIGINAL if raw.pop("q", _CAR) == _ORIGINAL else _CAR
        combo = str(raw.pop("k", ""))
        return int(raw.pop("m")), _VideoInfo(**raw), mode, combo
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not load pending trim for %d: %s", chat_id, exc)
        return None


async def handle_unreplied_trim(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Start a trim from a bare ``start end`` text; ``True`` if handled."""
    if parse_time_range(update.message.text, open_end=True) is None:
        return False
    source = await _pending_trim(update.effective_chat.id)
    if source is None:
        return False
    video_message_id, info, mode, pending = source
    state, _, builder_id = pending.partition("/")
    combo = _Combo.parse(state) if pending else None
    if combo is not None:
        builder = int(builder_id) if builder_id.isdigit() else 0
        await _apply_combo_trim(update, context, video_message_id, info, combo, builder)
    else:
        await _start_trim(update, context, video_message_id, info, mode)
    return True


TRIM_REPLY_FILTER = filters.TEXT & ~filters.COMMAND & _TrimReplyFilter()


async def _send_trim_prompt(
    bot: Bot,
    chat_id: int,
    video_message_id: int,
    info: _VideoInfo,
    mode: int,
    prefix: str = "",
) -> None:
    link = f'<a href="{html.escape(_trim_link(video_message_id, info, mode))}">✂️</a>'
    text = Messages.TRIM_PROMPT.format(link)
    if mode == _ORIGINAL:
        text = f"{text}\n\n{Messages.TRIM_ORIGINAL_NOTE}"
    if prefix:
        text = f"{html.escape(prefix)}\n\n{text}"
    await _remember_trim(chat_id, video_message_id, info, mode)
    await bot.send_message(
        chat_id,
        text,
        parse_mode=ParseMode.HTML,
        reply_to_message_id=video_message_id,
        reply_markup=ForceReply(input_field_placeholder=Messages.TRIM_PLACEHOLDER),
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


# ---------------------------------------------------------------------------
# The video message: pick one or more operations, then start
# ---------------------------------------------------------------------------
#
# One message replies to every video. A tap ticks an operation (trim,
# speed, compress) or the quality; "start" launches one job for all of
# them, which runs in the fastest order and returns one final result.
# Every button carries the whole choice so far, so any process can
# honour a press. The trim range is typed in reply to a prompt whose
# hidden link carries the choice; the bot then sends a fresh message.


@dataclass(frozen=True)
class _Combo:
    """The operations picked in the builder (0 = not picked)."""

    mode: int = _CAR
    hundredths: int = 0
    compress: int = 0
    start: int = 0
    end: int = 0
    quality: int = 0  # a YouTube link: the picked max height (0 = a video)

    def encode(self) -> str:
        text = f"{self.mode}.{self.hundredths}.{self.compress}.{self.start}.{self.end}"
        return f"{text}.{self.quality}" if self.quality else text

    @classmethod
    def parse(cls, text: str) -> _Combo | None:
        parts = text.split(".")
        if len(parts) == 5:
            parts.append("0")  # buttons from before YouTube links
        try:
            mode, hundredths, compress, start, end, quality = (int(part) for part in parts)
        except ValueError:
            return None
        valid = (
            (not quality or quality in QUALITY_CHOICES)
            and mode in (_CAR, _ORIGINAL)
            and (not compress or compress in _COMPRESS_LEVELS)
            and (not hundredths or hundredths in _ALLOWED_HUNDREDTHS)
            and start >= 0
            and (not end or end > start)
        )
        return cls(mode, hundredths, compress, start, end, quality) if valid else None

    @property
    def count(self) -> int:
        return bool(self.end) + bool(self.hundredths) + bool(self.compress)


def _combo_button(text: str, action: str, combo: _Combo) -> InlineKeyboardButton:
    data = f"{_MENU_COMBO}{action}{combo.encode()}"
    return InlineKeyboardButton(text, callback_data=encode_plain(_MENU_PREFIX, data))


def _combo_text(combo: _Combo) -> str:
    label = _combo_label(combo.start, combo.end, combo.hundredths, combo.compress)
    if combo.quality:
        # A YouTube link: download alone is already a complete choice.
        download = Messages.YOUTUBE_MENU_DOWNLOAD.format(combo.quality)
        chosen = Messages.VIDEO_MENU_CHOSEN.format(f"{download} + {label}" if label else download)
        return Messages.YOUTUBE_MENU_PROMPT.format(chosen)
    chosen = (
        Messages.VIDEO_MENU_CHOSEN.format(label) if combo.count else Messages.VIDEO_MENU_NOTHING
    )
    return Messages.VIDEO_MENU_PROMPT.format(chosen)


def _ticked(text: str, on: bool) -> str:
    return f"✅ {text}" if on else text


def _combo_keyboard(combo: _Combo) -> InlineKeyboardMarkup:
    car, original = _quality_labels(combo.mode)
    trim = Messages.MENU_TRIM_BUTTON
    if combo.end:
        trim = Messages.MENU_TRIM_CHOSEN.format(f"{_fmt_time(combo.start)}–{_fmt_end(combo.end)}")
    trim_row = [_combo_button(_ticked(trim, bool(combo.end)), _COMBO_TRIM, combo)]
    if combo.end:
        trim_row.append(
            _combo_button(Messages.MENU_CLEAR_BUTTON, _COMBO_SHOW, replace(combo, start=0, end=0))
        )
    speed = Messages.MENU_SPEED_BUTTON
    if combo.hundredths:
        speed = Messages.MENU_SPEED_CHOSEN.format(f"{combo.hundredths / 100:g}")
    speed_row = [_combo_button(_ticked(speed, bool(combo.hundredths)), _COMBO_SPEEDS, combo)]
    if combo.hundredths:
        speed_row.append(
            _combo_button(Messages.MENU_CLEAR_BUTTON, _COMBO_SHOW, replace(combo, hundredths=0))
        )

    def compress_button(text: str, level: int) -> InlineKeyboardButton:
        # A second tap on the ticked level unticks it.
        chosen = combo.compress == level
        target = replace(combo, compress=0 if chosen else level)
        return _combo_button(_ticked(text, chosen), _COMBO_SHOW, target)

    rows = []
    if combo.quality:
        rows.append(
            [
                _combo_button(
                    _ticked(f"{height}p", combo.quality == height),
                    _COMBO_SHOW,
                    replace(combo, quality=height),
                )
                for height in QUALITY_CHOICES
            ]
        )
    rows += [
        [
            _combo_button(car, _COMBO_SHOW, replace(combo, mode=_CAR)),
            _combo_button(original, _COMBO_SHOW, replace(combo, mode=_ORIGINAL)),
        ],
        trim_row,
        speed_row,
        [compress_button(Messages.MENU_COMPRESS_SMART_BUTTON, _COMPRESS_SMART)],
        [
            compress_button(Messages.MENU_COMPRESS_BUTTON, _COMPRESS_STRONG),
            compress_button(Messages.MENU_COMPRESS_MAX_BUTTON, _COMPRESS_MAXIMUM),
        ],
    ]
    if combo.count or combo.quality:
        rows.append([_combo_button(Messages.MENU_GO_BUTTON, _COMBO_GO, combo)])
    return InlineKeyboardMarkup(rows)


def _combo_speed_keyboard(combo: _Combo) -> InlineKeyboardMarkup:
    buttons = [
        _combo_button(
            Messages.SPEED_BUTTON_TEMPLATE.format(f"{speed:g}"),
            _COMBO_SHOW,
            replace(combo, hundredths=round(speed * 100)),
        )
        for speed in VIDEO_SPEED_OPTIONS
    ]
    rows = [
        buttons[i : i + VIDEO_SPEEDS_PER_ROW] for i in range(0, len(buttons), VIDEO_SPEEDS_PER_ROW)
    ]
    rows.append(
        [_combo_button(Messages.COMBO_NO_SPEED_BUTTON, _COMBO_SHOW, replace(combo, hundredths=0))]
    )
    rows.append([_combo_button(Messages.MENU_BACK_BUTTON, _COMBO_SHOW, combo)])
    return InlineKeyboardMarkup(rows)


def _combo_link(video_message_id: int, info: _VideoInfo, combo: _Combo, builder_id: int) -> str:
    query = urlencode(
        {
            "k": combo.encode(),
            "b": builder_id,
            "m": video_message_id,
            "f": info.file_id,
            "s": info.size,
            "d": info.duration,
            "w": info.width,
            "h": info.height,
        }
    )
    return _COMBO_LINK + query


def _combo_source(prompt: Message | None) -> tuple[int, _VideoInfo, _Combo, int] | None:
    """``(video message_id, info, choice, builder message_id)`` from a prompt."""
    if prompt is None or not prompt.from_user or not prompt.from_user.is_bot:
        return None
    for entity in prompt.entities or ():
        url = entity.url or ""
        if entity.type == MessageEntity.TEXT_LINK and url.startswith(_COMBO_LINK):
            query = {key: values[0] for key, values in parse_qs(url[len(_COMBO_LINK) :]).items()}
            try:
                info = _VideoInfo(
                    query["f"],
                    int(query.get("s", 0)),
                    int(query.get("d", 0)),
                    int(query.get("w", 0)),
                    int(query.get("h", 0)),
                )
                combo = _Combo.parse(query["k"])
                if combo is None:
                    return None
                return int(query["m"]), info, combo, int(query.get("b", 0))
            except (KeyError, ValueError):
                return None
    return None


async def _send_combo_trim_prompt(
    bot: Bot,
    chat_id: int,
    video_message_id: int,
    info: _VideoInfo,
    combo: _Combo,
    builder_id: int,
    prefix: str = "",
) -> None:
    link = f'<a href="{html.escape(_combo_link(video_message_id, info, combo, builder_id))}">✂️</a>'
    text = Messages.TRIM_PROMPT.format(link)
    if combo.mode == _ORIGINAL and not combo.hundredths and not combo.compress:
        text = f"{text}\n\n{Messages.TRIM_ORIGINAL_NOTE}"
    if prefix:
        text = f"{html.escape(prefix)}\n\n{text}"
    pending = f"{combo.encode()}/{builder_id}"
    await _remember_trim(chat_id, video_message_id, info, combo.mode, pending)
    await bot.send_message(
        chat_id,
        text,
        parse_mode=ParseMode.HTML,
        reply_to_message_id=video_message_id,
        reply_markup=ForceReply(input_field_placeholder=Messages.TRIM_PLACEHOLDER),
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


async def _apply_combo_trim(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    video_message_id: int,
    info: _VideoInfo,
    combo: _Combo,
    builder_id: int,
) -> None:
    """The typed range: send a fresh operations message with it ticked."""
    chat_id = update.effective_chat.id
    time_range = parse_time_range(update.message.text, open_end=True)
    error = Messages.TRIM_INVALID if time_range is None else ""
    if time_range is not None and info.duration and time_range[0] >= info.duration:
        error = Messages.TRIM_OUT_OF_RANGE.format(_fmt_time(info.duration))
    if error:
        await _send_combo_trim_prompt(
            context.bot, chat_id, video_message_id, info, combo, builder_id, prefix=error
        )
        return
    start, end = time_range
    if info.duration:
        end = min(end, info.duration)
    combo = replace(combo, start=start, end=end)
    if builder_id:
        with contextlib.suppress(Exception):
            await context.bot.delete_message(chat_id, builder_id)
    await context.bot.send_message(
        chat_id,
        _combo_text(combo),
        reply_to_message_id=video_message_id,
        reply_markup=_combo_keyboard(combo),
    )


async def _handle_combo(update: Update, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
    """A builder button: re-show it, pick a speed, ask for a range, or start."""
    query = update.callback_query
    action, combo = data[:1], _Combo.parse(data[1:])
    if combo is None:
        await query.answer()
        return
    if action == _COMBO_SHOW:
        await query.answer()
        # Telegram refuses an edit that changes nothing.
        with contextlib.suppress(Exception):
            await query.edit_message_text(_combo_text(combo), reply_markup=_combo_keyboard(combo))
        return
    if action == _COMBO_SPEEDS:
        await query.answer()
        await query.edit_message_text(
            Messages.SPEED_PROMPT, reply_markup=_combo_speed_keyboard(combo)
        )
        return
    source = query.message.reply_to_message if query.message else None
    info = _video_info(source) or _youtube_info(source, combo.quality)
    if info is None:
        await query.answer()
        await context.bot.send_message(update.effective_chat.id, Messages.SPEED_SOURCE_MISSING)
        return
    if action == _COMBO_TRIM:
        await query.answer()
        await _send_combo_trim_prompt(
            context.bot,
            update.effective_chat.id,
            source.message_id,
            info,
            combo,
            query.message.message_id,
        )
        return
    if action != _COMBO_GO or not (combo.count or combo.quality):
        await query.answer(Messages.COMBO_EMPTY, show_alert=True)
        return
    end = min(combo.end, info.duration) if combo.end and info.duration else combo.end
    job = VideoJob(
        chat_id=update.effective_chat.id,
        message_id=source.message_id,
        file_id=info.file_id,
        duration=info.duration,
        width=info.width,
        height=info.height,
        hundredths=combo.hundredths,
        start=combo.start if end else 0,
        end=end,
        compress=combo.compress,
        original=combo.mode,
    )
    # The builder stays, so the user can start another mix too.
    await query.answer(Messages.COMBO_ANSWER_STARTED)
    logger.info("Combined job %s for message %d in %d", job.label, job.message_id, job.chat_id)
    await _launch_job(context.application, job, info.size)


# ---------------------------------------------------------------------------
# Telegram handlers
# ---------------------------------------------------------------------------


async def handle_video_message(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    """Answer every received video with the operations message."""
    message = update.message
    info = _video_info(message)
    if info is None:
        return

    limit = _max_input_bytes()
    if info.size > limit:
        await message.reply_text(
            Messages.SPEED_TOO_LARGE.format(info.size // _BYTES_PER_MB, limit // _BYTES_PER_MB),
            do_quote=True,
        )
        return

    # Quoting is what lets the button presses find this video again.
    await message.reply_text(
        _combo_text(_Combo()), reply_markup=_combo_keyboard(_Combo()), do_quote=True
    )


async def reply_youtube_menu(message: Message) -> None:
    """Under a YouTube link: pick the quality and any operations, then start."""
    combo = _Combo(quality=QUALITY_CHOICES[0])
    await message.reply_text(_combo_text(combo), reply_markup=_combo_keyboard(combo), do_quote=True)


def _youtube_info(message: Message | None, quality: int) -> _VideoInfo | None:
    """A user's YouTube link message as a job source (``yt:<id>:<height>``)."""
    if message is None or not quality:
        return None
    video_id = youtube_download.extract_video_id(message.text or message.caption or "")
    if not video_id:
        return None
    return _VideoInfo(youtube_download.source_id(video_id, quality), 0, 0, 0, 0)


async def handle_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The operations message, plus buttons of older menus still in chats."""
    query = update.callback_query
    choice, mode = _parse_menu(query.data)
    if choice == _MENU_COMBO:
        await _handle_combo(update, context, (parse_plain(query.data, _MENU_PREFIX) or "")[1:])
        return
    if choice == _MENU_AGAIN:
        await _start_compress_again(update, context, mode)
        return
    if choice in (_MENU_COMPRESS, _MENU_COMPRESS_MAX):
        strength = _COMPRESS_MAXIMUM if choice == _MENU_COMPRESS_MAX else _COMPRESS_STRONG
        await _start_compress(update, context, mode, strength)
        return
    await query.answer()
    # Older menus: their quality, speed and back buttons now open the
    # operations message; their trim and compress buttons still work.
    if choice in (_MENU_MODE, _MENU_BACK):
        combo = _Combo(mode)
        with contextlib.suppress(Exception):
            await query.edit_message_text(_combo_text(combo), reply_markup=_combo_keyboard(combo))
    elif choice == _MENU_SPEED:
        await query.edit_message_text(
            Messages.SPEED_PROMPT, reply_markup=_combo_speed_keyboard(_Combo(mode))
        )
    elif choice == _MENU_TRIM:
        source = query.message.reply_to_message if query.message else None
        info = _video_info(source)
        if info is None:
            await context.bot.send_message(update.effective_chat.id, Messages.SPEED_SOURCE_MISSING)
            return
        await _send_trim_prompt(
            context.bot, update.effective_chat.id, source.message_id, info, mode
        )


async def _start_compress(
    update: Update, context: ContextTypes.DEFAULT_TYPE, mode: int, strength: int
) -> None:
    """Compress the video the pressed menu replies to (the menu stays)."""
    query = update.callback_query
    source = query.message.reply_to_message if query.message else None
    info = _video_info(source)
    if info is None:
        await query.answer()
        await context.bot.send_message(update.effective_chat.id, Messages.SPEED_SOURCE_MISSING)
        return

    job = VideoJob(
        chat_id=update.effective_chat.id,
        message_id=source.message_id,
        file_id=info.file_id,
        duration=info.duration,
        width=info.width,
        height=info.height,
        compress=strength,
        original=mode,
    )
    await query.answer(Messages.COMPRESS_ANSWER_STARTED)
    logger.info("Compress job for message %d in %d", job.message_id, job.chat_id)
    await _launch_job(context.application, job, info.size)


async def _start_compress_again(
    update: Update, context: ContextTypes.DEFAULT_TYPE, mode: int
) -> None:
    """Compress the original video again, to ~70% less than the last result."""
    query = update.callback_query
    source = _again_source(query.message)
    if source is None or not source[1].size:
        await query.answer()
        await context.bot.send_message(update.effective_chat.id, Messages.SPEED_SOURCE_MISSING)
        return
    message_id, info, result_size, extras = source
    # The size target is a share of the source's bitrate (see
    # compress_plan): what a share of 1 would weigh after the trim and
    # the speed-up of a combined job.
    base = info.size
    if extras["end"] and info.duration:
        kept = min(extras["end"], info.duration) - extras["start"]
        base = info.size * max(kept, 1) / info.duration
    if extras["hundredths"]:
        base = base * 100 / extras["hundredths"]
    share = min(1.0, result_size * _AGAIN_STEP / base)
    job = VideoJob(
        chat_id=update.effective_chat.id,
        message_id=message_id,
        file_id=info.file_id,
        duration=info.duration,
        width=info.width,
        height=info.height,
        compress=_COMPRESS_STRONG,
        original=mode,
        share_bp=max(1, round(share * 10000)),
        **extras,
    )
    await query.answer(Messages.COMPRESS_ANSWER_STARTED)
    logger.info(
        "Compress-again job (%.2f%% of the source) for message %d in %d",
        share * 100,
        job.message_id,
        job.chat_id,
    )
    await _launch_job(context.application, job, info.size)


async def handle_trim_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A reply to a trim prompt: validate the range and start the job."""
    combo_source = _combo_source(update.message.reply_to_message)
    if combo_source is not None:
        await _apply_combo_trim(update, context, *combo_source)
        return
    source = _reply_source(update.message)
    if source is not None:
        await _start_trim(update, context, *source)


async def _start_trim(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    video_message_id: int,
    info: _VideoInfo,
    mode: int = _CAR,
) -> None:
    """Validate the typed range and launch the trim job."""
    message = update.message
    chat_id = update.effective_chat.id

    time_range = parse_time_range(message.text, open_end=True)
    if time_range is None:
        await _send_trim_prompt(
            context.bot, chat_id, video_message_id, info, mode, prefix=Messages.TRIM_INVALID
        )
        return
    start, end = time_range
    if info.duration:
        if start >= info.duration:
            error = Messages.TRIM_OUT_OF_RANGE.format(_fmt_time(info.duration))
            await _send_trim_prompt(
                context.bot, chat_id, video_message_id, info, mode, prefix=error
            )
            return
        end = min(end, info.duration)

    job = VideoJob(
        chat_id=chat_id,
        message_id=video_message_id,
        file_id=info.file_id,
        duration=info.duration,
        width=info.width,
        height=info.height,
        start=start,
        end=end,
        original=mode,
    )
    logger.info("Trim job %s for message %d in %d", job.label, job.message_id, job.chat_id)
    await _launch_job(context.application, job, info.size)


async def handle_speed_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Start a speed job for the video the pressed keyboard replies to."""
    query = update.callback_query
    payload = parse_plain(query.data, _SPEED_PREFIX) or ""
    speed_text, _, mode_text = payload.partition("-")
    hundredths = int(speed_text) if speed_text.isdigit() else None
    mode = _ORIGINAL if mode_text == str(_ORIGINAL) else _CAR
    if hundredths not in _ALLOWED_HUNDREDTHS:
        logger.error("Invalid speed callback data: %r", query.data)
        await query.answer()
        return

    source = query.message.reply_to_message if query.message else None
    info = _video_info(source)
    if info is None:
        await query.answer()
        await context.bot.send_message(update.effective_chat.id, Messages.SPEED_SOURCE_MISSING)
        return

    job = VideoJob(
        chat_id=update.effective_chat.id,
        message_id=source.message_id,
        file_id=info.file_id,
        duration=info.duration,
        width=info.width,
        height=info.height,
        hundredths=hundredths,
        original=mode,
    )
    # The keyboard stays, so the user can request other speeds too.
    await query.answer(Messages.SPEED_ANSWER_STARTED.format(job.label))
    logger.info("Speed job ×%s for message %d in %d", job.label, job.message_id, job.chat_id)
    await _launch_job(context.application, job, info.size)


def _too_heavy_for_serverless(job: VideoJob, size: int) -> bool:
    """Whether the job would overrun Vercel's /tmp or 300 s limit."""
    # Visually lossless re-encodes can outgrow their source; /tmp holds both.
    limit = SERVERLESS_MAX_VIDEO_BYTES
    if (job.original and not job.is_trim) or job.is_combo:
        limit //= 2  # combined jobs also hold the cut part
    if size > limit:
        return True
    if not github_dispatch.is_configured():
        return False  # no runner to hand it to; try anyway
    if job.is_smart_compress:
        return True  # its quality samples alone can take minutes
    # Every job re-encodes; unknown durations are assumed long.
    return not job.duration or job.encode_seconds > SERVERLESS_MAX_ENCODE_SECONDS


async def _launch_job(application: Application, job: VideoJob, size: int) -> None:
    """Run the job in the right mode for this host."""
    # YouTube refuses Vercel's addresses: links always run on GitHub Actions.
    if os.environ.get("VERCEL") and (job.youtube or _too_heavy_for_serverless(job, size)):
        # Too big or too slow for a Vercel function: run it on GitHub Actions.
        # "youtube" tells the workflow to start WARP (the job itself is sealed).
        youtube = "1" if job.youtube else "0"
        if github_dispatch.is_configured() and await github_dispatch.dispatch(
            asdict(job), youtube=youtube
        ):
            await application.bot.send_message(
                job.chat_id, job.text("QUEUED"), reply_to_message_id=job.message_id
            )
        else:
            await application.bot.send_message(job.chat_id, job.text("FAILED"))
        return

    if can_self_invoke():
        # Serverless: a fresh invocation does the work so this webhook
        # request returns immediately (and Telegram never re-delivers it).
        if not await fire_and_forget_json(SPEED_ENDPOINT_PATH, asdict(job)):
            await application.bot.send_message(job.chat_id, job.text("FAILED"))
        return

    application.create_task(run_video_job(application.bot, job))


# ---------------------------------------------------------------------------
# Job runner (/api/speed on Vercel, GitHub Actions, or a background task)
# ---------------------------------------------------------------------------


async def run_video_job(bot: Bot, job: VideoJob) -> None:
    """Download the video, process it, and send the result back."""
    use_mtproto = mtproto_service.is_configured()
    # Log in to MTProto while the status message is being sent.
    warm_up = asyncio.ensure_future(mtproto_service.warm_up()) if use_mtproto else None
    status = await bot.send_message(
        job.chat_id, job.text("DOWNLOADING"), reply_to_message_id=job.message_id
    )
    if warm_up is not None:
        await warm_up

    try:
        with tempfile.TemporaryDirectory(prefix="video_") as tmp:
            src = Path(tmp) / "input.mp4"
            out = Path(tmp) / "output.mp4"

            await asyncio.wait_for(
                _download(
                    bot,
                    job.chat_id,
                    job.message_id,
                    job.file_id,
                    src,
                    use_mtproto,
                    av1=job.is_download_only,
                ),
                timeout=VIDEO_TRANSFER_TIMEOUT_SECONDS,
            )

            await _edit(status, job.text("PROCESSING"))
            source_size = src.stat().st_size
            size = await process_video(job, src, out)
            src.unlink(missing_ok=True)  # free /tmp space before uploading

            await send_result(bot, job, status, out, source_size, size, use_mtproto)
    except Exception as exc:  # noqa: BLE001 — report any failure to the user
        logger.error("Video job %s for message %d failed: %s", job.label, job.message_id, exc)
        await _edit(status, failure_text(job, exc), html_mode=True)
        return

    with contextlib.suppress(Exception):
        await status.delete()


async def process_video(job: VideoJob, src: Path, out: Path) -> int:
    """Run ``job`` on ``src`` on this machine; return the output size.

    A combined job runs in the fastest order: the part is cut out first
    (a lossless copy, seconds), then speed and compression share one
    encode of just that part (no second re-encode, no stacked losses).
    """
    if job.is_download_only:
        src.replace(out)
        return out.stat().st_size
    if job.has_trim and job.is_combo:
        with tempfile.TemporaryDirectory(prefix="cut_") as tmp:
            cut = Path(tmp) / "cut.mp4"
            await video_speed_service.cut(src, cut, job.start, job.end)
            return await process_video(job.without_trim(), cut, out)
    original = bool(job.original)
    if job.is_compress:
        return await video_speed_service.compress(
            src,
            out,
            original=original,
            maximum=job.is_max_compress,
            share=job.share_bp / 10000,
            speed=job.speed,
            smart=job.is_smart_compress,
        )
    if job.is_trim:
        return await video_speed_service.trim(src, out, job.start, job.end, original=original)
    return await video_speed_service.change_speed(src, out, job.speed, original=original)


# Codec names as people know them (yt-dlp / ffmpeg ids → label).
_CODEC_NAMES = {
    "av01": "AV1",
    "av1": "AV1",
    "avc1": "H.264",
    "h264": "H.264",
    "vp09": "VP9",
    "vp9": "VP9",
    "hevc": "H.265",
    "hvc1": "H.265",
    "mp4a": "AAC",
    "aac": "AAC",
    "opus": "Opus",
}
# Telegram's caption limit (characters).
_CAPTION_LIMIT = 1024


def _codec_name(codec: str) -> str:
    key = codec.split(".")[0].lower()
    return _CODEC_NAMES.get(key, key.upper())


def _picture_text(height: int, fps: float, codec: str) -> str:
    parts = [f"{height}p" if height else "", Messages.CAPTION_FPS.format(round(fps)) if fps else ""]
    parts.append(_codec_name(codec) if codec else "")
    return " · ".join(part for part in parts if part)


def _sound_text(details: dict) -> str:
    channels = int(details.get("channels") or 0)
    layout = (
        Messages.CAPTION_MONO
        if channels == 1
        else Messages.CAPTION_SURROUND.format(channels)
        if channels > 2
        else Messages.CAPTION_STEREO
    )
    kbps = Messages.CAPTION_KBPS.format(details["abr"]) if details.get("abr") else ""
    parts = [_codec_name(details.get("acodec") or ""), kbps, layout]
    return " · ".join(part for part in parts if part)


def result_caption(
    job: VideoJob, source_size: int, size: int, output: VideoProbe | None = None
) -> str:
    """The caption of the finished video, all plain text.

    A YouTube video starts with its title exactly as on YouTube, a blank
    line and the channel (as the playlist's audio files do). Then every
    choice the user made (quality, trim, speed, compression, output
    format), then what came out: picture, sound when sent as downloaded,
    size (before → after) and length.
    """
    source = _sources.get(job.file_id) or {}
    header = ""
    if source.get("title"):
        header = source["title"].strip()
        if source.get("channel"):
            header += "\n\n" + source["channel"].strip()
        header += "\n\n"
    output = output or VideoProbe()
    body = "\n".join(
        [Messages.CAPTION_CHOICES, *_choice_lines(job), "", Messages.CAPTION_RESULT]
        + _result_lines(job, source, output, source_size, size)
    )
    return _fit_caption(header, body)


def _choice_lines(job: VideoJob) -> list[str]:
    """Every option picked for ``job``, one per line, in the order they run."""
    lines = []
    if job.youtube:
        lines.append(Messages.CAPTION_CHOICE_QUALITY.format(job.youtube[1]))
    if job.is_download_only:
        lines.append(Messages.CAPTION_CHOICE_DOWNLOAD_ONLY)
        return lines
    if job.has_trim:
        lines.append(Messages.CAPTION_CHOICE_TRIM.format(job.range_label))
    if job.has_speed:
        lines.append(Messages.CAPTION_CHOICE_SPEED.format(f"{job.speed:g}"))
    if job.is_compress:
        lines.append(Messages.CAPTION_CHOICE_COMPRESS.format(_compress_choice(job)))
    lines.append(
        Messages.CAPTION_CHOICE_FORMAT.format(
            Messages.CAPTION_FORMAT_ORIGINAL if job.original else Messages.CAPTION_FORMAT_CAR
        )
    )
    return lines


def _compress_choice(job: VideoJob) -> str:
    """The compression picked, with the size it aims at."""
    if job.share_bp:
        return Messages.CAPTION_COMPRESS_AGAIN.format(round(100 - job.share_bp / 100))
    if job.is_max_compress:
        return Messages.CAPTION_COMPRESS_MAX
    if job.is_smart_compress:
        return Messages.CAPTION_COMPRESS_SMART
    return Messages.CAPTION_COMPRESS_STRONG


def _result_lines(
    job: VideoJob, source: dict, output: VideoProbe, source_size: int, size: int
) -> list[str]:
    """What came out: source (YouTube), picture, sound, size and length."""
    lines = []
    if job.is_download_only:
        picture = _picture_text(
            source.get("height") or min(output.width, output.height),
            source.get("fps") or output.fps,
            source.get("vcodec") or output.video_codec,
        )
        lines.append(Messages.CAPTION_PICTURE.format(picture))
        if source.get("acodec"):
            lines.append(Messages.CAPTION_SOUND.format(_sound_text(source)))
        lines.append(Messages.CAPTION_FILE.format(_fmt_mb(size), _fmt_time(round(output.duration))))
        return lines
    if source:
        lines.append(
            Messages.CAPTION_YOUTUBE_SOURCE.format(
                _picture_text(
                    source.get("height", 0), source.get("fps", 0), source.get("vcodec", "")
                )
            )
        )
    lines.append(
        Messages.CAPTION_PICTURE.format(
            _picture_text(min(output.width, output.height), output.fps, output.video_codec)
        )
    )
    saved = round(100 * (1 - size / source_size)) if source_size else 0
    sizes = (
        Messages.CAPTION_SIZES_SAVED.format(_fmt_mb(source_size), _fmt_mb(size), saved)
        if saved > 0
        else Messages.CAPTION_SIZES.format(_fmt_mb(source_size), _fmt_mb(size))
    )
    lines.append(Messages.CAPTION_SIZE_DURATION.format(sizes, _fmt_time(round(output.duration))))
    return lines


def _fit_caption(header: str, body: str) -> str:
    """``header`` + ``body`` within Telegram's limit (the title gives way)."""
    room = _CAPTION_LIMIT - len(body)
    if len(header) > room:
        header = header[: max(0, room - 3)].rstrip() + "…\n\n" if room > 3 else ""
    return header + body


def source_details(file_id: str) -> dict | None:
    """The YouTube details kept for ``file_id`` (chunk jobs carry them along)."""
    return _sources.get(file_id)


def remember_source(file_id: str, details: dict | None) -> None:
    if details:
        _sources[file_id] = details


async def send_result(
    bot: Bot,
    job: VideoJob,
    status: Message,
    out: Path,
    source_size: int,
    size: int,
    use_mtproto: bool,
) -> None:
    """Upload the finished video ``out`` as a reply to the user's video."""
    upload_limit = MTPROTO_MAX_FILE_BYTES if use_mtproto else BOT_API_MAX_UPLOAD_BYTES
    if size > upload_limit:
        raise VideoSpeedError(f"output too large to upload ({size} bytes)")
    await _edit(status, job.text("UPLOADING"))
    output = await probe(out)
    result_id = await asyncio.wait_for(
        _upload(
            bot,
            job.chat_id,
            job.message_id,
            out,
            result_caption(job, source_size, size, output),
            use_mtproto,
            (job.output_duration, job.width, job.height),
        ),
        timeout=VIDEO_TRANSFER_TIMEOUT_SECONDS,
    )
    if job.is_compress and result_id and size < source_size:
        try:
            await _send_again_prompt(bot, job, result_id, source_size, size)
        except Exception as exc:  # noqa: BLE001 — the video itself was sent
            logger.warning("Could not offer compressing again: %s", exc)


async def download_source(bot: Bot, job: VideoJob, dest: Path, use_mtproto: bool) -> None:
    """Fetch the user's video for ``job`` into ``dest``."""
    await asyncio.wait_for(
        _download(
            bot,
            job.chat_id,
            job.message_id,
            job.file_id,
            dest,
            use_mtproto,
            av1=job.is_download_only,
        ),
        timeout=VIDEO_TRANSFER_TIMEOUT_SECONDS,
    )


async def edit_status(message: Message, text: str, html_mode: bool = False) -> None:
    """Best-effort status update (never fails the job)."""
    await _edit(message, text, html_mode)


async def _download(
    bot: Bot,
    chat_id: int,
    message_id: int,
    file_id: str,
    dest: Path,
    use_mtproto: bool,
    *,
    av1: bool = False,
) -> None:
    """Fetch the video of message ``message_id`` into ``dest``.

    ``av1``: a YouTube video sent as it is (no operation) comes as
    YouTube's AV1 copy — about half the size of its H.264 copy and
    clearly sharper — while every edited one keeps the H.264 source.
    """
    if youtube_download.parse_source(file_id):
        # A YouTube link: download it (private chats: chat id = user id).
        max_bytes = MTPROTO_MAX_FILE_BYTES if use_mtproto else BOT_API_MAX_UPLOAD_BYTES
        _sources[file_id] = await youtube_download.download_source(
            file_id, dest, max_bytes, chat_id, av1=av1
        )
        return
    if use_mtproto:
        await mtproto_service.download_message_media(chat_id, message_id, dest)
        return
    tg_file = await bot.get_file(file_id)
    await tg_file.download_to_drive(dest, read_timeout=VIDEO_TRANSFER_TIMEOUT_SECONDS)


# YouTube details of the sources downloaded in this process (captions).
_sources: dict[str, dict] = {}


def _fmt_mb(size: int) -> str:
    return f"{size / _BYTES_PER_MB:.1f}"


async def _upload(
    bot: Bot,
    chat_id: int,
    reply_to: int,
    path: Path,
    caption: str,
    use_mtproto: bool,
    fallback: tuple[int, int, int] = (0, 0, 0),
) -> int:
    """Send ``path`` as a video replying to ``reply_to``; return its message id.

    ``fallback`` is ``(duration, width, height)`` for when probing fails.
    """
    # Declare the output's real shape (it is scaled, and the source may
    # have been a document with no known size), so Telegram shows it
    # correctly without guessing.
    info = await probe(path)
    duration = round(info.duration) or fallback[0]
    width = info.width or fallback[1]
    height = info.height or fallback[2]
    if use_mtproto:
        return await mtproto_service.send_video(
            chat_id,
            path,
            caption=caption,
            reply_to=reply_to,
            duration=duration,
            width=width,
            height=height,
        )
    with path.open("rb") as video:
        sent = await bot.send_video(
            chat_id,
            video,
            caption=caption,
            reply_to_message_id=reply_to,
            duration=duration or None,
            width=width or None,
            height=height or None,
            supports_streaming=True,
            read_timeout=VIDEO_TRANSFER_TIMEOUT_SECONDS,
            write_timeout=VIDEO_TRANSFER_TIMEOUT_SECONDS,
        )
    return sent.message_id


async def _edit(message: Message, text: str, html_mode: bool = False) -> None:
    """Best-effort status update (never fails the job)."""
    with contextlib.suppress(Exception):
        await message.edit_text(text, parse_mode=ParseMode.HTML if html_mode else None)


def failure_text(job: VideoJob, exc: BaseException) -> str:
    """HTML: why a job failed; YouTube refusals get their own explanation."""
    if isinstance(exc, YouTubeDownloadError):
        template = Messages.YOUTUBE_BLOCKED if exc.blocked else Messages.YOUTUBE_UNAVAILABLE
        return template.format(html.escape(str(exc)[:200]))
    return html.escape(job.text("FAILED"))
