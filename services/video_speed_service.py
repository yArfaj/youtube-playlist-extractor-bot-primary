"""Edit videos with ffmpeg: change speed (pitch kept), trim a part, or compress.

Speed changes re-encode the picture into the most widely supported
format, because sped-up frames would otherwise play at 45–60 fps, which
car screens and TVs reading from a USB stick reject:

- Video: ``setpts`` re-times the frames, ``fps=30`` drops the extras, and
  the result is H.264 Main, yuv420p, at the source resolution up to
  1080p (never upscaled; larger is scaled down to fit 1920×1920).
- Audio: ``atempo=<speed>`` speeds it up while keeping the pitch natural
  (no "chipmunk" voices); AAC-LC stereo 44.1 kHz. One ``atempo``
  accepts 0.5–2.0, which covers every speed the bot offers.

Trims are re-encoded to the same format. Both use x264 ``superfast``
(~30% quicker than ``veryfast``) at CRF 23 with a bitrate cap by output
size: ≤720p → Main@3.1, 2.5 Mbit/s; above → Main@4.0, 8 Mbit/s. Speed changes (both
qualities) are also capped at the source's own video bitrate, so a
sped-up clip comes out smaller than its source, about size / speed.

Compression keeps the resolution (up to 1080p), outputs exactly 30 fps
and re-encodes with H.264 Main@4.0, x264 ``medium``, at the average
bitrate that makes the file ~19-20% of the original (~80% smaller). See
``VideoSpeedService.compress``.

HDR sources (phones record 10-bit HLG / HDR10 by default) are tone-mapped
to BT.709 SDR whenever they are re-encoded, so colours stay right.

Merging joins several clips into one in a single ffmpeg pass: each clip
is fitted (letterboxed) into one canvas, the largest clip's size up to
1080p, at exactly 30 fps, and neighbours cross-fade (``xfade`` fade +
``acrossfade``, up to 1 s). Highest quality: CRF 18, preset ``medium``,
still within the Main-profile level and bitrate caps.

Every MP4 uses ``+faststart`` so Telegram can stream it inline.

The ffmpeg binary comes from the ``imageio-ffmpeg`` wheel, falling back
to a system ``ffmpeg`` on ``PATH``.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import shutil
import stat
import tempfile
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from config.constants import VIDEO_SPEED_TIMEOUT_SECONDS

logger = logging.getLogger(__name__)

# atempo's accepted range for one filter instance.
_MIN_SPEED = 0.5
_MAX_SPEED = 2.0

# Car head units and TVs: exactly 30 fps, H.264 Main, at most 1080p.
_CAR_MAX_FPS = 30
_CAR_MAX_SIDE = 1920  # long side; 1080p either orientation


# Never upscales; anything bigger is scaled down to fit _CAR_MAX_SIDE².
def _car_scale(side: int = _CAR_MAX_SIDE) -> str:
    """Fit the picture in a ``side``² box (never upscaled), even, square pixels."""
    return (
        f"scale='min(iw,{side})':'min(ih,{side})':"
        "force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1"
    )


_CAR_SCALE = _car_scale()
# Speed / trim bitrate caps (kbit/s) and H.264 level by output size.
_HD_SHORT_SIDE = 720
_SD_MAXRATE_KBPS, _SD_LEVEL = 2500, "3.1"  # up to 720p
_FHD_MAXRATE_KBPS, _FHD_LEVEL = 8000, "4.0"  # above 720p, up to 1080p

# Size target: the whole compressed file (picture + sound) is this share
# of the source file: the user wants ~80% smaller (1.6 GB -> ~320 MB).
# A little under 20%: container overhead and the encoder's slight
# overshoot land it at ~80-81%.
#
# History: a quarter of the video bitrate with a 1 Mbit/s floor at 1080p
# saved only ~40% on a 1.5 GB YouTube-style 1080p video (~2 Mbit/s); a
# VMAF guard that raised the bitrate on busy footage still ended at 49%
# (1.6 GB -> 817 MB). The size is now firm; quality comes from spending
# it well instead.
_COMPRESS_TARGET_SHARE = 0.19
# Rate control: one-pass average bitrate (ABR), peaks up to twice the
# average. At the same size it scored as well as two passes (film-like
# grainy, panning 1080p: VMAF 88.7 vs 88.4 two-pass, 86.2 with the old
# CRF 23 + cap, which left part of the budget unused) at no extra time.
# Keeping 1080p beat 720p / 540p at that size on every clip measured.
_COMPRESS_PEAK_FACTOR = 2
# Only when the source's bitrate is unknown (no size target possible).
_COMPRESS_FALLBACK_CRF = "23"
# Never below this, whatever the target says (low enough for a 540p
# picture compressed a second time).
_COMPRESS_MIN_KBPS = 60
# Well inside H.264 Main@4.0 (20 Mbit/s), which car players expect for 1080p.
_COMPRESS_MAX_KBPS = _FHD_MAXRATE_KBPS
# Sound: AAC-LC stereo (car rule). 64 kbit/s when the whole target is
# small (sound would otherwise eat a fifth of it), else 96.
_COMPRESS_AUDIO_KBPS = 96
_COMPRESS_LEAN_AUDIO_KBPS = 64
_COMPRESS_LEAN_AUDIO_BELOW_KBPS = 1200  # whole-file target, kbit/s

# "Maximum" compression (its own button): ~90% smaller. Measured at that
# size (VMAF; 80% for comparison): screen recording 90.6 (96.5), motion
# graphics 92.7 (96.0), YouTube-style 85.0 (94.0), film-like 71.5 (88.7).
# Busy footage is starved at 1080p there and looks better smaller
# (film-like: 720p 77.2, 540p 78.3) while easy footage loses detail when
# shrunk (screen: 720p 85.2), so the car format picks the size per video
# (``compress_side``). Sound 48 kbit/s AAC-LC stereo.
_COMPRESS_MAX_SHARE = 0.09
_COMPRESS_MAX_AUDIO_KBPS = 48
# Long-side boxes tried (1080p, 720p, 540p in landscape or portrait),
# and the VMAF lead a smaller size needs to win (it loses fine detail).
_COMPRESS_MAX_SIDES = (_CAR_MAX_SIDE, 1280, 960)
_COMPRESS_MAX_SIDE_MARGIN = 2.0

# "Compress again" (a button under each compressed result) re-encodes
# the ORIGINAL video to a smaller size target (``share``), never the
# result itself: compressing a compressed file stacks the losses. Measured
# (VMAF against the original): YouTube-style 80% then 70% more = 94%
# smaller at 68.5, while the original once at 91% scored 81.7; a film-like
# clip 56.4 (two rounds, 94%) vs 75.4 (once, 91%). Sound 48 kbit/s, and
# the car format picks the picture size per video (``compress_side``).
# A compression that would save less than this share of the video bitrate
# (a clip that is already compressed) is skipped: re-encoding it again cost visible quality (SSIM 0.975 ->
# 0.961 -> 0.953 over three passes) for only ~3% smaller files each time.
_COMPRESS_MIN_SAVING = 0.15

# Keep only the tail of ffmpeg's stderr in error messages / logs.
_STDERR_TAIL_CHARS = 600


class VideoSpeedError(RuntimeError):
    """Raised when a video cannot be re-timed into a sendable file."""


@lru_cache(maxsize=1)
def _ffmpeg_exe() -> str:
    """Locate a runnable ffmpeg binary (cached per process)."""
    system = shutil.which("ffmpeg")
    if system:
        return system

    try:
        import imageio_ffmpeg
    except ImportError as exc:
        raise VideoSpeedError("ffmpeg is not available on this host") from exc

    bundled = imageio_ffmpeg.get_ffmpeg_exe()
    if os.access(bundled, os.X_OK):
        return bundled

    # Serverless bundles are read-only and may lose the executable bit;
    # copy the binary somewhere writable and mark it executable there.
    copy = Path(tempfile.gettempdir()) / "ffmpeg-bundled"
    if not copy.exists():
        shutil.copyfile(bundled, copy)
    copy.chmod(copy.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(copy)


@dataclass(frozen=True)
class VideoProbe:
    """What ffmpeg reports about a file's first video stream."""

    duration: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    bitrate_kbps: int = 0  # whole file
    has_audio: bool = False
    # Everything that must match for clips to be joined without
    # re-encoding: video codec/profile/pixel format/size/rate/rotation
    # and audio codec/rate/layout.
    signature: str = ""
    video_codec: str = ""
    # "smpte2084" (HDR10 / Dolby Vision) or "arib-std-b67" (HLG, iPhone
    # default) for HDR sources; "" for SDR.
    hdr_transfer: str = ""
    # The stream's nominal frame rate ("60 tbr"). Phones record variable
    # frame rate: a "60 fps" video that dropped frames averages 53.33.
    nominal_fps: float = 0.0


