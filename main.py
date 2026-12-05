#!/usr/bin/env python3

"""Entry point for the YouTube Playlist Extractor Telegram Bot.

Decides between polling and webhook mode, builds the
``python-telegram-bot`` ``Application``, registers handlers, and starts
the right runtime. Webhook mode is selected when ``WEBHOOK_URL`` is set
(or when the bot is running on Render).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal

from aiohttp import web
from telegram import Update
from telegram.ext import Application

from config.constants import (
    IS_RENDER,
    LOGGING_FORMAT,
    WEBHOOK_SECRET,
    WEBHOOK_URL,
    get_bot_token,
    get_port,
)
from core.application import build_application, register_commands
from utils.webhook_server import build_web_app

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Application wiring
# ---------------------------------------------------------------------------


def _configure_logging() -> None:
    logging.basicConfig(format=LOGGING_FORMAT, level=logging.INFO)


def _should_use_webhook() -> bool:
    """We run a webhook whenever a public URL is available."""
    return IS_RENDER or bool(WEBHOOK_URL)


# ---------------------------------------------------------------------------
# Async runtimes
# ---------------------------------------------------------------------------


async def _run(application: Application, port: int) -> None:
    """Run the bot until SIGINT / SIGTERM, in whichever mode is configured."""
    use_webhook = _should_use_webhook()
    webhook_path = f"/{application.bot.token}" if use_webhook else None

    web_app = build_web_app(
        application,
        webhook_path=webhook_path,
        secret_token=WEBHOOK_SECRET,
    )

    # Cross-platform shutdown signal — set by signal handlers below.
    stop_event = asyncio.Event()
    _install_shutdown_signals(stop_event)

    # Bind the HTTP port FIRST so the hosting platform's port-scan check
    # passes promptly. Updates arriving before the dispatcher is started
    # safely queue up in ``application.update_queue``.
    runner = await _start_http_server(web_app, port)
    try:
        async with application:
            await application.start()
            await register_commands(application.bot)
            if use_webhook:
                await _register_webhook(application)
            else:
                await application.updater.start_polling()

            logger.info(
                "Bot running (mode=%s, port=%d)",
                "webhook" if use_webhook else "polling",
                port,
            )

            try:
                await stop_event.wait()
            finally:
                if not use_webhook and application.updater is not None:
                    await application.updater.stop()
                await application.stop()
    finally:
        await runner.cleanup()
        logger.info("Bot shut down cleanly")


async def _register_webhook(application: Application) -> None:
    """Tell Telegram where to POST updates (and rotate any old webhook)."""
    public_url = (WEBHOOK_URL or "").rstrip("/") + f"/{application.bot.token}"
    await application.bot.delete_webhook()
    await application.bot.set_webhook(
        url=public_url,
        secret_token=WEBHOOK_SECRET,
        allowed_updates=Update.ALL_TYPES,
    )
    logger.info("Webhook registered: %s", public_url)


async def _start_http_server(web_app: web.Application, port: int) -> web.AppRunner:
    """Start the aiohttp server bound to all interfaces on ``port``."""
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=port)
    await site.start()
    return runner


def _install_shutdown_signals(stop_event: asyncio.Event) -> None:
    """Translate SIGINT / SIGTERM into setting ``stop_event``."""
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        # Windows + ProactorEventLoop don't support add_signal_handler;
        # KeyboardInterrupt still works there, which is sufficient.
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    _configure_logging()

    # This bot is deployed on Vercel; a leftover Render service that
    # auto-deploys this repo would re-register the Telegram webhook to
    # itself on every boot (hijacking all updates) while lacking the
    # Vercel-managed environment (blob store, secrets). Refuse to run
    # there so a forgotten service can't break production.
    if IS_RENDER:
        logger.error(
            "Render deployments are not supported anymore — this bot runs on "
            "Vercel. Exiting so the Telegram webhook is not hijacked. "
            "Please suspend or delete the Render service."
        )
        return

    token = get_bot_token()
    port = get_port()
    application = build_application(token)

    try:
        asyncio.run(_run(application, port))
    except KeyboardInterrupt:
        logger.info("Bot stopped by user")


if __name__ == "__main__":
    main()
