"""aiohttp app exposing the Telegram webhook and a health endpoint.

Used in webhook (production) mode the same app handles both — the
webhook POST path plus the GET endpoints required by Render.com style
health checks. In polling (local) mode the same builder is reused
without the webhook route so the health checks still work.
"""

from __future__ import annotations

import logging

from aiohttp import web
from telegram import Update
from telegram.ext import Application

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public builder
# ---------------------------------------------------------------------------


def build_web_app(
    application: Application,
    *,
    webhook_path: str | None = None,
    secret_token: str | None = None,
) -> web.Application:
    """Build the aiohttp app exposing health endpoints and (optionally) the webhook.

    Args:
        application: The configured python-telegram-bot ``Application``.
        webhook_path: If provided, register a POST handler at this path
            that forwards updates into the application. Leave ``None`` in
            polling mode.
        secret_token: Optional shared secret. When set, incoming webhook
            requests must echo it via the
            ``X-Telegram-Bot-Api-Secret-Token`` header or they are
            rejected with HTTP 401.
    """
    app = web.Application()
    _register_health_routes(app)
    if webhook_path:
        app.router.add_post(
            webhook_path,
            _make_webhook_handler(application, secret_token),
        )
    return app


# ---------------------------------------------------------------------------
# Route registration
# ---------------------------------------------------------------------------


def _register_health_routes(app: web.Application) -> None:
    """Wire up the three health-check endpoints expected by hosting platforms.

    ``add_get`` here also implicitly accepts HEAD (aiohttp's default
    ``allow_head=True``), so uptime monitors that probe with HEAD —
    Render's checks, UptimeRobot, etc. — get a clean 200 instead of 501.
    """
    app.router.add_get("/", _health)
    app.router.add_get("/health", _health)
    app.router.add_get("/ping", _ping)


async def _health(_: web.Request) -> web.Response:
    return web.Response(text="OK - YouTube Playlist Extractor Bot is running")


async def _ping(_: web.Request) -> web.Response:
    return web.Response(text="The server is awake!")


def _make_webhook_handler(application: Application, secret_token: str | None):
    """Return an aiohttp handler that forwards Telegram updates."""

    async def webhook(request: web.Request) -> web.Response:
        # Verify the shared secret first — cheap and fails closed.
        if secret_token:
            received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if received != secret_token:
                logger.warning("Webhook secret mismatch from %s", request.remote)
                return web.Response(status=401, text="Unauthorized")

        try:
            payload = await request.json()
        except Exception as exc:  # noqa: BLE001 — aiohttp/json variations
            logger.error("Invalid JSON in webhook request: %s", exc)
            return web.Response(status=400, text="Bad Request")

        update = Update.de_json(payload, application.bot)
        if update is None:
            # Telegram occasionally sends update types we don't model;
            # acknowledge so it doesn't retry indefinitely.
            logger.warning("Could not parse update from payload")
            return web.Response(text="OK")

        await application.update_queue.put(update)
        return web.Response(text="OK")

    return webhook
