"""The GitHub token from the environment, in one leaf module so anything can read it without importing the
merge poller (and through it the merge hook)."""

from __future__ import annotations

import os


def github_token() -> str:
    return (
        os.getenv("GITHUB_TOKEN")
        or os.getenv("GH_TOKEN")
        or os.getenv("AI_AUDIT_GITHUB_TOKEN")
        or ""
    ).strip()
