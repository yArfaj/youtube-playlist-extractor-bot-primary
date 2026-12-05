"""Hand heavy jobs to a GitHub Actions runner (``workflow_dispatch``).

Vercel functions get ~512 MB of /tmp and 300 s, too little for 2 GB
videos. A GitHub-hosted runner has 14+ GB of disk and a 6-hour limit,
for free, so large speed jobs are dispatched to
``.github/workflows/speed.yml`` instead, which runs
``scripts/run_speed_job.py`` with the same job parameters.

Configured with two env vars:

- ``GITHUB_DISPATCH_TOKEN`` — fine-grained token scoped to this repo
  with "Actions: Read and write".
- ``GITHUB_DISPATCH_REPO`` — ``owner/name`` of this repository.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import Any

import aiohttp

from utils.job_seal import seal

logger = logging.getLogger(__name__)

_WORKFLOW_FILE = "speed.yml"
_REF = "main"


def is_configured() -> bool:
    """Whether jobs can be dispatched to GitHub Actions."""
    return bool(os.environ.get("GITHUB_DISPATCH_TOKEN") and os.environ.get("GITHUB_DISPATCH_REPO"))


async def dispatch(job: Mapping[str, Any], workflow: str = _WORKFLOW_FILE, **plain: str) -> bool:
    """Start ``workflow`` (the speed one by default); ``True`` if GitHub accepted it.

    ``job`` goes as the sealed ``job`` input (``utils.job_seal``: run logs are
    public); ``plain`` inputs go as they are, so never put user data in them.
    """
    repo = os.environ["GITHUB_DISPATCH_REPO"]
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches"
    headers = {
        "Authorization": f"Bearer {os.environ['GITHUB_DISPATCH_TOKEN']}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    body = {"ref": _REF, "inputs": {"job": seal(job), **plain}}
    try:
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session,
            session.post(url, json=body, headers=headers) as response,
        ):
            if response.status in (200, 204):
                return True
            logger.error(
                "GitHub dispatch rejected (%d): %s", response.status, await response.text()
            )
            return False
    except aiohttp.ClientError as exc:
        logger.error("GitHub dispatch failed: %s", exc)
        return False