@dataclass
class EncodePlan:
    """How one speed / compress job re-encodes a source, stream by stream.

    The same plan runs either as one ffmpeg pass (``_run_plan``) or split
    into time chunks encoded on several machines at once and joined
    without re-encoding (``services.video_chunks``). ``vf`` turns the
    source frames (timestamps starting at 0) into constant-rate output
    frames at ``rate``; the video and audio settings are kept apart so
    chunks can encode the picture only and the sound once.
    """

    vf: str
    rate: str  # output frame rate, "num/den"
    vcodec: list[str]
    af: str  # audio filters ("" = none)
    acodec: list[str]
    speed: float = 1.0
    preset: str = "superfast"
    out_pixels: int = 0  # output picture size, for workload estimates
    copy_source: bool = False  # compression would not help: keep the source


_DURATION_RE = re.compile(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)")
_BITRATE_RE = re.compile(r"Duration:.*?bitrate: (\d+) kb/s")
_VIDEO_LINE_RE = re.compile(r"Stream #\S+.*?: Video: (.*)")
_SIZE_RE = re.compile(r"[ ,](\d{2,5})x(\d{2,5})(?=[ ,\[]|$)")
_FPS_RE = re.compile(r"([\d.]+) fps")
_TBR_RE = re.compile(r"([\d.]+) tbr")
_AUDIO_LINE_RE = re.compile(r"Stream #\S+.*?: Audio:")

_CODEC_RE = re.compile(r"^(\w+)(?: \(([^)]*)\))?")
_PIX_FMT_RE = re.compile(r", ((?:yuv|yuvj|nv|gray|rgb|bgr|p0)\w*)")
_ROTATION_RE = re.compile(r"rotation of (-?[\d.]+)")
_HDR_RE = re.compile(r"\b(smpte2084|arib-std-b67)\b")
_AUDIO_FORMAT_RE = re.compile(r"Stream #\S+.*?: Audio: (\w+).*?, (\d+) Hz, ([^,]+)")

# Merge: cross-fade length (capped to a third of the shorter clip).
_MERGE_FADE_SECONDS = 1
MERGE_CAR, MERGE_ORIGINAL, MERGE_LOSSLESS = "car", "original", "lossless"

# Common camera / phone frame rates; a measured average snaps to the
# nearest one so NTSC rates stay exact (30000/1001, not 29.97).
_STANDARD_RATES = tuple(
    Fraction(n, d)
    for n, d in (
        (24000, 1001), (24, 1), (25, 1), (30000, 1001), (30, 1), (48, 1), (50, 1),
        (60000, 1001), (60, 1), (90, 1), (100, 1), (120000, 1001), (120, 1), (240, 1),
    )
)  # fmt: skip
_FHD_PIXELS = 1920 * 1080
# Original quality: visually lossless H.264 (CRF 16 ≈ indistinguishable
# from the source) with the slower, more efficient "slow" preset.
_ORIGINAL_CRF = "16"
_ORIGINAL_PRESET = "slow"
# Original-quality speed changes: "veryfast" at the same CRF 16 encodes
# ~10× faster than "slow" with practically the same picture (SSIM 0.971
# vs 0.972 on a 1080p60 test); the file is only slightly larger.
_ORIGINAL_SPEED_PRESET = "veryfast"
# Compression (both qualities): "medium". It squeezes a quarter of the
# source's bitrate into a clearly cleaner picture than the fast presets
# (SSIM at 25% of a 5 Mbit/s 1080p source: superfast < veryfast 0.928 <
# faster 0.937 < medium 0.946), for ~2x the encoder time of "veryfast".
_COMPRESS_PRESET = "medium"
# Very long videos fall back to quicker presets so the job still finishes
# inside the ffmpeg timeout (VIDEO_SPEED_TIMEOUT_SECONDS, 110 min) on a
# small CI runner. Thresholds are in "1080p30 seconds" of output
# (duration x frame-rate / 30 x pixels / 1080p); medium:faster:veryfast
# encode time is ~2 : 1.6 : 1.
_COMPRESS_LONG_PRESETS = ((5400, "veryfast"), (2700, "faster"))
# x264 tuning for strong compression (a quarter of the source bitrate):
# a slightly stronger deblocking filter and less psycho-visual "grain"
# (psy-rd) and adaptive-quantisation strength. At this bitrate the
# defaults spend bits keeping noise sharp and leave visible blocks in
# motion. Measured at the same size (~24.5% of the source), 2 threads:
# medium VMAF 61.1 -> 62.8 and 36.3 -> 40.5 (hard clip), SSIM 0.9465 ->
# 0.9474 and 0.9224 -> 0.9243, with ~10% less CPU. "faster" also gets a
# finer subpixel search (subme=7): then it matches untuned medium (VMAF
# 61.9 / 39.2) with ~20% less CPU, instead of 55.6 / 28.8.
_COMPRESS_TUNING = "deblock=1,1:psy-rd=0.4,0:aq-strength=0.6"
# Keyframe interval for compression: 10 s (x264 still adds one at every
# scene cut). Every 2 s, the keyframes alone took ~61% of the picture's
# bits at the 80% target, starving the frames between them: hands and
# faces froze and then jumped ("like 3 frames per second"). Measured on a
# real 1080p talk (people gesturing, 3 min) at the same size, VMAF:
# 80% 73.6 -> 82.4, maximum (720p) 54.1 -> 68.3, (540p) 54.9 -> 65.6.
# Other tuning added at most ~1 point (aq-mode=3 +0.3, slow +0.7 for ~27%
# more time, denoise 0); 20 s gained only +0.7 and makes seeking coarse.
_COMPRESS_KEYINT_SECONDS = 10
_COMPRESS_PRESET_TUNING = {"faster": "subme=7:"}
_ORIGINAL_AUDIO_KBPS = 256
# Speed changes: the video bitrate never exceeds the source's own video
# bitrate (its total minus this audio estimate). CRF alone ignores the
# source, and the fast presets spend far more bits than the source's
# encoder did, so a 1.5x clip came out ~2x (car) to ~3.4x (original) the
# size of the longer source. With the cap, the result shrinks with the
# speed (about source size / speed); the extra frames a speed-up drops
# leave each remaining frame more bits than the source had.
_SOURCE_AUDIO_KBPS_ESTIMATE = 128
_SPEED_MIN_KBPS = 300


