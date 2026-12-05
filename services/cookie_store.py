"""Encrypted, per-user YouTube cookie storage on Vercel Blob.

Each Telegram user's ``cookies.txt`` lives in its own blob at
``cookies/<telegram_user_id>.bin``. Handlers always address the store by
the *requesting* user's ID, so one user's cookies can never be applied
to another user's downloads — the isolation the feature requires.

Defense in depth, because cookies are credentials:

1. The blob store is **private** (reads require the RW token; anonymous
   requests get 403 — verified).
2. Contents are additionally **Fernet-encrypted** with a key derived
   from ``WEBHOOK_SECRET_TOKEN``, so even someone holding the blob
   token (e.g. via a dashboard leak) sees only ciphertext.

The Blob REST API is spoken directly over aiohttp (api-version 12, the
same wire protocol as the official ``@vercel/blob`` SDK) to avoid a
Node-only dependency.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
from urllib.parse import quote

import aiohttp
from cryptography.fernet import Fernet, InvalidToken

from config.constants import MAX_COOKIE_FILE_BYTES, WEBHOOK_SECRET

logger = logging.getLogger(__name__)

_BLOB_API = "https://blob.vercel-storage.com"
_BLOB_API_VERSION = "12"
_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)


class CookieStoreError(RuntimeError):
    """Raised when the blob backend rejects an operation."""


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def is_configured() -> bool:
    """Whether both the blob token and the encryption secret exist."""
    return bool(_blob_token()) and bool(WEBHOOK_SECRET)


def _blob_token() -> str | None:
    return os.environ.get("BLOB_READ_WRITE_TOKEN")


def _fernet() -> Fernet:
    """Encryption keyed off the webhook secret (already deploy-specific)."""
    if not WEBHOOK_SECRET:
        raise CookieStoreError("WEBHOOK_SECRET_TOKEN is not set")
    digest = hashlib.sha256(WEBHOOK_SECRET.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _pathname(user_id: int) -> str:
    return f"cookies/{user_id}.bin"


def _auth_headers() -> dict[str, str]:
    token = _blob_token()
    if not token:
        raise CookieStoreError("BLOB_READ_WRITE_TOKEN is not set")
    return {"authorization": f"Bearer {token}", "x-api-version": _BLOB_API_VERSION}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def save_cookies(user_id: int, cookies_text: str) -> None:
    """Encrypt and store one user's cookies (overwriting any previous)."""
    ciphertext = _fernet().encrypt(cookies_text.encode("utf-8"))
    headers = {
        **_auth_headers(),
        "x-vercel-blob-access": "private",
        "x-add-random-suffix": "0",
        "x-allow-overwrite": "1",
        "x-content-type": "application/octet-stream",
    }
    url = f"{_BLOB_API}/?pathname={quote(_pathname(user_id), safe='')}"

    async with (
        aiohttp.ClientSession(timeout=_REQUEST_TIMEOUT) as session,
        session.put(url, data=ciphertext, headers=headers) as response,
    ):
        if response.status != 200:
            body = (await response.text())[:300]
            raise CookieStoreError(f"blob PUT failed: HTTP {response.status} {body}")
    logger.info("Stored encrypted cookies for user %d", user_id)


async def load_cookies(user_id: int) -> str | None:
    """Return one user's decrypted cookies, or ``None`` when absent.

    Undecryptable blobs (e.g. after a secret rotation) are treated as
    absent so the user is simply asked to upload a fresh file.
    """
    blob_url = await _find_blob_url(user_id)
    if blob_url is None:
        return None

    async with (
        aiohttp.ClientSession(timeout=_REQUEST_TIMEOUT) as session,
        session.get(blob_url, headers=_auth_headers()) as response,
    ):
        if response.status == 404:
            return None
        if response.status != 200:
            body = (await response.text())[:300]
            raise CookieStoreError(f"blob GET failed: HTTP {response.status} {body}")
        ciphertext = await response.read()

    try:
        return _fernet().decrypt(ciphertext).decode("utf-8")
    except InvalidToken:
        logger.warning("Cookies for user %d cannot be decrypted; treating as absent", user_id)
        return None


