"""Vercel serverless entry point (ASGI).

Vercel has no long-running process, so instead of the aiohttp server in
``main.py`` this module exposes a minimal ASGI ``app`` that the Vercel
Python runtime serves natively (no extra framework needed). Every
Telegram update is processed fully inside its own HTTP request via
``Application.process_update`` — there is no background dispatcher and no
update queue, because a serverless function must finish all work before
it responds.

The ``Application`` is built and initialised once per warm serverless
instance and reused across invocations, so only cold starts pay the
setup cost.

Routes (see ``vercel.json`` for the rewrite that funnels traffic here):
    POST /api/webhook   — Telegram updates (secret-token protected)
    POST /api/convert   — internal audio-chain batches (secret protected)
    POST /api/speed     — internal video speed/trim jobs (secret protected)
    POST /api/merge     — internal video merge jobs (secret protected)
    GET  /api/diag      — audio-download diagnostics (secret protected)
    GET  /, /health, /ping — health checks / uptime monitors
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs

# Make the repository root importable (config/, core/, handlers/, ...)
# regardless of how Vercel invokes this file from inside ``api/``.
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from telegram import Update  # noqa: E402
from telegram.ext import Application  # noqa: E402

from config.constants import (  # noqa: E402
    AUDIO_BATCH_TIME_BUDGET_SECONDS,
    LOGGING_FORMAT,
    MERGE_ENDPOINT_PATH,
    SPEED_ENDPOINT_PATH,
    WEBHOOK_SECRET,
    get_bot_token,
)
from core.application import build_application, register_commands  # noqa: E402
from handlers.audio_handlers import CONVERT_ENDPOINT_PATH, run_audio_batches  # noqa: E402
from handlers.merge_handlers import MergeJob, run_merge_job  # noqa: E402
from handlers.video_handlers import VideoJob, run_video_job  # noqa: E402
from services import cookie_store  # noqa: E402
from services.audio_service import audio_service  # noqa: E402
from utils.self_invoke import INTERNAL_SECRET_HEADER  # noqa: E402

logging.basicConfig(format=LOGGING_FORMAT, level=logging.INFO)
logger = logging.getLogger(__name__)

# Path Telegram POSTs updates to (registered by scripts/set_webhook.py).
WEBHOOK_PATH = "/api/webhook"

# Paths answered with a plain-text health response.
_HEALTH_PATHS = {"/", "/health", "/ping", "/api", "/api/index"}

# One Application per warm instance; the lock guards concurrent first
# requests racing to initialise it.
_application: Application | None = None
_application_lock = asyncio.Lock()


async def _get_application() -> Application:
    """Return the shared ``Application``, building it on first use."""
    global _application
    async with _application_lock:
        if _application is None:
            application = build_application(get_bot_token())
            await application.initialize()
            # Keep the command menu in sync after every deploy (cold start).
            await register_commands(application.bot)
            _application = application
    return _application


# ---------------------------------------------------------------------------
# ASGI plumbing (kept dependency-free on purpose)
# ---------------------------------------------------------------------------


async def _read_body(receive) -> bytes:
    """Drain the ASGI receive channel and return the full request body."""
    chunks: list[bytes] = []
    while True:
        message = await receive()
        chunks.append(message.get("body", b""))
        if not message.get("more_body"):
            break
    return b"".join(chunks)


async def _send_text(send, status: int, text: str) -> None:
    """Send a plain-text HTTP response."""
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"text/plain; charset=utf-8")],
        }
    )
    await send({"type": "http.response.body", "body": text.encode("utf-8")})


def _header(scope: dict, name: str) -> str:
    """Return a request header value (case-insensitive), or ''."""
    wanted = name.lower().encode("latin-1")
    for key, value in scope.get("headers", []):
        if key.lower() == wanted:
            return value.decode("latin-1")
    return ""


# ---------------------------------------------------------------------------
# Request handlers
# ---------------------------------------------------------------------------


async def _handle_webhook(scope: dict, receive, send) -> None:
    """Validate, parse, and fully process one Telegram update."""
    # Verify the shared secret first — cheap and fails closed.
    if WEBHOOK_SECRET:
        received = _header(scope, "X-Telegram-Bot-Api-Secret-Token")
        if received != WEBHOOK_SECRET:
            logger.warning("Webhook secret mismatch")
            await _send_text(send, 401, "Unauthorized")
            return

    body = await _read_body(receive)
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        logger.error("Invalid JSON in webhook request: %s", exc)
        await _send_text(send, 400, "Bad Request")
        return

    application = await _get_application()
    update = Update.de_json(payload, application.bot)
    if update is None:
        # Telegram occasionally sends update types we don't model;
        # acknowledge so it doesn't retry indefinitely.
        logger.warning("Could not parse update from payload")
        await _send_text(send, 200, "OK")
        return

    # Process the update to completion BEFORE responding: once the
    # response is sent, Vercel may freeze this instance at any moment.
    try:
        await application.process_update(update)
    except Exception:  # noqa: BLE001 — never let Telegram see a 5xx and retry-storm
        logger.exception("Unhandled error while processing update")

    await _send_text(send, 200, "OK")


async def _handle_convert(scope: dict, receive, send) -> None:
    """Run one batch of an audio-conversion chain (internal endpoint).

    Called only by the bot itself (utils.self_invoke), never by Telegram
    or end users, so the shared secret is mandatory here.
    """
    if not WEBHOOK_SECRET or _header(scope, INTERNAL_SECRET_HEADER) != WEBHOOK_SECRET:
        logger.warning("Convert endpoint called without a valid secret")
        await _send_text(send, 401, "Unauthorized")
        return

    body = await _read_body(receive)
    try:
        payload = json.loads(body)
        chat_id = int(payload["chat_id"])
        user_id = int(payload["user_id"])
        playlist_id = str(payload["playlist_id"])
        index = int(payload.get("index", 0))
        sent = int(payload.get("sent", 0))
        if not playlist_id or index < 0 or sent < 0:
            raise ValueError("invalid chain parameters")
    except (ValueError, KeyError, TypeError) as exc:
        logger.error("Invalid convert payload: %s", exc)
        await _send_text(send, 400, "Bad Request")
        return

    application = await _get_application()
    await run_audio_batches(
        application.bot,
        chat_id,
        user_id,
        playlist_id,
        index,
        sent,
        time_budget=AUDIO_BATCH_TIME_BUDGET_SECONDS,
    )
    await _send_text(send, 200, "OK")


async def _handle_speed(scope: dict, receive, send) -> None:
    """Run one video speed/trim job (internal endpoint, see handlers.video_handlers)."""
    if not WEBHOOK_SECRET or _header(scope, INTERNAL_SECRET_HEADER) != WEBHOOK_SECRET:
        logger.warning("Speed endpoint called without a valid secret")
        await _send_text(send, 401, "Unauthorized")
        return

    body = await _read_body(receive)
    try:
        payload = json.loads(body)
        job = VideoJob.from_mapping(payload)
    except (ValueError, KeyError, TypeError) as exc:
        logger.error("Invalid speed payload: %s", exc)
        await _send_text(send, 400, "Bad Request")
        return

    application = await _get_application()
    await run_video_job(application.bot, job)
    await _send_text(send, 200, "OK")


async def _handle_merge(scope: dict, receive, send) -> None:
    """Run one video merge job (internal endpoint, see handlers.merge_handlers)."""
    if not WEBHOOK_SECRET or _header(scope, INTERNAL_SECRET_HEADER) != WEBHOOK_SECRET:
        logger.warning("Merge endpoint called without a valid secret")
        await _send_text(send, 401, "Unauthorized")
        return

    body = await _read_body(receive)
    try:
        job = MergeJob.from_mapping(json.loads(body))
    except (ValueError, KeyError, TypeError) as exc:
        logger.error("Invalid merge payload: %s", exc)
        await _send_text(send, 400, "Bad Request")
        return

    application = await _get_application()
    await run_merge_job(application.bot, job)
    await _send_text(send, 200, "OK")


# Diagnostics: known-good tiny video, and the shapes we accept for ?video=.
_DIAG_PATH = "/api/diag"
_DIAG_DEFAULT_VIDEO = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
_VIDEO_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{11}$")


async def _handle_diag(scope: dict, receive, send) -> None:
    """Run one audio download in this environment and report the outcome.

    Lets us see the *real* yt-dlp error text from inside Vercel instead
    of guessing from truncated platform logs. Secret-protected: it can
    trigger outbound downloads, so it must never be publicly callable.
    """
    if not WEBHOOK_SECRET or _header(scope, INTERNAL_SECRET_HEADER) != WEBHOOK_SECRET:
        await _send_text(send, 401, "Unauthorized")
        return

    query = parse_qs(scope.get("query_string", b"").decode("utf-8", "replace"))
    video = (query.get("video") or [_DIAG_DEFAULT_VIDEO])[0]
    client = (query.get("client") or [None])[0]
    user = (query.get("user") or [None])[0]

    if _VIDEO_ID_RE.match(video):
        video = f"https://www.youtube.com/watch?v={video}"
    if not video.startswith(("https://www.youtube.com/", "https://youtu.be/")):
        await _send_text(send, 400, "video must be a YouTube URL or 11-char video ID")
        return

    # Optional: test with a specific user's stored cookies (?user=<id>).
    cookiefile = None
    if user is not None:
        try:
            cookies = await cookie_store.load_cookies(int(user))
        except (ValueError, cookie_store.CookieStoreError) as exc:
            await _send_text(send, 400, f"cookie lookup failed: {exc}")
            return
        if cookies is None:
            await _send_text(send, 200, f"RESULT: no cookies stored for user {user}")
            return
        cookie_path = Path(tempfile.gettempdir()) / f"diag_cookies_{user}.txt"
        cookie_path.write_text(cookies, encoding="utf-8")
        cookiefile = str(cookie_path)

    report = await audio_service.diagnose(video, client, cookiefile)
    if cookiefile:
        Path(cookiefile).unlink(missing_ok=True)
    logger.info("Diagnostics run:\n%s", report)
    await _send_text(send, 200, report)


def _request_path(scope: dict) -> str:
    """The path the client actually requested.

    ``vercel.json`` rewrites every request to ``/api/index``, and newer
    Vercel runtimes hand the app the *rewritten* path, so the rewrite
    also passes the original one as ``?__path=``. Older runtimes (and
    local runs) still see the original path in ``scope["path"]``.
    """
    query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
    original = (query.get("__path") or [""])[0]
    if original.startswith("/"):
        return original.rstrip("/") or "/"
    return scope["path"]


async def app(scope: dict, receive, send) -> None:
    """ASGI application entry point picked up by Vercel."""
    if scope["type"] != "http":
        return

    method = scope["method"]
    path = _request_path(scope)

    if method == "POST" and path == WEBHOOK_PATH:
        await _handle_webhook(scope, receive, send)
    elif method == "POST" and path == CONVERT_ENDPOINT_PATH:
        await _handle_convert(scope, receive, send)
    elif method == "POST" and path == SPEED_ENDPOINT_PATH:
        await _handle_speed(scope, receive, send)
    elif method == "POST" and path == MERGE_ENDPOINT_PATH:
        await _handle_merge(scope, receive, send)
    elif method == "GET" and path == _DIAG_PATH:
        await _handle_diag(scope, receive, send)
    elif method in ("GET", "HEAD") and path in _HEALTH_PATHS:
        await _send_text(send, 200, "OK - YouTube Playlist Extractor Bot is running")
    else:
        await _send_text(send, 404, "Not Found")