async def probe(path: Path) -> VideoProbe:
    """Read duration, size, frame rate and bitrate from ``ffmpeg -i``.

    The bundled ffmpeg has no ffprobe, so this parses the input summary
    ffmpeg prints before failing for lack of an output (expected).
    Unknown values stay 0.
    """
    process = await asyncio.create_subprocess_exec(
        _ffmpeg_exe(),
        "-hide_banner",
        "-i",
        str(path),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await process.communicate()
    return _parse_probe(stderr.decode("utf-8", "replace"))


def _parse_probe(text: str) -> VideoProbe:
    duration = 0.0
    if match := _DURATION_RE.search(text):
        hours, minutes, seconds = match.groups()
        duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    bitrate = int(match.group(1)) if (match := _BITRATE_RE.search(text)) else 0

    width = height = 0
    fps = nominal_fps = 0.0
    if video := _VIDEO_LINE_RE.search(text):
        line = video.group(1)
        if size := _SIZE_RE.search(line):
            width, height = int(size.group(1)), int(size.group(2))
        if rate := _FPS_RE.search(line):
            fps = float(rate.group(1))
        if rate := _TBR_RE.search(line):
            nominal_fps = float(rate.group(1))
        # Phones store portrait video as landscape + a rotation flag, and
        # ffmpeg auto-rotates when encoding: report the displayed shape.
        if re.search(r"rotation of -?(90|270)", text):
            width, height = height, width
    has_audio = bool(_AUDIO_LINE_RE.search(text))

    codec = profile = pix_fmt = ""
    if video:
        line = video.group(1)
        if match := _CODEC_RE.search(line):
            codec, profile = match.group(1), match.group(2) or ""
        if match := _PIX_FMT_RE.search(line):
            pix_fmt = match.group(1)
    rotation = match.group(1) if (match := _ROTATION_RE.search(text)) else "0"
    hdr = (match.group(1) if (match := _HDR_RE.search(video.group(1))) else "") if video else ""
    audio = _AUDIO_FORMAT_RE.search(text)
    audio_sig = "|".join(audio.groups()) if audio else "none"
    signature = "|".join(
        (codec, profile, pix_fmt, f"{width}x{height}", f"{fps:.2f}", rotation, audio_sig)
    )
    return VideoProbe(
        duration,
        width,
        height,
        fps,
        bitrate,
        has_audio=has_audio,
        signature=signature,
        video_codec=codec,
        hdr_transfer=hdr,
        nominal_fps=nominal_fps,
    )


@lru_cache(maxsize=1)
def _has_zscale() -> bool:
    """Whether this ffmpeg build has ``zscale`` (libzimg) for HDR → SDR."""
    import subprocess

    try:
        out = subprocess.run(
            [_ffmpeg_exe(), "-hide_banner", "-filters"],
            capture_output=True, text=True, timeout=30, check=False,
        ).stdout  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(re.search(r"\szscale\s", out))


def _sdr_filter(info: VideoProbe) -> str:
    """Filters (with a trailing comma) that turn HDR into normal SDR video.

    Phones record HDR (iPhone: 10-bit HLG) by default. Squeezed into
    8-bit yuv420p untouched and still tagged BT.2020, it plays with
    washed-out, wrong colours on car screens, TVs and most phones. This
    converts it to BT.709 SDR. Empty for SDR sources (or without zscale).

    HLG is designed to be shown on SDR screens, so a direct conversion
    keeps it as bright and true as the source (SSIM 0.984 against the
    SDR original in tests; "hable" tone mapping came out far too dark).
    HDR10 (PQ) highlights go far above SDR white, so they are rolled off
    with "mobius", which keeps mid-tones at the source's brightness.
    """
    if not info.hdr_transfer or not _has_zscale():
        return ""
    source = f"zscale=tin={info.hdr_transfer}:min=bt2020nc:pin=bt2020:rin=tv"
    if info.hdr_transfer == "arib-std-b67":
        return f"{source}:t=bt709:m=bt709:p=bt709:r=tv:npl=100,format=yuv420p,"
    return (
        f"{source}:t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
        "tonemap=tonemap=mobius:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p,"
    )


def _sdr_tags(info: VideoProbe) -> list[str]:
    """Tag tone-mapped output as BT.709 (not the source's BT.2020)."""
    if not _sdr_filter(info):
        return []
    return ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]


def _exact_rate(fps: float) -> Fraction:
    """``fps`` as an exact rational, snapped to a standard rate when close."""
    if fps <= 0:
        return Fraction(_CAR_MAX_FPS)
    nearest = min(_STANDARD_RATES, key=lambda rate: abs(float(rate) - fps))
    if abs(float(nearest) - fps) <= fps * 0.03:
        return nearest
    return Fraction(fps).limit_denominator(1001)


def _source_rate(info: VideoProbe) -> Fraction:
    """The source's own frame rate, for original-quality output.

    Its nominal rate (a 60 fps phone video that averages 53.33 because it
    dropped frames stays 60: no frames are thrown away), unless that is
    implausible (some containers report a timebase-like tbr).
    """
    nominal = info.nominal_fps
    if info.fps > 0 and info.fps * 0.99 <= nominal <= min(info.fps * 2.5, 120):
        return _exact_rate(nominal)
    return _exact_rate(info.fps)


def _hevc_tag(info: VideoProbe) -> list[str]:
    """Tag copied HEVC as ``hvc1`` so Apple devices play the MP4."""
    return ["-tag:v", "hvc1"] if info.video_codec == "hevc" else []


def _original_codec_args(preset: str = _ORIGINAL_PRESET) -> list[str]:
    """Visually lossless H.264 High + AAC 256k, keeping size and frame rate."""
    return [
        "-c:v", "libx264",
        "-preset", preset,
        "-crf", _ORIGINAL_CRF,
        "-profile:v", "high",
        "-pix_fmt", "yuv420p",
        # A keyframe every 2 s: a later lossless trim of this output then
        # starts at most 2 s early (x264's default allows ~8 s at 30 fps).
        "-force_key_frames", "expr:gte(t,n_forced*2)",
        "-c:a", "aac",
        "-b:a", f"{_ORIGINAL_AUDIO_KBPS}k",
        "-movflags", "+faststart",
    ]  # fmt: skip


