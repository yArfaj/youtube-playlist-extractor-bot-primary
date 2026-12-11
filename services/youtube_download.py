"""Download one YouTube video as a Telegram-ready MP4 (H.264 + AAC, no re-encode).

YouTube bot-checks datacenter IPs (Vercel, GitHub Actions) far more than
home connections, so every download walks a ladder of **free** attempts
and stops at the first that works:

1. Through ``YTDLP_PROXY`` when set (``.github/workflows/speed.yml``
   sets it to a free Cloudflare WARP SOCKS proxy on the runner). Measured
   on GitHub runners: direct requests get "Sign in to confirm you're not
   a bot" (even with a PO token), the same requests through WARP pass.
2. Direct, with the latest yt-dlp and a JavaScript runtime (deno) for
   YouTube's player challenges — what works from a home connection.
3. With the requesting user's own cookies, if they ever uploaded some
   (``services.cookie_store``), first direct and then via the proxy.

Format: YouTube's own H.264 (avc1) picture and AAC (m4a) sound, joined
by a stream copy — no quality loss and seconds of work. Up to 1080p
(CLAUDE.md keeps 1080p), falling back to lower heights only when 1080p
would not fit Telegram's 2 GB limit.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# watch?v=, youtu.be/, shorts/, live/, embed/ and music.youtube.com.
_VIDEO_ID_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:[^\s#]*&)?v=|shorts/|live/|embed/|v/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})"
)
_WATCH_URL = "https://www.youtube.com/watch?v={}"

# YouTube's errors that mean "this host/session is being bot-checked":
# worth another rung of the ladder. Anything else (private, removed,
# members-only, age-gated…) fails the same way everywhere.
_BLOCK_MARKERS = (
    "sign in to confirm",
    "not a bot",
    "http error 403",
    "http error 429",
    "unable to download video data",
    "requested format is not available",
    "po token",
    "this content isn't available, try again later",
    "connection reset",
    "timed out",
)


class YouTubeDownloadError(RuntimeError):
    """The video could not be downloaded; ``blocked`` = YouTube refused the host."""

    def __init__(self, message: str, *, blocked: bool = False) -> None:
        super().__init__(message)
        self.blocked = blocked


@dataclass(frozen=True)
class DownloadedVideo:
    path: Path
    title: str
    duration: int
    width: int
    height: int
    method: str  # which rung of the ladder worked (for the logs)
    channel: str = ""
    details: dict | None = None  # see ``_details``: for the caption


def _details(info: dict) -> dict:
    """What was downloaded, for the caption: title, channel, streams (JSON-safe)."""
    picked = info.get("requested_formats") or [info]
    video = next((f for f in picked if f.get("vcodec") not in (None, "none")), {})
    audio = next((f for f in picked if f.get("acodec") not in (None, "none")), {})
    return {
        "title": info.get("title") or "",
        "channel": info.get("channel") or info.get("uploader") or "",
        "height": int(video.get("height") or info.get("height") or 0),
        "fps": round(video.get("fps") or info.get("fps") or 0),
        "vcodec": str(video.get("vcodec") or ""),
        "acodec": str(audio.get("acodec") or ""),
        "abr": round(audio.get("abr") or audio.get("tbr") or 0),
        "channels": int(audio.get("audio_channels") or 0),
        "language": str(audio.get("language") or ""),
    }


def extract_video_id(text: str) -> str | None:
    """The first YouTube video ID in ``text`` (a single video, not a playlist)."""
    match = _VIDEO_ID_RE.search(text or "")
    return match.group(1) if match else None


def watch_url(video_id: str) -> str:
    return _WATCH_URL.format(video_id)


# Highest picture height kept (CLAUDE.md keeps sources up to 1080p).
_MAX_HEIGHT = 1080
# Room for MP4 overhead and size estimates that run a little short.
_SIZE_MARGIN = 0.95


def _exact_size(fmt: dict, formats: list[dict]) -> bool:
    """Whether ``fmt``'s size is known exactly (its own, or its HTTPS twin's)."""
    return bool(fmt.get("filesize")) or _https_twin(fmt, formats) is not None


def _estimated_size(fmt: dict, duration: float, formats: list[dict] | None = None) -> float:
    """Bytes of one stream: announced, its HTTPS twin's, or bitrate × duration.

    YouTube's HLS streams announce only their *peak* bitrate (yt-dlp's
    ``filesize_approx`` is built from it), often 2-3× the real average:
    long videos then looked too big at 1080p and came down at 720p or
    480p though the real file fit easily. The same encode is offered over
    HTTPS with its exact size, so an HLS stream borrows that size.
    """
    if fmt.get("filesize"):
        return float(fmt["filesize"])
    twin = _https_twin(fmt, formats or [])
    if twin is not None:
        return float(twin["filesize"])
    size = fmt.get("filesize_approx")
    if size:
        return float(size)
    tbr = fmt.get("tbr") or fmt.get("vbr") or fmt.get("abr") or 0
    return tbr * 1000 / 8 * duration if tbr and duration else 0.0


def _https_twin(fmt: dict, formats: list[dict]) -> dict | None:
    """The HTTPS stream with ``fmt``'s height, frame rate and codec (exact size)."""
    if not str(fmt.get("protocol", "")).startswith("m3u8"):
        return None
    codec = str(fmt.get("vcodec", "")).split(".")[0]
    twins = [
        f
        for f in formats
        if f.get("filesize")
        and str(f.get("protocol", "")).startswith("http")
        and str(f.get("vcodec", "")).split(".")[0] == codec
        and f.get("acodec") in (None, "none")
        and f.get("height") == fmt.get("height")
        and round(f.get("fps") or 0) == round(fmt.get("fps") or 0)
    ]
    return max(twins, key=lambda f: f["filesize"], default=None)


