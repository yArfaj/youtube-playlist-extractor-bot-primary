"""Fire-and-forget self-invocation for chaining serverless work.

Vercel freezes a serverless instance the moment it responds, so a job
that outlives one invocation (e.g. converting 50+ playlist tracks to
audio) is split into a *chain*: each invocation POSTs the next batch's
parameters to this same deployment's internal endpoint and deliberately
abandons the response after the request has been delivered (via a short
read timeout). The receiving endpoint authenticates the call with the
shared webhook secret.

On long-running hosts (local polling, Render) chaining is unnecessary —
``can_self_invoke()`` returns ``False`` there and callers just keep
processing in-process.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

import aiohttp

from config.constants import WEBHOOK_SECRET

logger = logging.getLogger(__name__)

# Header carrying the shared secret on internal (bot → itself) requests.
INTERNAL_SECRET_HEADER = "X-Internal-Secret"

# How long to wait for the (intentionally abandoned) response before
# treating the request as delivered.
_FIRE_AND_FORGET_READ_SECONDS = 2.0


def get_public_base_url() -> str | None:
    """Return this deployment's public https base URL, if known.

    ``PUBLIC_BASE_URL`` wins as an explicit override; otherwise Vercel's
    system env var ``VERCEL_PROJECT_PRODUCTION_URL`` (a bare domain)
    provides it automatically.
    """
    explicit = os.environ.get("PUBLIC_BASE_URL")
    if explicit:
        return explicit.rstrip("/")
    vercel_domain = os.environ.get("VERCEL_PROJECT_PRODUCTION_URL")
    if vercel_domain:
        return f"https://{vercel_domain}"
    return None


def can_self_invoke() -> bool:
    """Whether serverless chaining is available (and needed) here.

    Requires all three: running on Vercel (``VERCEL`` env var), a shared
    secret to authenticate the internal call, and a known public URL.
    """
    return bool(os.environ.get("VERCEL")) and bool(WEBHOOK_SECRET) and bool(get_public_base_url())


async def fire_and_forget_json(path: str, payload: dict[str, Any]) -> bool:
    """POST ``payload`` to our own deployment and don't await the work.

    Returns ``True`` when the request was delivered (including the
    expected case where reading the response times out because the
    receiving invocation is busy doing the actual work), ``False`` on
    any delivery failure — callers should then fall back to asking the
    user to resume manually.
    """
    base_url = get_public_base_url()
    if base_url is None or not WEBHOOK_SECRET:
        return False

    url = base_url + path
    timeout = aiohttp.ClientTimeout(
        connect=10,
        sock_read=_FIRE_AND_FORGET_READ_SECONDS,
    )
    try:
        async with (
            aiohttp.ClientSession(timeout=timeout) as session,
            session.post(
                url,
                json=payload,
                headers={INTERNAL_SECRET_HEADER: WEBHOOK_SECRET},
            ) as response,
        ):
            if response.status >= 400:
                logger.error("Self-invoke %s rejected with HTTP %d", path, response.status)
                return False
            return True
    except (TimeoutError, asyncio.TimeoutError):
        # Expected: the request was fully sent and the next invocation is
        # running; we just don't wait the minutes it needs to finish.
        return True
    except aiohttp.ClientError as exc:
        logger.error("Self-invoke %s failed: %s", path, exc)
        return False