class VideoSpeedService:
    """Re-time, trim, compress or merge local video files.

    Every method takes ``original``: ``False`` (default) writes the car /
    USB format (exactly 30 fps, H.264 Main, ≤1080p); ``True`` keeps the
    source's resolution and frame rate and never lowers its quality (see
    the module docstring).
    """

    async def change_speed(
        self, src: Path, dest: Path, speed: float, original: bool = False
    ) -> int:
        """Write ``src`` played at ``speed``× into ``dest``; return its size.

        Original quality keeps the source's resolution and frame rate
        (the extra frames a speed-up creates are dropped back to the
        source rate) and encodes visually lossless (CRF 16, ``veryfast``:
        ~10× quicker than ``slow`` for the same picture).

        Raises ``VideoSpeedError`` on an unsupported speed or an ffmpeg
        failure or timeout. Upload-size limits are the caller's concern.
        """
        plan = speed_plan(await probe(src), src, speed, original)
        await _run_plan(src, dest, plan)
        return dest.stat().st_size

    async def trim(
        self, src: Path, dest: Path, start: int, end: int, original: bool = False
    ) -> int:
        """Write the ``start``–``end`` (seconds) part of ``src`` into ``dest``.

        Car format re-encodes, which also makes the cut frame-accurate;
        its bitrate is capped at the source's, so trimming a clip the bot
        already processed does not inflate it (it doubled before).
        Original quality copies the streams untouched (no re-encoding at
        all, so not a single pixel changes); the cut then starts on the
        keyframe at or just before ``start``. Should copying fail (a
        container MP4 cannot hold), it re-encodes visually lossless.
        """
        if not 0 <= start < end:
            raise VideoSpeedError(f"invalid range {start}-{end}")
        info = await probe(src)
        if original:
            try:
                await _run(
                    [
                        _ffmpeg_exe(),
                        "-hide_banner",
                        "-loglevel", "error",
                        "-y",
                        "-ss", str(start),
                        "-i", str(src),
                        "-t", str(end - start),
                        "-map", "0:v:0",
                        "-map", "0:a:0?",
                        "-c", "copy",
                        "-map_metadata", "0",
                        "-avoid_negative_ts", "make_zero",
                        *_hevc_tag(info),
                        "-movflags", "+faststart",
                        str(dest),
                    ]
                )  # fmt: skip
                if (await probe(dest)).duration > 0:
                    return dest.stat().st_size
            except VideoSpeedError as exc:
                logger.warning("Lossless trim failed, re-encoding instead: %s", exc)
            encode = _original_codec_args()
        else:
            encode = _car_encode_args(info, max_kbps=_source_video_kbps(info, src))
        cmd = [
            _ffmpeg_exe(),
            "-hide_banner",
            "-loglevel", "error",
            "-y",
            "-ss", str(start),
            "-i", str(src),
            "-t", str(end - start),
            "-map", "0:v:0?",
            "-map", "0:a:0?",
            *encode,
            str(dest),
        ]  # fmt: skip
        await _run(cmd)
        return dest.stat().st_size

    async def cut(self, src: Path, dest: Path, start: int, end: int) -> None:
        """Copy the ``start``–``end`` part of ``src`` into ``dest``, losslessly.

        The first step of a combined job (trim + speed and/or compress):
        cutting first means the encode only handles the part that is
        kept, and copying takes seconds and loses nothing. The streams are
        copied from the keyframe before ``start``; the MP4 edit list
        makes every decoder (the next encode included) start exactly at
        ``start``, frame for frame as an accurate seek. Not for sending
        to users: some players ignore edit lists. Falls back to a
        visually lossless re-encode if the streams cannot be copied.
        """
        if not 0 <= start < end:
            raise VideoSpeedError(f"invalid range {start}-{end}")
        window = ["-ss", str(start), "-i", str(src), "-t", str(end - start),
                  "-map", "0:v:0", "-map", "0:a:0?"]  # fmt: skip
        base = [_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", *window]
        try:
            await _run([*base, "-c", "copy", *_hevc_tag(await probe(src)), str(dest)])
            if (await probe(dest)).duration > 0:
                return
        except VideoSpeedError as exc:
            logger.warning("Lossless cut failed, re-encoding instead: %s", exc)
        await _run([*base, *_original_codec_args(_ORIGINAL_SPEED_PRESET), str(dest)])

    async def compress(
        self,
        src: Path,
        dest: Path,
        original: bool = False,
        maximum: bool = False,
        share: float = 0.0,
        speed: float = 1.0,
        smart: bool = False,
    ) -> int:
        """Write a smaller, visually close copy of ``src`` into ``dest``.

        - Picture (car format): same resolution up to 1080p (larger is
          scaled down), exactly 30 fps (car screens need it, see
          CLAUDE.md), H.264 Main yuv420p, x264 ``medium`` (``faster`` /
          ``veryfast`` for very long videos, to finish in time).
        - Picture (original): the source's own resolution and frame rate
          (nothing scaled or dropped), H.264 High.
        - HDR (phone default) is tone-mapped to normal SDR colours.
        - Size: one-pass average bitrate set so the whole file is ~19-20%
          of the source (~80% smaller), peaks up to twice that; never
          above the source's own video bitrate, and at most 8 Mbit/s at
          1080p (scaled with the picture size above it).
        - Already compressed (even the target would save under 15%):
          returned as it is, since every re-encode costs quality. Car
          format only when the source already meets the car rules
          (``_is_car_ready``).
        - ``maximum``: ~90% smaller instead (~9% of the source), and in
          the car format the picture size that looks best at that size
          (1080p, 720p or 540p, ``compress_side``); sound 48 kbit/s.
        - ``share``: an explicit size target (share of the source file),
          for "compress again"; sound 48 kbit/s, size picked as above.
        - ``speed``: also play it ``speed``× faster in the same encode
          (combined jobs), at the same bitrate.
        - ``smart``: the smallest size whose picture still scores VMAF 90
          (``smart_crf``), at the source's resolution (car: up to 1080p).
        - Audio: AAC-LC stereo 44.1 kHz, 96 kbit/s (64 for small targets),
          kept locked to the source's timestamps (``aresample=async``) so
          gaps or clock drift in phone recordings never put it out of sync.

        Returns the output size; raises ``VideoSpeedError`` on failure.
        """
        info = await probe(src)
        side = 0
        choice = await smart_crf(src, info, original, speed) if smart else None
        if (maximum or share) and not original and not smart:
            side = await compress_side(src, info, maximum, share, speed)
        plan = compress_plan(
            info,
            src,
            original,
            maximum=maximum,
            share=share,
            side=side,
            speed=speed,
            crf=choice.crf if choice else 0.0,
            kbps_hint=choice.kbps if choice else 0,
        )
        if plan.copy_source:
            # Already as small as it can get without visible loss:
            # hand back the source untouched (caption: no saving).
            logger.info("Compression skipped: source is already compressed")
            shutil.copyfile(src, dest)
        else:
            await _run_plan(src, dest, plan)
        return dest.stat().st_size

    async def merge(self, sources: list[Path], dest: Path, mode: str = MERGE_CAR) -> MergeOutcome:
        """Join ``sources`` in order into ``dest``.

        ``mode``:

        - ``MERGE_CAR``: fitted into one canvas (largest clip, ≤1080p),
          exactly 30 fps, cross-fades, H.264 Main at CRF 18 ``medium``.
        - ``MERGE_ORIGINAL``: same cross-fades, but the canvas is the
          largest clip at full size, the frame rate the highest of the
          clips (no frame of any clip is dropped), and the encode is
          visually lossless (H.264 High, CRF 16, ``slow``, AAC 256k).
        - ``MERGE_LOSSLESS``: no transition and no re-encoding at all;
          the streams are joined bit for bit. Only possible when every
          clip has the same format (codec, profile, size, frame rate,
          audio); otherwise it falls back to ``MERGE_ORIGINAL`` without
          transitions, and ``MergeOutcome.copied`` is ``False``.

        Clips without sound get silence. Raises ``VideoSpeedError``.
        """
        if len(sources) < 2:
            raise VideoSpeedError("merge needs at least two clips")
        if mode not in (MERGE_CAR, MERGE_ORIGINAL, MERGE_LOSSLESS):
            raise VideoSpeedError(f"unknown merge mode {mode!r}")
        infos = [await probe(src) for src in sources]
        for i, info in enumerate(infos):
            if info.duration <= 0 or not info.width or not info.height:
                raise VideoSpeedError(f"clip {i + 1} has no readable video")

        if mode == MERGE_LOSSLESS:
            if len({info.signature for info in infos}) == 1:
                try:
                    await _concat_copy(sources, infos, dest)
                    return MergeOutcome(dest.stat().st_size, copied=True)
                except VideoSpeedError as exc:
                    logger.warning("Lossless merge failed, re-encoding instead: %s", exc)
            else:
                logger.info("Clips differ in format; merging at original quality instead")

        if mode == MERGE_CAR:
            width, height = max((_output_size(info) for info in infos), key=lambda s: s[0] * s[1])
            rate, sample_rate = Fraction(_CAR_MAX_FPS), 44100
            scale_flags = ""
            encode = _car_codec_args(min(width, height), crf="18", preset="medium")
        else:
            width, height = max(
                ((i.width - i.width % 2, i.height - i.height % 2) for i in infos),
                key=lambda s: s[0] * s[1],
            )
            rate = max(_source_rate(info) for info in infos)
            sample_rate = 48000
            scale_flags = ":flags=lanczos"
            encode = _original_codec_args()

        graph = _merge_graph(
            infos,
            width,
            height,
            rate,
            sample_rate,
            scale_flags=scale_flags,
            fade=mode != MERGE_LOSSLESS,
        )
        cmd = [_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y"]
        for src in sources:
            cmd += ["-i", str(src)]
        cmd += ["-filter_complex", graph, "-map", "[v]", "-map", "[a]", *encode, str(dest)]
        await _run(cmd)
        return MergeOutcome(dest.stat().st_size, copied=False)


class MergeOutcome(NamedTuple):
    size: int
    copied: bool  # joined bit for bit, without re-encoding


async def _concat_copy(sources: list[Path], infos: list[VideoProbe], dest: Path) -> None:
    """Join same-format clips without re-encoding (concat demuxer)."""
    listing = dest.with_suffix(".txt")
    listing.write_text(
        "".join("file '{}'\n".format(str(src).replace("'", "'\\''")) for src in sources),
        encoding="utf-8",
    )
    try:
        await _run(
            [
                _ffmpeg_exe(),
                "-hide_banner",
                "-loglevel", "error",
                "-y",
                "-f", "concat",
                "-safe", "0",
                "-i", str(listing),
                "-map", "0:v:0",
                "-map", "0:a:0?",
                "-c", "copy",
                *_hevc_tag(infos[0]),
                "-movflags", "+faststart",
                str(dest),
            ]
        )  # fmt: skip
    finally:
        listing.unlink(missing_ok=True)
    expected = sum(info.duration for info in infos)
    got = (await probe(dest)).duration
    if abs(got - expected) > 1 + 0.5 * len(infos):
        raise VideoSpeedError(f"joined length {got:.1f}s, expected {expected:.1f}s")


def _merge_graph(
    infos: list[VideoProbe],
    width: int,
    height: int,
    rate: Fraction,
    sample_rate: int,
    scale_flags: str = "",
    fade: bool = True,
) -> str:
    """filter_complex joining every input into [v]/[a].

    Each clip is fitted into the canvas, set to ``rate`` and cut to an
    exact frame count (audio to the matching sample count), so the
    cross-fade offsets line up exactly. ``fade=False`` butts the clips
    together with the concat filter instead.

    Sync: a clip's picture and sound often start at different times
    (phones; earlier edits). Both are aligned to the clip's own start
    (time 0 = its earliest stream, as a player plays it), never each to
    its own first timestamp: ``fps``'s ``start_time=0`` repeats the first
    picture until a late picture begins, and ``aresample``'s
    ``first_pts=0`` puts silence before late sound (``async=1`` also
    fills gaps inside the sound). Resetting each stream separately moved
    the sound of a clip whose sound started 0.3 s late 0.3 s early.
    """
    fit = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease:"
        f"force_divisible_by=2{scale_flags},"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,format=yuv420p"
    )
    fps = f"{rate.numerator}/{rate.denominator}"

    def samples(frame_count: int) -> int:
        return round(frame_count * sample_rate / rate)

    parts: list[str] = []
    frames: list[int] = []
    for i, info in enumerate(infos):
        count = math.floor(info.duration * rate)
        if count < 3:
            raise VideoSpeedError(f"clip {i + 1} is too short to merge")
        frames.append(count)
        parts.append(
            f"[{i}:v:0]fps={fps}:start_time=0,{fit},tpad=stop_mode=clone:stop_duration=5,"
            f"trim=end_frame={count},setpts=PTS-STARTPTS,fps={fps}[v{i}]"
        )
        if info.has_audio:
            parts.append(
                f"[{i}:a:0]aresample={sample_rate}:async=1:first_pts=0,"
                f"aformat=sample_rates={sample_rate}:channel_layouts=stereo:"
                f"sample_fmts=fltp,apad,atrim=end_sample={samples(count)},"
                f"asetpts=PTS-STARTPTS[a{i}]"
            )
        else:
            parts.append(
                f"anullsrc=r={sample_rate}:cl=stereo,atrim=end_sample={samples(count)},"
                f"aformat=sample_fmts=fltp[a{i}]"
            )

    if not fade:
        pairs = "".join(f"[v{i}][a{i}]" for i in range(len(infos)))
        parts.append(f"{pairs}concat=n={len(infos)}:v=1:a=1[v][a]")
        return ";".join(parts)

    video, audio, total = "v0", "a0", frames[0]
    for k in range(1, len(infos)):
        length = max(1, min(round(_MERGE_FADE_SECONDS * rate), frames[k - 1] // 3, frames[k] // 3))
        last = k == len(infos) - 1
        out_v, out_a = ("v", "a") if last else (f"x{k}", f"y{k}")
        parts.append(
            f"[{video}][v{k}]xfade=transition=fade:duration={float(length / rate):.6f}:"
            f"offset={float((total - length) / rate):.6f}[{out_v}]"
        )
        parts.append(f"[{audio}][a{k}]acrossfade=ns={samples(length)}:c1=tri:c2=tri[{out_a}]")
        video, audio, total = out_v, out_a, total + frames[k] - length
    return ";".join(parts)


def _output_size(info: VideoProbe, side: int = _CAR_MAX_SIDE) -> tuple[int, int]:
    """Picture size after ``_car_scale(side)`` (even, never upscaled)."""
    width, height = info.width, info.height
    long_side = max(width, height)
    if long_side > side:
        width = width * side // long_side
        height = height * side // long_side
    return width - width % 2, height - height % 2


def _output_short_side(info: VideoProbe, side: int = _CAR_MAX_SIDE) -> int:
    """Short side of the picture after ``_car_scale(side)`` (0 when unknown)."""
    long_side, short_side = max(info.width, info.height), min(info.width, info.height)
    if long_side > side:
        short_side = short_side * side // long_side
    return short_side


def _is_car_ready(info: VideoProbe) -> bool:
    """Whether the file already meets the car rules (see CLAUDE.md).

    H.264 Main (or Constrained Baseline) yuv420p, 30 fps, at most 1080p,
    and AAC 44.1 kHz stereo (or no audio), as the bot's own output is.
    """
    codec, profile, pix_fmt, _size, fps, *_rest = info.signature.split("|") + [""] * 7
    audio = info.signature.split("|")[6:]
    audio_ok = not info.has_audio or (
        len(audio) == 3 and audio[0] == "aac" and audio[1] == "44100" and audio[2] == "stereo"
    )
    return (
        codec == "h264"
        and profile in ("Main", "Constrained Baseline")
        and pix_fmt == "yuv420p"
        and abs(info.fps - _CAR_MAX_FPS) < 0.01
        and max(info.width, info.height) <= _CAR_MAX_SIDE
        and min(info.width, info.height) <= 1080
        and audio_ok
    )


def _source_video_kbps(info: VideoProbe, src: Path) -> int:
    """The source's video bitrate in kbit/s (0 when unknown)."""
    total = info.bitrate_kbps
    if not total and info.duration:
        total = int(src.stat().st_size * 8 / 1000 / info.duration)
    if not total:
        return 0
    audio = _SOURCE_AUDIO_KBPS_ESTIMATE if info.has_audio else 0
    return max(_SPEED_MIN_KBPS, total - audio)


def _car_encode_args(
    info: VideoProbe, video_prefix: str = "", audio_filter: str = "", max_kbps: int = 0
) -> list[str]:
    """ffmpeg output options for car / TV USB players.

    Exactly 30 fps, source resolution up to 1080p (never upscaled), even
    dimensions, square pixels; codec settings from ``_car_codec_args``.
    ``video_prefix`` / ``audio_filter`` add re-timing filters for speed
    changes; ``max_kbps`` (when set) lowers the video bitrate cap.
    """
    args = ["-vf", f"{video_prefix}fps={_CAR_MAX_FPS},{_CAR_SCALE},{_sdr_filter(info)}null"]
    if audio_filter:
        args += ["-af", audio_filter]
    codec = _car_codec_args(_output_short_side(info), max_kbps=max_kbps)
    return args + codec + _sdr_tags(info)


def _car_codec_args(
    short_side: int, crf: str = "23", preset: str = "superfast", max_kbps: int = 0
) -> list[str]:
    """H.264 Main yuv420p + AAC-LC stereo 44.1 kHz for car / TV USB players.

    Up to 720p uses Main@3.1 at ≤2.5 Mbit/s; larger (or unknown) outputs
    use Main@4.0 at ≤8 Mbit/s so 1080p keeps its detail.
    """
    if short_side and short_side <= _HD_SHORT_SIDE:
        maxrate, level = _SD_MAXRATE_KBPS, _SD_LEVEL
    else:
        maxrate, level = _FHD_MAXRATE_KBPS, _FHD_LEVEL
    if max_kbps:
        maxrate = min(maxrate, max_kbps)
    return [
        "-c:v", "libx264",
        "-preset", preset,
        "-crf", crf,
        "-maxrate", f"{maxrate}k",
        "-bufsize", f"{maxrate * 2}k",
        "-profile:v", "main",
        "-level", level,
        "-pix_fmt", "yuv420p",
        "-g", str(_CAR_MAX_FPS * 2),
        "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "44100",
        "-movflags", "+faststart",
    ]  # fmt: skip


def _split_codec(args: list[str]) -> tuple[list[str], list[str]]:
    """Split ``_car_codec_args`` / ``_original_codec_args`` into video and audio."""
    video: list[str] = []
    audio: list[str] = []
    target = video
    pairs = iter(args)
    for flag in pairs:
        value = next(pairs)
        if flag == "-movflags":
            continue  # the container flag is added once per output
        if flag.startswith(("-c:a", "-b:a", "-ac", "-ar")):
            audio += [flag, value]
        else:
            target += [flag, value]
    return video, audio


def speed_plan(info: VideoProbe, src: Path, speed: float, original: bool) -> EncodePlan:
    """The encode plan for ``speed``× (see ``VideoSpeedService.change_speed``)."""
    if not _MIN_SPEED <= speed <= _MAX_SPEED:
        raise VideoSpeedError(f"unsupported speed {speed}")
    factor = f"{speed:g}"
    # Scale the sound's timestamps like the picture's before atempo (which
    # keeps its first input timestamp): a source whose sound starts 0.25 s
    # after the picture must start it 0.25/speed s after, or it lags.
    tempo = f"asetpts=PTS/{factor},atempo={factor}"
    cap = _source_video_kbps(info, src)
    sdr = _sdr_filter(info)
    if original:
        rate = _source_rate(info)
        video, audio = _split_codec(_original_codec_args(_ORIGINAL_SPEED_PRESET))
        if cap:
            video += ["-maxrate", f"{cap}k", "-bufsize", f"{cap * 2}k"]
        return EncodePlan(
            vf=f"setpts=PTS/{factor},fps={rate},{sdr}null",
            rate=str(rate),
            vcodec=video + _sdr_tags(info),
            af=tempo,
            acodec=audio,
            speed=speed,
            preset=_ORIGINAL_SPEED_PRESET,
            out_pixels=info.width * info.height,
        )
    video, audio = _split_codec(_car_codec_args(_output_short_side(info), max_kbps=cap))
    out_w, out_h = _output_size(info)
    return EncodePlan(
        vf=f"setpts=PTS/{factor},fps={_CAR_MAX_FPS},{_CAR_SCALE},{sdr}null",
        rate=str(_CAR_MAX_FPS),
        vcodec=video + _sdr_tags(info),
        af=tempo,
        acodec=audio,
        speed=speed,
        preset="superfast",
        out_pixels=out_w * out_h,
    )


def compress_plan(
    info: VideoProbe,
    src: Path,
    original: bool,
    preset: str = "",
    constant_rate: bool = False,
    maximum: bool = False,
    share: float = 0.0,
    side: int = 0,
    speed: float = 1.0,
    crf: float = 0.0,
    kbps_hint: int = 0,
) -> EncodePlan:
    """The encode plan for a compression (see ``VideoSpeedService.compress``).

    ``preset`` overrides the x264 preset (by default ``medium``, quicker
    ones for very long videos on a single machine). ``constant_rate``
    makes original-quality output constant frame rate at the source's own
    rate, which chunked encoding needs; otherwise its frames pass through.
    ``maximum`` aims at ~90% smaller instead of ~80%; ``share`` (when
    set) is an explicit size target as a share of the source file ("compress
    again"); ``side`` caps the car format's long side (``compress_side``;
    0 = up to 1080p). ``speed`` also re-times it in the same encode
    (combined jobs) at the same bitrate, so the file is as small as
    speeding up and then compressing in two jobs, with a better picture
    (one encode, not two: film ×1.5 at max, VMAF 80.9 vs 67.9).
    ``crf`` (smart compression, ``smart_crf``) targets a quality instead of
    a size, capped at the source's own bitrate; ``kbps_hint`` is the
    bitrate its samples came to (for the sound and the "not worth it"
    check).
    """
    if not _MIN_SPEED <= speed <= _MAX_SPEED:
        raise VideoSpeedError(f"unsupported speed {speed}")
    side = side or _CAR_MAX_SIDE
    source_kbps = _source_video_kbps(info, src)
    sdr = _sdr_filter(info)
    rate = _source_rate(info)
    factor = f"{speed:g}"
    retime = f"setpts=PTS/{factor}," if speed != 1 else ""
    if original:
        pixels = info.width * info.height
        ceiling = max(_COMPRESS_MAX_KBPS, _COMPRESS_MAX_KBPS * pixels // _FHD_PIXELS)
        # A speed-up must drop the extra frames back to the source rate.
        vf = f"{retime}fps={rate},{sdr}null" if constant_rate or retime else f"{sdr}null"
        picture = [
            "-profile:v", "high",
            "-pix_fmt", "yuv420p",
            "-g", str(round(float(rate) * _COMPRESS_KEYINT_SECONDS)),
        ]  # fmt: skip
        out_pixels, out_fps = pixels, float(rate)
    else:
        short_side = _output_short_side(info, side)
        level = _SD_LEVEL if short_side and short_side <= _HD_SHORT_SIDE else _FHD_LEVEL
        ceiling = _COMPRESS_MAX_KBPS
        vf = f"{retime}fps={_CAR_MAX_FPS},{_car_scale(side)},{sdr}null"
        rate = Fraction(_CAR_MAX_FPS)
        picture = [
            "-profile:v", "main",
            "-level", level,
            "-pix_fmt", "yuv420p",
            "-g", str(_CAR_MAX_FPS * _COMPRESS_KEYINT_SECONDS),
        ]  # fmt: skip
        out_w, out_h = _output_size(info, side)
        out_pixels, out_fps = out_w * out_h, float(_CAR_MAX_FPS)
    if not preset:
        work = (
            info.duration
            / speed
            * out_fps
            / _CAR_MAX_FPS
            * (out_pixels or _FHD_PIXELS)
            / _FHD_PIXELS
        )
        preset = next(
            (name for limit, name in _COMPRESS_LONG_PRESETS if work > limit), _COMPRESS_PRESET
        )
    copy_source = False
    audio_kbps = _COMPRESS_AUDIO_KBPS
    # Unknown source bitrate: quality-targeted instead (CRF under the cap).
    rate_control = ["-crf", _COMPRESS_FALLBACK_CRF, "-maxrate", f"{ceiling}k",
                    "-bufsize", f"{ceiling * 2}k"]  # fmt: skip
    if source_kbps:
        # The size target: a share of the whole source file, sound included.
        total = _source_total_kbps(info, src)
        target = int(total * (share or _compress_share(maximum)))
        if crf:
            target = kbps_hint  # smart: the picture alone; sound as usual
        if maximum or share:
            audio_kbps = _COMPRESS_MAX_AUDIO_KBPS
        elif target < _COMPRESS_LEAN_AUDIO_BELOW_KBPS:
            audio_kbps = _COMPRESS_LEAN_AUDIO_KBPS
        sound = audio_kbps if info.has_audio else 0
        # Past this the saving is too small to be worth a re-encode.
        worth_it = int(source_kbps * (1 - _COMPRESS_MIN_SAVING))
        wanted = kbps_hint if crf else target - sound
        video_kbps = min(worth_it, max(_COMPRESS_MIN_KBPS, wanted))
        copy_source = (
            video_kbps >= worth_it and not sdr and not retime and (original or _is_car_ready(info))
        )
        video_kbps = min(video_kbps, ceiling)
        peak = min(ceiling, video_kbps * _COMPRESS_PEAK_FACTOR)
        rate_control = ["-b:v", f"{video_kbps}k", "-maxrate", f"{peak}k",
                        "-bufsize", f"{peak * 2}k"]  # fmt: skip
        if crf:
            # Quality-targeted, never above the source's own bitrate.
            cap = min(ceiling, source_kbps)
            crf -= _SMART_PRESET_CRF_SHIFT.get(preset, 0.0)
            rate_control = ["-crf", f"{crf:g}", "-maxrate", f"{cap}k",
                            "-bufsize", f"{cap * 2}k"]  # fmt: skip
    elif crf:
        rate_control[1] = f"{crf:g}"  # unknown source bitrate: the cap alone
    return EncodePlan(
        vf=vf,
        rate=str(rate),
        vcodec=[
            "-c:v",
            "libx264",
            "-preset",
            preset,
            *rate_control,
            "-x264-params",
            _COMPRESS_PRESET_TUNING.get(preset, "") + _COMPRESS_TUNING,
            *picture,
            *_sdr_tags(info),
        ],  # fmt: skip
        # Locked to the source's timestamps first, then re-timed like the
        # picture (see speed_plan).
        af="aresample=async=1" + (f",asetpts=PTS/{factor},atempo={factor}" if retime else ""),
        acodec=["-c:a", "aac", "-b:a", f"{audio_kbps}k", "-ac", "2", "-ar", "44100"],
        speed=speed,
        preset=preset,
        out_pixels=out_pixels,
        copy_source=copy_source,
    )


def _compress_share(maximum: bool) -> float:
    return _COMPRESS_MAX_SHARE if maximum else _COMPRESS_TARGET_SHARE


def _source_total_kbps(info: VideoProbe, src: Path) -> int:
    """The source file's whole bitrate (picture + sound), kbit/s."""
    if info.duration:
        return int(src.stat().st_size * 8 / 1000 / info.duration)
    return info.bitrate_kbps


async def compress_side(
    src: Path, info: VideoProbe, maximum: bool, share: float = 0.0, speed: float = 1.0
) -> int:
    """The car-format long side that looks best at this compression's size.

    For maximum compression and "compress again" (``share``): the size
    target is then so small that busy footage looks better smaller.

    Encodes a few short samples at each size (1080p, then 720p, then
    540p while the smaller one keeps winning) and scores them with VMAF
    against the source at full output size, upscaled the way a car screen
    would. A smaller size must lead by ``_COMPRESS_MAX_SIDE_MARGIN``.
    Measured once per file; 1080p when it cannot be measured. Uses the
    quicker "faster" preset: only the ranking matters here.
    """
    key = (str(src), src.stat().st_size, maximum, share, speed)
    if key in _SIDE_CACHE:
        return _SIDE_CACHE[key]
    full = _output_size(info)
    sides = [side for side in _COMPRESS_MAX_SIDES if side < max(full)]
    best_side, best = _CAR_MAX_SIDE, None
    options = {"preset": "faster", "maximum": maximum, "share": share, "speed": speed}
    reference = compress_plan(info, src, False, **options).vf
    for side in [_CAR_MAX_SIDE, *sides]:
        plan = compress_plan(info, src, False, side=side, **options)
        score = await sample_vmaf(src, info, plan, reference, full)
        logger.info("Compression at %d px: VMAF %s", side, score)
        if score is None:
            break
        if best is not None and score < best + _COMPRESS_MAX_SIDE_MARGIN:
            break  # smaller no longer helps
        best_side, best = side, score
    _SIDE_CACHE[key] = best_side
    return best_side


_SIDE_CACHE: dict[tuple, int] = {}

# Smart compression (its own button): the largest x264 CRF (smallest
# file) whose samples still score this VMAF, so the saving is as large as
# this video allows without visible loss (an efficient YouTube upload
# saves less, a bloated phone recording much more). CRF, not a bitrate:
# it keeps the quality even across the video and across chunks, and its
# samples need one pass instead of two (no rate control to settle).
SMART_VMAF = 90.0
_SMART_FIRST_CRF = 23.0
# VMAF lost per CRF step, roughly (for the first jump only).
_SMART_SLOPE = 1.0
_SMART_CRF_RANGE = (14.0, 40.0)
# Tries at most; stop once the passing and failing CRFs are this close.
_SMART_MAX_PROBES = 5
_SMART_CLOSE_ENOUGH = 1.0
# The CRF is found at "medium"; very long videos encode with quicker
# presets, which look worse at the same CRF. This much lower keeps the
# same VMAF (measured, 1080p talk at CRF 29: medium 91.1; faster 89.9,
# at 28 91.1; veryfast 86.2, at 25 91.4).
_SMART_PRESET_CRF_SHIFT = {"faster": 1.0, "veryfast": 3.5}


@dataclass(frozen=True)
class SmartChoice:
    """``smart_crf``'s answer: the CRF and the bitrate its samples came to."""

    crf: float
    kbps: int


async def smart_crf(
    src: Path, info: VideoProbe, original: bool, speed: float = 1.0
) -> SmartChoice | None:
    """The largest CRF whose samples reach ``SMART_VMAF``, or ``None``.

    Samples as ``compress_side`` (but one pass, at the final preset and
    settings), scored with VMAF at the output size. Interpolates the CRF
    (VMAF is close to linear in it). ``None`` when a sample failed (the
    caller then falls back to the usual 80% target).
    """
    key = (str(src), src.stat().st_size, original, speed)
    if key in _SMART_CACHE:
        return _SMART_CACHE[key]
    options = {"preset": _COMPRESS_PRESET, "constant_rate": True, "speed": speed}
    reference = compress_plan(info, src, original, **options).vf
    size = (info.width, info.height) if original else _output_size(info)
    lowest, highest = _SMART_CRF_RANGE
    probes: list[tuple[float, float, int]] = []  # (crf, score, kbps)
    crf = _SMART_FIRST_CRF
    for _ in range(_SMART_MAX_PROBES):
        crf = round(min(highest, max(lowest, crf)) * 2) / 2  # half steps
        plan = compress_plan(info, src, original, crf=crf, **options)
        result = await _sample_scores(src, info, plan, reference, size, two_pass=False)
        if result is None:
            return None
        score, kbps = result
        logger.info("Smart compression at CRF %g: VMAF %.1f, %d kbit/s", crf, score, kbps)
        probes.append((crf, score, kbps))
        passing = [p for p in probes if p[1] >= SMART_VMAF]
        failing = [p for p in probes if p[1] < SMART_VMAF]
        best = max(passing) if passing else None  # the largest passing CRF
        worst = min(failing) if failing else None  # the smallest failing CRF
        if best and worst:
            if worst[0] - best[0] <= _SMART_CLOSE_ENOUGH:
                break
            # Linear between the two scores, kept off the ends.
            t = (best[1] - SMART_VMAF) / max(0.1, best[1] - worst[1])
            crf = best[0] + min(0.75, max(0.25, t)) * (worst[0] - best[0])
        elif best:
            if crf >= highest:
                break
            crf += max(1.0, (score - SMART_VMAF) / _SMART_SLOPE)
        else:
            if crf <= lowest:
                break
            crf -= max(1.0, (SMART_VMAF - score) / _SMART_SLOPE)
    passing = [p for p in probes if p[1] >= SMART_VMAF]
    if passing:
        crf, _, kbps = max(passing)
    else:  # out of tries (or the floor): the closest one tried
        crf, _, kbps = min(probes)
    choice = SmartChoice(crf, kbps)
    _SMART_CACHE[key] = choice
    return choice


_SMART_CACHE: dict[tuple, SmartChoice | None] = {}

# Samples scored for the size choice: this many seconds each, at these
# points of the video (avoiding the very start and end: titles, credits).
# Encoded in two passes: short one-pass samples are starved while the
# rate control settles, which favours small sizes (a YouTube-style clip
# picked 720p from 3 s or 8 s one-pass samples although 1080p is better
# over the whole clip). 6 s two-pass samples ranked all four test clips
# like their full encodes, with the margin above.
_SAMPLE_SECONDS = 6.0
_SAMPLE_POINTS = (0.2, 0.5, 0.8)
_VMAF_RE = re.compile(r"VMAF score: ([\d.]+)")


async def sample_vmaf(
    src: Path, info: VideoProbe, plan: EncodePlan, reference_vf: str, size: tuple[int, int]
) -> float | None:
    """Mean VMAF of ``plan``'s picture over a few samples of ``src``.

    The reference is the source through ``reference_vf`` (frame rate,
    full output size, HDR -> SDR); the encode is scaled up to ``size``
    (bicubic, as a screen would) first, and the reference to exactly
    ``size`` (ffmpeg may round an odd side up rather than down). Samples
    are encoded in two passes. ``None`` if a sample failed.
    """
    result = await _sample_scores(src, info, plan, reference_vf, size, two_pass=True)
    return result[0] if result else None


async def _sample_scores(
    src: Path,
    info: VideoProbe,
    plan: EncodePlan,
    reference_vf: str,
    size: tuple[int, int],
    two_pass: bool,
) -> tuple[float, int] | None:
    """``sample_vmaf``'s mean score, plus the samples' bitrate in kbit/s.

    One pass is enough for quality-targeted (CRF) plans: there is no rate
    control to settle.
    """
    length = min(_SAMPLE_SECONDS, info.duration)
    points = _SAMPLE_POINTS if info.duration >= 30 else (0.5,)
    width, height = size
    scores = []
    bits = 0
    with tempfile.TemporaryDirectory(prefix="vmaf_") as tmp:
        for i, point in enumerate(points):
            start = f"{max(0.0, info.duration * point - length / 2):.3f}"
            sample = Path(tmp) / f"s{i}.mp4"
            cut = ["-ss", start, "-t", f"{length:.3f}", "-i", str(src)]
            encode = [_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", *cut,
                      "-map", "0:v:0", "-an", "-vf", plan.vf, *plan.vcodec,
                      "-passlogfile", str(Path(tmp) / f"p{i}")]  # fmt: skip
            try:
                if two_pass:
                    await _run([*encode, "-pass", "1", "-f", "null", "-"])
                    await _run([*encode, "-pass", "2", str(sample)])
                else:
                    await _run([*encode[:-2], str(sample)])  # no -passlogfile
            except VideoSpeedError:
                logger.warning("Could not encode a sample of %s", src, exc_info=True)
                return None
            text = await _run_cmd_output(
                [_ffmpeg_exe(), "-hide_banner", "-i", str(sample), *cut, "-lavfi",
                 f"[0:v]scale={width}:{height}:flags=bicubic,setsar=1,"
                 "setpts=PTS-STARTPTS,format=yuv420p[d];"
                 f"[1:v]{reference_vf},scale={width}:{height},setsar=1,"
                 "setpts=PTS-STARTPTS,format=yuv420p[r];"
                 f"[d][r]libvmaf=n_threads={os.cpu_count() or 2}",
                 "-f", "null", "-"]
            )  # fmt: skip
            match = _VMAF_RE.search(text)
            if not match:
                logger.warning("No VMAF score for %s: %s", src, text[-_STDERR_TAIL_CHARS:])
                return None
            scores.append(float(match.group(1)))
            bits += sample.stat().st_size * 8
    return sum(scores) / len(scores), int(bits / 1000 / (length * len(points) / plan.speed))


async def _run_plan(src: Path, dest: Path, plan: EncodePlan) -> None:
    """Encode ``src`` into ``dest`` in one ffmpeg pass following ``plan``."""
    cmd = [
        _ffmpeg_exe(),
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-i", str(src),
        # "?" keeps silent clips working.
        "-map", "0:v:0",
        "-map", "0:a:0?",
        "-vf", plan.vf,
        *(["-af", plan.af] if plan.af else []),
        *plan.vcodec,
        *plan.acodec,
        "-movflags", "+faststart",
        str(dest),
    ]  # fmt: skip
    await _run(cmd)


async def _run_cmd_output(cmd: list[str]) -> str:
    """Run ffmpeg for its log (e.g. ``showinfo``); return stderr, never raise."""
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await process.communicate()
    return stderr.decode("utf-8", "replace")


async def _run(cmd: list[str]) -> None:
    """Run ffmpeg with the job timeout; raise ``VideoSpeedError`` on failure."""
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(
            process.communicate(), timeout=VIDEO_SPEED_TIMEOUT_SECONDS
        )
    except (TimeoutError, asyncio.TimeoutError) as exc:
        process.kill()
        await process.wait()
        raise VideoSpeedError("ffmpeg timed out") from exc

    if process.returncode != 0:
        tail = stderr.decode("utf-8", "replace")[-_STDERR_TAIL_CHARS:]
        logger.error("ffmpeg failed (%d): %s", process.returncode, tail)
        raise VideoSpeedError(f"ffmpeg exited with code {process.returncode}")


video_speed_service = VideoSpeedService()
