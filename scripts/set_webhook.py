#!/usr/bin/env python3

"""One-time helper: point Telegram at the Vercel deployment.

Run this ONCE after deploying (and again only if the deployment URL or
secret changes):

    python scripts/set_webhook.py https://your-app.vercel.app

Reads ``TELEGRAM_BOT_TOKEN`` and ``WEBHOOK_SECRET_TOKEN`` from the
environment (or a local ``.env``). The secret is REQUIRED here because a
public serverless URL without one would accept forged updates from
anyone who discovers it — set the exact same value in the Vercel
project's environment variables before running this script.
"""

from __future__ import annotations

import asyncio
import os
import sys

from dotenv import load_dotenv
from telegram import Bot, Update

# Path must match WEBHOOK_PATH in api/index.py.
WEBHOOK_PATH = "/api/webhook"


def _fail(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(1)


def _read_config() -> tuple[str, str, str]:
    """Return (token, secret, base_url) or exit with a helpful message."""
    load_dotenv()

    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        _fail("TELEGRAM_BOT_TOKEN is not set (in the environment or .env).")

    secret = os.getenv("WEBHOOK_SECRET_TOKEN")
    if not secret:
        _fail(
            "WEBHOOK_SECRET_TOKEN is not set. Generate one with:\n"
            '  python -c "import secrets; print(secrets.token_urlsafe(32))"\n'
            "then set it BOTH in your .env (for this script) and in the "
            "Vercel project's environment variables."
        )

    if len(sys.argv) != 2:
        _fail(f"Usage: python {sys.argv[0]} https://your-app.vercel.app")
    base_url = sys.argv[1].rstrip("/")
    if not base_url.startswith("https://"):
        _fail("The deployment URL must start with https:// (Telegram requires TLS).")

    return token, secret, base_url


async def _register(token: str, secret: str, base_url: str) -> None:
    webhook_url = base_url + WEBHOOK_PATH
    async with Bot(token) as bot:
        # Drop any previous webhook first so the switch is clean.
        await bot.delete_webhook()
        await bot.set_webhook(
            url=webhook_url,
            secret_token=secret,
            allowed_updates=Update.ALL_TYPES,
        )
        info = await bot.get_webhook_info()

    print(f"Webhook registered: {info.url}")
    if info.last_error_message:
        print(f"Note — Telegram reported a previous delivery error: {info.last_error_message}")


def main() -> None:
    token, secret, base_url = _read_config()
    asyncio.run(_register(token, secret, base_url))


if __name__ == "__main__":
    main()
