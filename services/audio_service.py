"""Single-video m4a audio download service (deliberately ffmpeg-free).

YouTube serves an AAC audio-only stream in an ``.m4a`` container
natively (itag 140), so requesting ``bestaudio[ext=m4a]`` gives yt-dlp a
ready-to-send audio file with **no post-processing step at all**. That
matters because the bot runs on Vercel's serverless Python runtime,
where ffmpeg is not available — any format needing conversion or
container merging would fail there.

Files are written into a caller-provided directory (a per-track
temporary directory in practice) and capped at ``MAX_AUDIO_FILE_BYTES``
to stay under Telegram's 50 MB bot-upload limit.

Datacenter hosts are sometimes rate-limited or bot-checked by YouTube.
Two optional env vars mitigate that without code changes:

- ``YTDLP_PLAYER_CLIENT`` — comma-separated yt-dlp player clients to
  impersonate (e.g. ``android,tv``); different clients are subject to
  different server-side checks.
- ``YTDLP_COOKIES`` — the contents of a Netscape-format ``cookies.txt``
  from a logged-in YouTube session; the most reliable unblock.

``diagnose()`` runs the exact download path and returns a text report —
exposed through the secret-protected ``/api/diag`` endpoint so failures
can be inspected in the real serverless environment.
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yt_dlp
from yt_dlp import YoutubeDL

from config.constants import MAX_AUDIO_FILE_BYTES

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AudioFile:
    """One downloaded audio track, ready to upload to Telegram."""

    path: Path
    size_bytes: int


class AudioDownloadError(RuntimeError):
    """Raised when a track cannot be turned into a sendable m4a file."""


# ---------------------------------------------------------------------------
# Public service
# ---------------------------------------------------------------------------


class AudioService:
    """Download the m4a audio track of a single YouTube video."""

    async def download_m4a(
        self, video_url: str, dest_dir: str, cookiefile: str | None = None
    ) -> AudioFile:
        """Download ``video_url``'s audio into ``dest_dir`` and return it.

        ``cookiefile`` carries the *requesting user's* YouTube session
        (see ``services.cookie_store``); it always wins over the global
        ``YTDLP_COOKIES`` fallback. yt-dlp is synchronous, so the
        download runs in a worker thread to keep the asyncio event loop
        responsive (same pattern as playlist extraction).
        """
        return await asyncio.to_thread(
            self._download_blocking, video_url, dest_dir, None, cookiefile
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
    ) -> AudioFile:
        options = self._build_ydl_options(dest_dir, player_client, cookiefile)

        try:
            with YoutubeDL(options) as ydl:
                info = ydl.extract_info(video_url, download=True)
        except Exception as exc:  # noqa: BLE001 — yt-dlp raises many types
            # Full context in the logs; a compact reason for callers.
            logger.error(
                "yt-dlp download failed (url=%s, yt-dlp=%s, client=%s, cookies=%s): %s",
                video_url,
                yt_dlp.version.__version__,
                options.get("extractor_args", {})
                .get("youtube", {})
                .get("player_client", "default"),
                "yes" if options.get("cookiefile") else "no",
                exc,
            )
            raise AudioDownloadError(f"download failed: {exc}") from exc

        path = self._locate_output(info, dest_dir)
        if path is None:
            # Either no m4a stream exists or yt-dlp skipped the file for
            # exceeding ``max_filesize`` — both are unrecoverable here.
            logger.error(
                "yt-dlp produced no m4a for %s (formats missing or over size cap)", video_url
            )
            raise AudioDownloadError("no m4a file produced (missing stream or over size cap)")

        size = path.stat().st_size
        if size == 0:
            raise AudioDownloadError("downloaded file is empty")
        if size > MAX_AUDIO_FILE_BYTES:
            # Defense in depth: max_filesize should have prevented this.
            raise AudioDownloadError(f"file too large for Telegram ({size} bytes)")

        return AudioFile(path=path, size_bytes=size)

    def _diagnose_blocking(
        self, video_url: str, player_client: str | None, cookiefile: str | None
    ) -> str:
        """Attempt a download and describe exactly what happened."""
        lines = [
            f"yt-dlp version: {yt_dlp.version.__version__}",
            f"player_client: {player_client or os.environ.get('YTDLP_PLAYER_CLIENT') or 'default'}",
            f"cookies: {'per-user' if cookiefile else ('env' if _cookie_file_path() else 'no')}",
            f"video: {video_url}",
        ]
        try:
            with tempfile.TemporaryDirectory() as tmp_dir:
                audio = self._download_blocking(video_url, tmp_dir, player_client, cookiefile)
                lines.append(f"RESULT: OK — {audio.path.name}, {audio.size_bytes} bytes")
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
        options = self._build_ydl_options(tempfile.gettempdir(), player_client, cookiefile)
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
        cls, dest_dir: str, player_client: str | None, cookiefile: str | None = None
    ) -> dict[str, Any]:
        """yt-dlp options for a fast, single-file, conversion-free download."""
        options: dict[str, Any] = {
            # Native AAC/m4a stream only — never a format that would need
            # ffmpeg to merge or convert (unavailable on Vercel).
            "format": "bestaudio[ext=m4a]/140",
            "outtmpl": str(Path(dest_dir) / "%(id)s.%(ext)s"),
            "max_filesize": MAX_AUDIO_FILE_BYTES,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "retries": 1,
            "socket_timeout": 20,
        }

        clients = player_client or os.environ.get("YTDLP_PLAYER_CLIENT")
        if clients:
            options["extractor_args"] = {
                "youtube": {"player_client": [c.strip() for c in clients.split(",") if c.strip()]}
            }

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
