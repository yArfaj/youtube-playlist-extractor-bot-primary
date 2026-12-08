"""Single-video m4a audio download, fitted to Telegram's upload limit.

YouTube serves an AAC audio-only stream in an ``.m4a`` container
natively (itag 140, ~128 kbit/s stereo), so the track is first fetched
as it is: no conversion, no quality loss.

That stream is ~1 MB a minute, so anything longer than ~48 minutes
would not fit the Bot API's 50 MB upload limit (lectures and podcasts
usually do not). Such tracks are re-encoded **once** to AAC at the
highest bitrate that still fits (``_fit_bitrate``): stereo down to
64 kbit/s, mono below that (speech stays clear, ~3.5 hours fit), and
past that a 48 kbit/s mono file sent over MTProto (2 GB) when the host
has it.

Downloads walk the same ladder as video downloads
(``services.youtube_download``): the ``YTDLP_PROXY`` (Cloudflare WARP on
GitHub runners) first, then direct, then the user's own cookies.

``diagnose()`` runs the exact download path and returns a text report —
exposed through the secret-protected ``/api/diag`` endpoint so failures
can be inspected in the real serverless environment.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import subprocess
import tempfile
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yt_dlp
from yt_dlp import YoutubeDL

from config.constants import MAX_AUDIO_FILE_BYTES

logger = logging.getLogger(__name__)

# YouTube's own stream is ~128 kbit/s: a re-encode never goes above it.
_SOURCE_KBPS = 128
# Below this a stereo AAC-LC track starts to sound thin: go mono instead
# (one channel gets the whole budget; speech loses nothing).
_STEREO_MIN_KBPS = 64
# Lowest mono bitrate that still sounds clean for speech (~3.5 h in 48 MB).
_MONO_MIN_KBPS = 32
# Longer still: a 48 kbit/s mono file, sent over MTProto (2 GB).
_BIG_MONO_KBPS = 48
# Room for the MP4 index and the encoder's small overshoot.
_FIT_MARGIN = 0.96
# Re-encoding an hour of sound takes well under a minute; this is a guard.
_ENCODE_TIMEOUT_SECONDS = 600


# ---------------------------------------------------------------------------
# Public data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AudioFile:
    """One downloaded audio track, ready to upload to Telegram."""

    path: Path
    size_bytes: int
    duration: int = 0
    # 0 = YouTube's own stream untouched; else the re-encode's bitrate.
    kbps: int = 0
    # Over the Bot API limit: must go over MTProto.
    needs_mtproto: bool = False


class AudioDownloadError(RuntimeError):
    """Raised when a track cannot be turned into a sendable m4a file."""


def _fit_bitrate(duration: float, max_bytes: int) -> tuple[int, int]:
    """``(kbit/s, channels)`` of the best AAC that fits ``max_bytes``, or ``(0, 0)``."""
    if duration <= 0:
        return 0, 0
    kbps = math.floor(max_bytes * _FIT_MARGIN * 8 / duration / 1000)
    kbps = min(kbps, _SOURCE_KBPS)
    if kbps >= _STEREO_MIN_KBPS:
        return kbps, 2
    if kbps >= _MONO_MIN_KBPS:
        return kbps, 1
    return 0, 0


# ---------------------------------------------------------------------------
# Public service
# ---------------------------------------------------------------------------


class AudioService:
    """Download the m4a audio track of a single YouTube video."""

    async def download_m4a(
        self,
        video_url: str,
        dest_dir: str,
        cookiefile: str | None = None,
        *,
        max_bytes: int = MAX_AUDIO_FILE_BYTES,
        allow_mtproto: bool = False,
    ) -> AudioFile:
        """Download ``video_url``'s audio into ``dest_dir``, fitted to ``max_bytes``.

        ``cookiefile`` carries the *requesting user's* YouTube session
        (see ``services.cookie_store``): the ladder's last rung. With
        ``allow_mtproto`` a track too long for ``max_bytes`` even in mono
        comes back as a bigger file flagged ``needs_mtproto``.
        """
        return await asyncio.to_thread(
            self._download_blocking,
            video_url,
            dest_dir,
            None,
            cookiefile,
            max_bytes,
            allow_mtproto,
        )

    async def diagnose(
        self,
        video_url: str,
        player_client: str | None = None,
        cookiefile: str | None = None,
    ) -> str:
        """Run the download path and return a human-readable report.

        Never raises — the whole point is bringing the real error text
        back from the deployed environment.
        """
        return await asyncio.to_thread(
            self._diagnose_blocking, video_url, player_client, cookiefile
        )

    # ----- Blocking implementation (runs in a thread) ----------------------

    def _download_blocking(
        self,
        video_url: str,
        dest_dir: str,
        player_client: str | None,
        cookiefile: str | None = None,
        max_bytes: int = MAX_AUDIO_FILE_BYTES,
        allow_mtproto: bool = False,
    ) -> AudioFile:
        from services.youtube_download import _attempts, _is_block

        last_error = "no attempt made"
        for name, proxy, cookies in _attempts(cookiefile):
            for leftover in Path(dest_dir).glob("*"):
                leftover.unlink(missing_ok=True)
            options = self._build_ydl_options(dest_dir, player_client, cookies, proxy)
            try:
                with YoutubeDL(options) as ydl:
                    info = ydl.extract_info(video_url, download=True)
            except Exception as exc:  # noqa: BLE001 — yt-dlp raises many types
                last_error = str(exc).removeprefix("ERROR: ")
                logger.warning(
                    "Audio download via %s failed (yt-dlp=%s): %s",
                    name,
                    yt_dlp.version.__version__,
                    exc,
                )
                if not _is_block(last_error):
                    raise AudioDownloadError(f"download failed: {last_error}") from exc
                continue
            path = self._locate_output(info, dest_dir)
            if path is None or path.stat().st_size == 0:
                raise AudioDownloadError("no m4a file produced (missing stream)")
            logger.info(
                "Audio downloaded via %s: format %s, %d bytes",
                name,
                (info or {}).get("format_id"),
                path.stat().st_size,
            )
            duration = float((info or {}).get("duration") or 0)
            return self._fit(path, duration, max_bytes, allow_mtproto)
        # Keep YouTube's own wording: callers look for "sign in to confirm".
        raise AudioDownloadError(f"download failed: {last_error}")

    def _fit(self, path: Path, duration: float, max_bytes: int, allow_mtproto: bool) -> AudioFile:
        """Return the track as it is if it fits, else re-encoded to fit."""
        if path.suffix != ".m4a":
            # The HLS stream arrives as raw AAC (ADTS): copy it into a real
            # m4a (seconds, no quality change) so players read its length.
            remuxed = path.with_suffix(".m4a")
            _remux_m4a(path, remuxed)
            path.unlink(missing_ok=True)
            path = remuxed
            duration = 0  # HLS durations are estimates: read the file's own
        size = path.stat().st_size
        if size <= max_bytes:
            return AudioFile(path, size, int(duration or _probe_duration(path)))
        if not duration:
            duration = _probe_duration(path)
        kbps, channels = _fit_bitrate(duration, max_bytes)
        needs_mtproto = False
        if not kbps:
            if not allow_mtproto:
                raise AudioDownloadError(
                    f"too long for Telegram ({duration / 3600:.1f} h, {size} bytes)"
                )
            kbps, channels, needs_mtproto = _BIG_MONO_KBPS, 1, True
        out = path.with_name(f"{path.stem}.fit.m4a")
        for _ in range(3):
            _encode_aac(path, out, kbps, channels)
            fitted = out.stat().st_size
            if needs_mtproto or fitted <= max_bytes:
                break
            kbps = int(kbps * 0.92)  # the encoder overshot: a little lower
        else:
            raise AudioDownloadError(f"re-encode still too large ({fitted} bytes)")
        path.unlink(missing_ok=True)
        logger.info(
            "Audio re-encoded to fit: %d → %d bytes (%d kbit/s, %d ch, %.0f s)",
            size,
            fitted,
            kbps,
            channels,
            duration,
        )
        return AudioFile(out, fitted, int(duration), kbps, needs_mtproto)

    def _diagnose_blocking(
        self, video_url: str, player_client: str | None, cookiefile: str | None
    ) -> str:
        """Attempt a download and describe exactly what happened."""
        lines = [
            f"yt-dlp version: {yt_dlp.version.__version__}",
            f"player_client: {player_client or os.environ.get('YTDLP_PLAYER_CLIENT') or 'default'}",
            f"cookies: {'per-user' if cookiefile else ('env' if _cookie_file_path() else 'no')}",
            f"proxy: {'yes' if os.environ.get('YTDLP_PROXY') else 'no'}",
            f"video: {video_url}",
        ]
        try:
            with tempfile.TemporaryDirectory() as tmp_dir:
                audio = self._download_blocking(video_url, tmp_dir, player_client, cookiefile)
                lines.append(
                    f"RESULT: OK — {audio.path.name}, {audio.size_bytes} bytes, "
                    f"{audio.kbps or 'original'} kbit/s"
                )
        except AudioDownloadError as exc:
            lines.append(f"RESULT: FAILED — {exc}")
            if "format is not available" in str(exc).lower():
                # The selector missed: show what this client actually offers.
                lines.append("available formats:")
                lines.append(self._list_formats(video_url, player_client, cookiefile))
        except Exception:  # noqa: BLE001 — show anything unexpected verbatim
            lines.append("RESULT: UNEXPECTED ERROR —")
            lines.append(traceback.format_exc()[-1500:])
        return "\n".join(lines)

    def _list_formats(
        self, video_url: str, player_client: str | None, cookiefile: str | None
    ) -> str:
        """Return the format table a client exposes (diagnostics only)."""
        options = self._build_ydl_options(
            tempfile.gettempdir(), player_client, cookiefile, os.environ.get("YTDLP_PROXY")
        )
        options.pop("format", None)  # list everything instead of selecting
        try:
            with YoutubeDL(options) as ydl:
                info = ydl.extract_info(video_url, download=False)
        except Exception as exc:  # noqa: BLE001 — diagnostics must not raise
            return f"(format listing failed: {exc})"

        formats = (info or {}).get("formats") or []
        rows = [
            f"  {f.get('format_id')}: ext={f.get('ext')} acodec={f.get('acodec')} "
            f"vcodec={f.get('vcodec')} note={f.get('format_note', '')}"
            for f in formats
        ]
        return "\n".join(rows[-40:]) or "  (no formats returned)"

    @classmethod
    def _build_ydl_options(
        cls,
        dest_dir: str,
        player_client: str | None,
        cookiefile: str | None = None,
        proxy: str | None = None,
    ) -> dict[str, Any]:
        """yt-dlp options for a fast, single-file, conversion-free download."""
        options: dict[str, Any] = {
            # YouTube's own AAC, no conversion. 234 is the HLS copy of it
            # (~130 kbit/s): through WARP on GitHub runners the plain HTTPS
            # file (140) gets "HTTP Error 403", the HLS stream passes (as
            # the video downloads' HLS picture does). Then the original mix
            # first: the "-drc" copies squash the dynamic range.
            "format": "234/bestaudio[ext=m4a][format_id!*=drc]/bestaudio[ext=m4a]/140/233",
            "outtmpl": str(Path(dest_dir) / "%(id)s.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            # YouTube throttles each connection: fetch in 10 MB ranges.
            "http_chunk_size": 10 * 1024 * 1024,
            "concurrent_fragment_downloads": 4,
            "retries": 3,
            "fragment_retries": 5,
            "socket_timeout": 20,
        }
        with contextlib.suppress(Exception):
            from services.video_speed_service import _ffmpeg_exe

            options["ffmpeg_location"] = _ffmpeg_exe()

        clients = player_client or os.environ.get("YTDLP_PLAYER_CLIENT")
        if clients:
            options["extractor_args"] = {
                "youtube": {"player_client": [c.strip() for c in clients.split(",") if c.strip()]}
            }
        if proxy:
            options["proxy"] = proxy

        # Per-user cookies (passed in by the caller) always beat the
        # optional global YTDLP_COOKIES fallback.
        cookie_file = cookiefile or _cookie_file_path()
        if cookie_file:
            options["cookiefile"] = cookie_file

        return options

    @staticmethod
    def _locate_output(info: dict[str, Any] | None, dest_dir: str) -> Path | None:
        """Find the file yt-dlp wrote, preferring its own bookkeeping."""
        for item in (info or {}).get("requested_downloads") or []:
            filepath = item.get("filepath")
            if filepath and Path(filepath).exists():
                return Path(filepath)
        # Fallback: the output template guarantees an .m4a in dest_dir.
        matches = sorted(Path(dest_dir).glob("*.m4a"))
        return matches[0] if matches else None


# ---------------------------------------------------------------------------
# ffmpeg helpers (only for tracks too big to send as they are)
# ---------------------------------------------------------------------------


def _encode_aac(source: Path, dest: Path, kbps: int, channels: int) -> None:
    """Re-encode ``source``'s sound to AAC-LC m4a (44.1 kHz) at ``kbps``."""
    from services.video_speed_service import _ffmpeg_exe

    command = [
        _ffmpeg_exe(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source),
        "-map",
        "0:a:0",
        "-vn",
        "-c:a",
        "aac",
        # Measured on a 92-minute lecture: 4.4x faster than the default
        # "twoloop" (25 s vs 110 s), and no worse (wideband PESQ at 66 kbit/s
        # stereo 4.44 vs 4.33; 48 kbit/s mono 4.26 vs 4.07).
        "-aac_coder",
        "fast",
        "-b:a",
        f"{kbps}k",
        "-ac",
        str(channels),
        "-ar",
        "44100",
        "-movflags",
        "+faststart",
        str(dest),
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=_ENCODE_TIMEOUT_SECONDS
        )
    except subprocess.TimeoutExpired as exc:
        raise AudioDownloadError("audio re-encode timed out") from exc
    if result.returncode != 0 or not dest.exists():
        raise AudioDownloadError(f"audio re-encode failed: {result.stderr[-300:]}")


