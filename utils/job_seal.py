"""Keep users' data out of public GitHub Actions logs.

In a public repository anyone can read a run's logs, and every step's log
shows its env, including the ``JOB`` input. So the bot **seals** the job
(chat, message and file ids) before dispatching it, and the runner opens it
again. Both sides already hold the bot token, so the key comes from it and
needs no extra setup. (The videos passed between runners are sealed too:
``scripts/artifact.sh``.)

On the runner, ``mask_in_logs`` tells GitHub to hide the user's ids and
the bot's username anywhere they would appear in the log afterwards.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from collections.abc import Mapping
from typing import Any

from cryptography.fernet import Fernet

from config.constants import get_bot_token


def _fernet() -> Fernet:
    digest = hashlib.sha256(b"github-job:" + get_bot_token().encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def seal(payload: Mapping[str, Any]) -> str:
    """The job as an opaque string for the ``job`` workflow input."""
    text = json.dumps(payload, separators=(",", ":"))
    return _fernet().encrypt(text.encode()).decode()


def open_job(text: str) -> dict[str, Any]:
    """The job back from ``seal`` (plain JSON is accepted too, for local runs)."""
    if text.lstrip().startswith("{"):
        return json.loads(text)
    return json.loads(_fernet().decrypt(text.encode()))


def mask_in_logs(*values: object) -> None:
    """On GitHub Actions, hide these values in the rest of the run's log."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    for value in values:
        text = str(value or "").strip()
        if text:
            print(f"::add-mask::{text}", flush=True)