def choose_format(
    info: dict, max_bytes: int, max_height: int = 1080, codec: str = "avc1"
) -> str | None:
    """yt-dlp format spec: best ``codec`` + AAC ≤``max_height`` whose total fits ``max_bytes``.

    ``codec`` is ``avc1`` (H.264) or ``av01`` (AV1). For AV1, ``None``
    when YouTube has no AV1 copy that fits (the caller then takes H.264).

    Chosen here rather than with yt-dlp's filters, because YouTube does not
    announce the size of its HLS streams (the filters let any of them
    through, and ``max_filesize`` cannot stop a fragmented download).
    Stream copy only: H.264 + AAC play everywhere and need no re-encode.
    """
    formats = info.get("formats") or []
    duration = float(info.get("duration") or 0)
    audios = [
        f
        for f in formats
        if f.get("vcodec") == "none" and str(f.get("acodec", "")).startswith("mp4a")
    ]
    # The video's original language first (not a dubbed track), then the
    # original mix (YouTube's "-drc" copies squash the dynamic range), then
    # stereo (a 5.1 track is bigger and every output is stereo anyway).
    audio = max(
        audios,
        key=lambda f: (
            f.get("language_preference") or 0,
            "drc" not in str(f.get("format_id")),
            (f.get("audio_channels") or 2) <= 2,
            f.get("abr") or f.get("tbr") or 0,
        ),
        default=None,
    )
    if audio is None:
        return "b[ext=mp4]/b" if codec == "avc1" else None
    budget = max_bytes * _SIZE_MARGIN - _estimated_size(audio, duration, formats)
    candidates = [
        f
        for f in formats
        if str(f.get("vcodec", "")).startswith(codec)
        and f.get("acodec") in (None, "none")
        and 0 < (f.get("height") or 0) <= min(max_height, _MAX_HEIGHT)
    ]
    # A size from the peak bitrate alone is no reason to drop a height:
    # such a stream is tried, and ``_fetch`` steps down if it was too big.
    videos = [
        f
        for f in candidates
        if not duration
        or not _exact_size(f, formats)
        or _estimated_size(f, duration, formats) <= budget
    ]
    logger.info(
        "YouTube %s formats ≤%dp (budget %d MB): %s",
        codec,
        max_height,
        budget / 1e6,
        ", ".join(
            f"{f['format_id']}={f.get('height')}p/{_estimated_size(f, duration, formats) / 1e6:.0f}MB"
            for f in sorted(candidates, key=lambda f: -(f.get("height") or 0))
        )
        or "none",
    )
    if not videos:
        if codec != "avc1":
            return None
        return f"18/b[ext=mp4][filesize_approx<?{max_bytes}]/worst"
    # Highest picture first; at the same height, the higher bitrate.
    best = max(videos, key=lambda f: (f.get("height") or 0, f.get("tbr") or 0))
    return f"{best['format_id']}+{audio['format_id']}"


