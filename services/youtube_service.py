"""YouTube playlist extraction service.

Wraps ``yt-dlp`` in an async-friendly facade with a small in-memory TTL
cache. The previous implementation juggled pytube, the oEmbed API,
noembed.com and YouTube's internal InnerTube API as fallbacks; ``yt-dlp``
returns titles, channels and IDs in a single flat extraction call, which
collapses all that logic into one place.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections import OrderedDict
from dataclasses import dataclass
from time import monotonic
from typing import Any

from yt_dlp import YoutubeDL

from config.constants import (
    MAX_PLAYLIST_RESULTS,
    PLAYLIST_CACHE_MAXSIZE,
    PLAYLIST_CACHE_TTL_SECONDS,
    YOUTUBE_PLAYLIST_PATTERN,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VideoInfo:
    """One playlist entry returned to callers."""

    title: str
    channel: str
    url: str


# ---------------------------------------------------------------------------
# Internal: tiny TTL cache (no external dependency)
# ---------------------------------------------------------------------------


@dataclass
class _CacheEntry:
    videos: list[VideoInfo]
    expires_at: float


class _TTLCache:
    """Bounded TTL cache with FIFO eviction.

    Sized for our workload (hundreds of distinct playlists at most), so we
    deliberately avoid pulling in ``cachetools`` for this single use.
    """

    def __init__(self, *, maxsize: int, ttl_seconds: float) -> None:
        self._maxsize = maxsize
        self._ttl = ttl_seconds
        # OrderedDict gives us O(1) FIFO eviction of the oldest entry.
        self._store: OrderedDict[str, _CacheEntry] = OrderedDict()

    def get(self, key: str) -> list[VideoInfo] | None:
        entry = self._store.get(key)
        if entry is None:
            return None
        if monotonic() >= entry.expires_at:
            # Lazily evict expired entries on read.
            self._store.pop(key, None)
            return None
        return entry.videos

    def set(self, key: str, value: list[VideoInfo]) -> None:
        if key in self._store:
            self._store.pop(key)
        elif len(self._store) >= self._maxsize:
            # Drop the oldest entry to make room.
            self._store.popitem(last=False)
        self._store[key] = _CacheEntry(videos=list(value), expires_at=monotonic() + self._ttl)


# ---------------------------------------------------------------------------
# Public service
# ---------------------------------------------------------------------------


class YouTubeService:
    """Extract video metadata from public YouTube playlists."""

    _PLAYLIST_RE = re.compile(YOUTUBE_PLAYLIST_PATTERN)
    _WATCH_URL_TEMPLATE = "https://www.youtube.com/watch?v={}"
    _PLAYLIST_URL_TEMPLATE = "https://www.youtube.com/playlist?list={}"

    def __init__(self) -> None:
        self._cache = _TTLCache(
            maxsize=PLAYLIST_CACHE_MAXSIZE, ttl_seconds=PLAYLIST_CACHE_TTL_SECONDS
        )

    # ----- URL parsing ------------------------------------------------------

    def extract_playlist_id(self, text: str) -> str | None:
        """Return the first YouTube playlist ID found in ``text``, if any."""
        if not text:
            return None
        match = self._PLAYLIST_RE.search(text)
        return match.group(1) if match else None

    # ----- Playlist extraction ---------------------------------------------

    async def get_playlist_videos(
        self,
        playlist_id: str,
        *,
        max_results: int = MAX_PLAYLIST_RESULTS,
    ) -> list[VideoInfo]:
        """Return up to ``max_results`` videos from ``playlist_id``.

        The result is cached for ``PLAYLIST_CACHE_TTL_SECONDS``; ``yt-dlp``
        itself is synchronous, so the actual extraction runs in a worker
        thread to keep the asyncio event loop responsive.
        """
        cached = self._cache.get(playlist_id)
        if cached is not None:
            logger.info("Playlist cache hit: id=%s videos=%d", playlist_id, len(cached))
            return cached[:max_results]

        videos = await asyncio.to_thread(self._extract_blocking, playlist_id, max_results)
        # Only cache on success — caching empty lists would mask transient
        # YouTube errors for the full TTL.
        if videos:
            self._cache.set(playlist_id, videos)
        return videos

    # ----- Blocking implementation (runs in a thread) ----------------------

    def _extract_blocking(self, playlist_id: str, max_results: int) -> list[VideoInfo]:
        """Synchronous extraction; called via ``asyncio.to_thread``."""
        url = self._PLAYLIST_URL_TEMPLATE.format(playlist_id)
        options = self._build_ydl_options(max_results)

        try:
            with YoutubeDL(options) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as exc:  # noqa: BLE001 — yt-dlp raises many types
            logger.error("yt-dlp failed for playlist %s: %s", playlist_id, exc)
            return []

        entries: list[dict[str, Any]] = (info or {}).get("entries") or []
        videos = [video for video in map(self._entry_to_video, entries) if video]
        videos = videos[:max_results]

        logger.info(
            "Extracted %d videos from playlist %s (cap=%d)",
            len(videos),
            playlist_id,
            max_results,
        )
        return videos

    @classmethod
    def _build_ydl_options(cls, max_results: int) -> dict[str, Any]:
        """yt-dlp options tuned for fast, metadata-only playlist reads."""
        options: dict[str, Any] = {
            # "in_playlist" returns one shallow record per entry without
            # hitting every individual video page — much faster and avoids
            # rate-limiting on large playlists.
            "extract_flat": "in_playlist",
            "skip_download": True,
            "quiet": True,
            "no_warnings": True,
            "ignoreerrors": True,
            "playlistend": max_results,
        }
        # GitHub runners: YouTube bot-checks their addresses, WARP passes.
        proxy = os.environ.get("YTDLP_PROXY")
        if proxy:
            options["proxy"] = proxy
        return options

    @classmethod
    def _entry_to_video(cls, entry: dict[str, Any] | None) -> VideoInfo | None:
        """Convert one raw yt-dlp entry into our public ``VideoInfo``."""
        if not entry:
            return None
        video_id = entry.get("id")
        if not video_id:
            return None
        return VideoInfo(
            title=entry.get("title") or "[No title]",
            channel=(
                entry.get("channel")
                or entry.get("uploader")
                or entry.get("channel_id")
                or "Unknown"
            ),
            url=entry.get("url") or cls._WATCH_URL_TEMPLATE.format(video_id),
        )


# Module-level singleton so handlers can import a ready-to-use instance.
youtube_service = YouTubeService()
