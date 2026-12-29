"""What the readers of a PR share, :func:`auditor.unblock.gh_view`, :func:`auditor.pack_loop.gh_view` and (its token
alone) :mod:`auditor.chancellor_forge`: the read-only App token for a repo the host's token can't read, and the re-read
while GitHub doesn't know whether a PR merges. Below them all, so none imports another.
"""
from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Mapping
from typing import Any

logger = logging.getLogger(__name__)

_PR_URL = re.compile(r"\Ahttps://github\.com/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/pull/\d{1,9}\Z")

UNKNOWN_RETRIES = 2
UNKNOWN_WAIT_S = 3.0
# actions: a private repo's workflow runs, without which a replaced cancelled run reads as red (check_runs)
_APP_READ = {"checks": "read", "statuses": "read", "actions": "read", "pull_requests": "read", "contents": "read",
             "metadata": "read"}


def app_read_token(url: str) -> str:
    """A read-only agent-App token for PR *url*'s repo, "" where the App isn't set up here or doesn't cover it."""
    m = _PR_URL.match(url)
    return app_read_token_for(m.group(1)) if m else ""


def app_read_token_for(slug: str) -> str:
    """:func:`app_read_token` for the repo ``owner/name``."""
    from auditor import agent_box, merge_app

    try:
        return merge_app.tokens_for(agent_box.app_settings()).token(slug, _APP_READ)
    except (agent_box.BoxRefused, merge_app.MintError) as exc:
        logger.warning("no App token to read %s: %s", slug, exc)
        return ""


def merge_unknown(v: Mapping[str, Any]) -> bool:
    """Whether GitHub hasn't yet worked out if open PR *v* merges, so a state other than conflict proves nothing."""
    return str(v.get("state") or "").upper() == "OPEN" and str(v.get("mergeable") or "").upper() == "UNKNOWN"


def settled(url: str, read: Callable[[str], dict[str, Any]]) -> dict[str, Any]:
    """*read* of PR *url*, again while GitHub hasn't worked out whether the open PR merges."""
    view = read(url)
    for _ in range(UNKNOWN_RETRIES):
        if not merge_unknown(view):
            break
        time.sleep(UNKNOWN_WAIT_S)
        view = read(url)
    return view