def _options(dest_dir: Path, max_bytes: int, proxy: str | None, cookiefile: str | None) -> dict:
    options: dict[str, Any] = {
        "merge_output_format": "mp4",
        "outtmpl": str(dest_dir / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "max_filesize": max_bytes,
        # Several connections per file: GitHub runners have the bandwidth,
        # YouTube throttles each connection.
        "concurrent_fragment_downloads": 8,
        "http_chunk_size": 10 * 1024 * 1024,
        "retries": 5,
        "fragment_retries": 10,
        "socket_timeout": 30,
        # MP4 with the index first, so Telegram can stream it at once.
        "postprocessor_args": {"merger": ["-movflags", "+faststart"]},
    }
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        try:
            import imageio_ffmpeg

            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:  # noqa: BLE001 — yt-dlp then reports the merge error
            ffmpeg = None
    if ffmpeg:
        options["ffmpeg_location"] = ffmpeg
    if proxy:
        options["proxy"] = proxy
    if cookiefile:
        options["cookiefile"] = cookiefile
    return options


def _attempts(cookiefile: str | None) -> list[tuple[str, str | None, str | None]]:
    """The ladder: (name, proxy, cookiefile)."""
    proxy = os.environ.get("YTDLP_PROXY") or None
    # Where a proxy is configured (GitHub runners: WARP) the direct route
    # is the one YouTube bot-checks, so the proxy goes first.
    ladder: list[tuple[str, str | None, str | None]] = []
    if proxy:
        ladder.append(("proxy", proxy, None))
    ladder.append(("direct", None, None))
    if cookiefile:
        ladder.append(("cookies", None, cookiefile))
        if proxy:
            ladder.append(("proxy+cookies", proxy, cookiefile))
    return ladder


def _is_block(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in _BLOCK_MARKERS)


def _download_blocking(
    video_id: str,
    dest_dir: Path,
    max_bytes: int,
    cookiefile: str | None,
    max_height: int,
    av1: bool = False,
) -> DownloadedVideo:
    from yt_dlp import YoutubeDL

    url = watch_url(video_id)
    last_error = "no attempt made"
    for name, proxy, cookies in _attempts(cookiefile):
        for leftover in dest_dir.glob(f"{video_id}*"):
            leftover.unlink(missing_ok=True)
        try:
            info, path = _fetch(
                YoutubeDL, url, dest_dir, max_bytes, proxy, cookies, max_height, av1
            )
        except YouTubeDownloadError:
            raise
        except Exception as exc:  # noqa: BLE001 — yt-dlp raises many types
            last_error = str(exc).removeprefix("ERROR: ")
            logger.warning("YouTube download %s via %s failed: %s", video_id, name, exc)
            if not _is_block(last_error):
                raise YouTubeDownloadError(last_error) from exc
            continue
        logger.info(
            "Downloaded %s via %s: %s, %d bytes",
            video_id,
            name,
            info.get("format"),
            path.stat().st_size,
        )
        return DownloadedVideo(
            path=path,
            title=info.get("title") or video_id,
            duration=int(info.get("duration") or 0),
            width=int(info.get("width") or 0),
            height=int(info.get("height") or 0),
            method=name,
            channel=info.get("channel") or info.get("uploader") or "",
            details=_details(info),
        )
    raise YouTubeDownloadError(last_error, blocked=True)


def _fetch(
    ydl_class,
    url: str,
    dest_dir: Path,
    max_bytes: int,
    proxy: str | None,
    cookies: str | None,
    max_height: int,
    av1: bool = False,
) -> tuple[dict, Path]:
    """Read the formats, pick the best that fits Telegram, download it."""
    options = _options(dest_dir, max_bytes, proxy, cookies)
    with ydl_class(options) as ydl:
        info = ydl.extract_info(url, download=False) or {}
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        raise YouTubeDownloadError("live streams cannot be downloaded")
    if av1:
        fetched = _fetch_av1(ydl_class, options, info, dest_dir, max_bytes, max_height)
        if fetched is not None:
            return fetched
    tried: set[str] = set()
    while True:
        spec = choose_format(info, max_bytes, max_height)
        if spec in tried:
            raise YouTubeDownloadError("too large for Telegram, even at the lowest height")
        tried.add(spec)
        with ydl_class({**options, "format": spec}) as ydl:
            done = ydl.process_ie_result(dict(info), download=True) or {}
        path = _output_path(done, dest_dir, done.get("id") or "")
        if path is None or path.stat().st_size == 0:
            raise YouTubeDownloadError("too large for Telegram (over 2 GB even at 360p)")
        height = int(done.get("height") or 0)
        size = path.stat().st_size
        if size <= max_bytes:
            info = done
            break
        # Its size was only estimated and the real file is too big:
        # the next height down (rare: videos of several hours).
        logger.info("%dp came out %d bytes, over the limit: trying lower", height, size)
        path.unlink(missing_ok=True)
        if height <= 144:
            raise YouTubeDownloadError(f"too large for Telegram ({size} bytes)")
        max_height = height - 1
    return info, path


def _fetch_av1(
    ydl_class, options: dict, info: dict, dest_dir: Path, max_bytes: int, max_height: int
) -> tuple[dict, Path] | None:
    """YouTube's AV1 copy, or ``None`` to take the H.264 one instead.

    AV1 is about half the size of YouTube's H.264 at a clearly higher
    quality (VMAF 99 at 136 MB against 93.7 at 282 MB, same 1080p60
    video). Used only when it is offered at the H.264 copy's height
    (YouTube makes AV1 for some videos only); any failure — an HTTPS
    stream refused through the proxy, a file over the limit — falls back
    to H.264 rather than failing the job.
    """
    spec = choose_format(info, max_bytes, max_height, codec="av01")
    plain = choose_format(info, max_bytes, max_height)
    if spec is None or _spec_height(info, spec) < _spec_height(info, plain or ""):
        return None
    try:
        with ydl_class({**options, "format": spec}) as ydl:
            done = ydl.process_ie_result(dict(info), download=True) or {}
    except Exception as exc:  # noqa: BLE001 — yt-dlp raises many types
        logger.warning("AV1 download failed, taking H.264: %s", exc)
        _clear(dest_dir, info.get("id") or "")
        return None
    path = _output_path(done, dest_dir, done.get("id") or "")
    if path is None or not 0 < path.stat().st_size <= max_bytes:
        logger.info("AV1 copy missing or over the limit, taking H.264")
        _clear(dest_dir, info.get("id") or "")
        return None
    return done, path


def _spec_height(info: dict, spec: str) -> int:
    """Picture height of a ``"<video id>+<audio id>"`` spec (0 if unknown)."""
    video_id = spec.split("+")[0]
    for fmt in info.get("formats") or []:
        if fmt.get("format_id") == video_id:
            return int(fmt.get("height") or 0)
    return 0


def _clear(dest_dir: Path, video_id: str) -> None:
    for leftover in dest_dir.glob(f"{video_id}*"):
        leftover.unlink(missing_ok=True)


def _output_path(info: dict, dest_dir: Path, video_id: str) -> Path | None:
    for item in info.get("requested_downloads") or []:
        filepath = item.get("filepath")
        if filepath and Path(filepath).exists():
            return Path(filepath)
    matches = sorted(dest_dir.glob(f"{video_id}.mp4"))
    return matches[0] if matches else None


async def download(
    video_id: str,
    dest_dir: Path,
    max_bytes: int,
    cookiefile: str | None = None,
    max_height: int = _MAX_HEIGHT,
    av1: bool = False,
) -> DownloadedVideo:
    """Download ``video_id`` into ``dest_dir`` (yt-dlp is blocking: run in a thread)."""
    return await asyncio.to_thread(
        _download_blocking, video_id, dest_dir, max_bytes, cookiefile, max_height, av1
    )


# ---------------------------------------------------------------------------
# A YouTube video as a job source: "yt:<id>:<height>" in place of a file_id
# ---------------------------------------------------------------------------

SOURCE_PREFIX = "yt:"
# Heights the user can pick, highest first ("up to": a lower one is used
# when the video has no such height, or when it would not fit 2 GB).
QUALITY_CHOICES = (1080, 720, 480, 360)


def source_id(video_id: str, height: int) -> str:
    return f"{SOURCE_PREFIX}{video_id}:{height}"


def parse_source(file_id: str) -> tuple[str, int] | None:
    """``(video_id, max height)`` of a YouTube source, else ``None``."""
    if not file_id.startswith(SOURCE_PREFIX):
        return None
    video_id, _, height = file_id[len(SOURCE_PREFIX) :].partition(":")
    return video_id, int(height) if height.isdigit() else _MAX_HEIGHT


async def download_source(
    file_id: str, dest: Path, max_bytes: int, user_id: int, *, av1: bool = False
) -> dict:
    """Download a ``yt:`` source to ``dest``; return its ``_details`` (caption).

    The user's stored cookies (if any) are the ladder's last rung.
    """
    video_id, height = parse_source(file_id) or ("", _MAX_HEIGHT)
    tmp = dest.parent / "youtube_tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        cookiefile = await _user_cookiefile(user_id, tmp)
        video = await download(video_id, tmp, max_bytes, cookiefile, height, av1)
        video.path.replace(dest)
        return video.details or {"title": video.title, "channel": video.channel}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def _user_cookiefile(user_id: int, tmp: Path) -> str | None:
    """The user's stored cookies as a file, if they have any (best effort)."""
    from services import cookie_store

    if not cookie_store.is_configured():
        return None
    try:
        cookies = await cookie_store.load_cookies(user_id)
    except Exception as exc:  # noqa: BLE001 — cookies are only a fallback
        logger.warning("Could not load cookies of user %d: %s", user_id, exc)
        return None
    if not cookies:
        return None
    path = tmp / "cookies.txt"
    path.write_text(cookies, encoding="utf-8")
    return str(path)
