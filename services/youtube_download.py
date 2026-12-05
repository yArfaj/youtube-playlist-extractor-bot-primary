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


def _estimated_size(fmt: dict, duration: float) -> float:
    """Bytes of one stream: announced, approximate, or bitrate × duration."""
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if size:
        return float(size)
    tbr = fmt.get("tbr") or fmt.get("vbr") or fmt.get("abr") or 0
    return tbr * 1000 / 8 * duration if tbr and duration else 0.0


def choose_format(info: dict, max_bytes: int, max_height: int = 1080) -> str:
    """yt-dlp format spec: best H.264 + AAC ≤``max_height`` whose total fits ``max_bytes``.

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
    # The original mix first: YouTube's "-drc" copies squash the dynamic range.
    audio = max(
        audios,
        key=lambda f: ("drc" not in str(f.get("format_id")), f.get("abr") or f.get("tbr") or 0),
        default=None,
    )
    if audio is None:
        return "b[ext=mp4]/b"
    budget = max_bytes * _SIZE_MARGIN - _estimated_size(audio, duration)
    videos = [
        f
        for f in formats
        if str(f.get("vcodec", "")).startswith("avc1")
        and f.get("acodec") in (None, "none")
        and 0 < (f.get("height") or 0) <= min(max_height, _MAX_HEIGHT)
        and (not duration or _estimated_size(f, duration) <= budget)
    ]
    if not videos:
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
    video_id: str, dest_dir: Path, max_bytes: int, cookiefile: str | None, max_height: int
) -> DownloadedVideo:
    from yt_dlp import YoutubeDL

    url = watch_url(video_id)
    last_error = "no attempt made"
    for name, proxy, cookies in _attempts(cookiefile):
        for leftover in dest_dir.glob(f"{video_id}*"):
            leftover.unlink(missing_ok=True)
        try:
            info, path = _fetch(YoutubeDL, url, dest_dir, max_bytes, proxy, cookies, max_height)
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
) -> tuple[dict, Path]:
    """Read the formats, pick the best that fits Telegram, download it."""
    options = _options(dest_dir, max_bytes, proxy, cookies)
    with ydl_class(options) as ydl:
        info = ydl.extract_info(url, download=False) or {}
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        raise YouTubeDownloadError("live streams cannot be downloaded")
    spec = choose_format(info, max_bytes, max_height)
    with ydl_class({**options, "format": spec}) as ydl:
        info = ydl.process_ie_result(info, download=True) or {}
    path = _output_path(info, dest_dir, info.get("id") or "")
    if path is None or path.stat().st_size == 0:
        raise YouTubeDownloadError("too large for Telegram (over 2 GB even at 360p)")
    if path.stat().st_size > max_bytes:
        raise YouTubeDownloadError(f"too large for Telegram ({path.stat().st_size} bytes)")
    return info, path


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
) -> DownloadedVideo:
    """Download ``video_id`` into ``dest_dir`` (yt-dlp is blocking: run in a thread)."""
    return await asyncio.to_thread(
        _download_blocking, video_id, dest_dir, max_bytes, cookiefile, max_height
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


async def download_source(file_id: str, dest: Path, max_bytes: int, user_id: int) -> str:
    """Download a ``yt:`` source to ``dest``; return the video's title.

    The user's stored cookies (if any) are the ladder's last rung.
    """
    video_id, height = parse_source(file_id) or ("", _MAX_HEIGHT)
    tmp = dest.parent / "youtube_tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        cookiefile = await _user_cookiefile(user_id, tmp)
        video = await download(video_id, tmp, max_bytes, cookiefile, height)
        video.path.replace(dest)
        return video.title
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