async def _find_blob_url(user_id: int) -> str | None:
    """Resolve the user's blob URL via the list endpoint (exact match)."""
    pathname = _pathname(user_id)
    url = f"{_BLOB_API}/?prefix={quote(pathname, safe='')}&limit=1"

    async with (
        aiohttp.ClientSession(timeout=_REQUEST_TIMEOUT) as session,
        session.get(url, headers=_auth_headers()) as response,
    ):
        if response.status != 200:
            body = (await response.text())[:300]
            raise CookieStoreError(f"blob LIST failed: HTTP {response.status} {body}")
        payload = await response.json()

    for blob in payload.get("blobs") or []:
        if blob.get("pathname") == pathname:
            return blob.get("url")
    return None


# ---------------------------------------------------------------------------
# Small private blobs for other features (e.g. a pending trim per chat)
# ---------------------------------------------------------------------------


def blob_configured() -> bool:
    return bool(_blob_token())


async def put_blob(pathname: str, data: bytes) -> None:
    """Store ``data`` privately at ``pathname`` (overwriting)."""
    headers = {
        **_auth_headers(),
        "x-vercel-blob-access": "private",
        "x-add-random-suffix": "0",
        "x-allow-overwrite": "1",
        "x-content-type": "application/octet-stream",
    }
    url = f"{_BLOB_API}/?pathname={quote(pathname, safe='')}"
    async with (
        aiohttp.ClientSession(timeout=_REQUEST_TIMEOUT) as session,
        session.put(url, data=data, headers=headers) as response,
    ):
        if response.status != 200:
            raise CookieStoreError(f"blob PUT failed: HTTP {response.status}")


async def get_blob(pathname: str) -> bytes | None:
    """Return the blob at ``pathname``, or ``None`` when absent."""
    list_url = f"{_BLOB_API}/?prefix={quote(pathname, safe='')}&limit=1"
    async with aiohttp.ClientSession(timeout=_REQUEST_TIMEOUT) as session:
        async with session.get(list_url, headers=_auth_headers()) as response:
            if response.status != 200:
                raise CookieStoreError(f"blob LIST failed: HTTP {response.status}")
            blobs = (await response.json()).get("blobs") or []
        blob_url = next((b.get("url") for b in blobs if b.get("pathname") == pathname), None)
        if blob_url is None:
            return None
        async with session.get(blob_url, headers=_auth_headers()) as response:
            if response.status != 200:
                return None
            return await response.read()


async def list_blobs(prefix: str) -> list[dict]:
    """Return every blob (``pathname``, ``url``, …) whose pathname starts with ``prefix``."""
    blobs: list[dict] = []
    cursor = ""
    async with aiohttp.ClientSession(timeout=_REQUEST_TIMEOUT) as session:
        while True:
            url = f"{_BLOB_API}/?prefix={quote(prefix, safe='')}&limit=1000"
            if cursor:
                url += f"&cursor={quote(cursor, safe='')}"
            async with session.get(url, headers=_auth_headers()) as response:
                if response.status != 200:
                    raise CookieStoreError(f"blob LIST failed: HTTP {response.status}")
                payload = await response.json()
            blobs.extend(payload.get("blobs") or [])
            cursor = payload.get("cursor") or ""
            if not payload.get("hasMore") or not cursor:
                return blobs


async def delete_blobs(urls: list[str]) -> None:
    """Delete the blobs at ``urls`` (no-op for an empty list)."""
    if not urls:
        return
    headers = {**_auth_headers(), "content-type": "application/json"}
    async with (
        aiohttp.ClientSession(timeout=_REQUEST_TIMEOUT) as session,
        session.post(f"{_BLOB_API}/delete", json={"urls": urls}, headers=headers) as response,
    ):
        if response.status != 200:
            raise CookieStoreError(f"blob DELETE failed: HTTP {response.status}")


# ---------------------------------------------------------------------------
# Validation helper (used by the upload handler)
# ---------------------------------------------------------------------------


def looks_like_youtube_cookies(text: str) -> bool:
    """Cheap sanity check that ``text`` is a Netscape cookie export for YouTube."""
    if not text or len(text.encode("utf-8")) > MAX_COOKIE_FILE_BYTES:
        return False
    has_youtube_row = any(
        "youtube.com" in line and "\t" in line
        for line in text.splitlines()
        if line and not line.startswith("#")
    )
    return has_youtube_row