def _remux_m4a(source: Path, dest: Path) -> None:
    """Copy ``source``'s sound into an m4a container (no re-encode)."""
    from services.video_speed_service import _ffmpeg_exe

    command = [
        _ffmpeg_exe(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source),
        "-map",
        "0:a:0",
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        str(dest),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired as exc:
        raise AudioDownloadError("audio remux timed out") from exc
    if result.returncode != 0 or not dest.exists():
        raise AudioDownloadError(f"audio remux failed: {result.stderr[-300:]}")


def _probe_duration(path: Path) -> float:
    """Seconds of ``path`` read from ffmpeg's header dump (no ffprobe on Vercel)."""
    from services.video_speed_service import _ffmpeg_exe

    result = subprocess.run(
        [_ffmpeg_exe(), "-hide_banner", "-i", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    for line in result.stderr.splitlines():
        if "Duration:" in line:
            stamp = line.split("Duration:")[1].split(",")[0].strip()
            try:
                hours, minutes, seconds = stamp.split(":")
                return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
            except ValueError:
                break
    raise AudioDownloadError("could not read the track's duration")


# ---------------------------------------------------------------------------
# Optional cookies support (YTDLP_COOKIES env var → temp file)
# ---------------------------------------------------------------------------

_COOKIE_FILE: str | None = None


def _cookie_file_path() -> str | None:
    """Materialise ``YTDLP_COOKIES`` into a file once per process."""
    global _COOKIE_FILE
    if _COOKIE_FILE and Path(_COOKIE_FILE).exists():
        return _COOKIE_FILE

    cookies = os.environ.get("YTDLP_COOKIES")
    if not cookies:
        return None

    # /tmp is the only writable location on Vercel's runtime.
    path = Path(tempfile.gettempdir()) / "ytdlp_cookies.txt"
    path.write_text(cookies, encoding="utf-8")
    _COOKIE_FILE = str(path)
    return _COOKIE_FILE


# Module-level singleton so handlers can import a ready-to-use instance.
audio_service = AudioService()
