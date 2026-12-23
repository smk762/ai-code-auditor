"""Agent PRs the merge route refused because ``dev`` changed the lines next to their changes (#1432's
``dev_moved_here``): who takes them from there.

A PR's diff is against the commit it branched from, so a validated change can sit among other lines on ``dev`` by the
time it merges, and the merge route refuses it (:mod:`auditor.server_merge`). Nothing used to act on that refusal: the
merge bot asked again every 15 minutes and the PR waited for a person. Now each refusal is marked here, by the PR's
head, and the cleanup crew takes it in two steps:

1. **Merge dev in.** While the PR's head is the one refused, the conflict bot sees the PR as ``conflict``
   (:func:`blocks`): a session as its author merges ``origin/dev`` into the branch and pushes. Its prompt says why
   (:data:`PROBLEM`).
2. **Validate again.** The new head's diff is against today's ``dev``, so no validated run matches it yet. Once the
   head has moved (:func:`due`), the merge bot sends that diff to ``validate_patch`` once, as the PR's author, and
   only where the new diff changes exactly the lines the author's own run validated: then the one thing that changed
   is ``dev``. Anything else pushed to the branch is not credited to the author here. The mark goes after that one
   try, whatever it answers; a call that fails before the server answers is tried again, :data:`TRIES` times in all.
   The merge is asked for as usual once the run is recorded.

A red PR parked as ``blocked-by-dev`` takes the same two steps once dev has the fix (:mod:`auditor.dev_blocked`, code
:data:`DEV_FIXED`), and one parked as ``waiting-for-pr`` once the PR it waits for has merged (:mod:`auditor.waiting_pr`).

``pack_loop/dev_moved.json``, ``{url: {head, code, at, tries, error}}``. Nothing here merges, validates or decides:
the merge route and validate_patch do.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auditor.fsutil import atomic_write_text
from auditor.pr_lease import REPORT_DIR, locked

NAME = "dev_moved.json"
TRIES = 3  # calls that fail before the server answers, before the mark goes
DEV_FIXED = "dev_fixed"  # not a refusal: a red PR waits for the fix dev now has (auditor/dev_blocked.py)
CODES = ("dev_moved_here",)  # the merge route's refusals that merging dev in answers
PROBLEM = ("dev changed the lines next to this PR's changes after they were validated, so the merge route won't "
           "merge it. Merge origin/dev into the branch even if it merges cleanly, commit, and push: if that changed "
           "none of the PR's own lines, the merge bot validates the new diff and asks for the merge. If it needed a "
           "conflict fix, validate the new diff yourself with validate_patch.")
FIXED_PROBLEM = ("its CI is red for a reason outside the PR, and dev has the fix since. Merge origin/dev "
                 "into the branch even if it merges cleanly, commit, and push. Change nothing else: CI runs again on "
                 "the new head. If it needed a conflict fix, validate the new diff yourself with validate_patch.")


def _file(out: Path) -> Path:
    return Path(out) / REPORT_DIR / NAME


def load(out: Path) -> dict[str, dict[str, Any]]:
    try:
        got = json.loads(_file(out).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): v for k, v in got.items() if isinstance(v, dict)} if isinstance(got, dict) else {}


def _update(out: Path, url: str, **fields: Any) -> None:
    file = _file(out)
    file.parent.mkdir(parents=True, exist_ok=True)
    with locked(file):
        rows = load(out)
        if fields:
            rows[url] = {**rows.get(url, {}), **fields}
        else:
            rows.pop(url, None)
        atomic_write_text(file, json.dumps(rows, indent=1, sort_keys=True))


def mark(out: Path, url: str, head: str, code: str, *, now: datetime | None = None) -> None:
    """The merge route refused *url* at *head* with *code*: dev is to be merged in."""
    _update(out, url, head=head, code=code, tries=0, error="", at=(now or datetime.now(UTC)).isoformat(timespec="seconds"))


def clear(out: Path, url: str) -> None:
    if url in load(out):
        _update(out, url)


def blocks(out: Path, url: str, head: str) -> bool:
    """Whether *url* at *head* waits for dev to be merged in: its head is still the one refused."""
    row = load(out).get(url) or {}
    return bool(head) and row.get("head") == head


def shown(out: Path, url: str, head: str, state: str) -> str:
    """*state*, or ``conflict`` where *url* at *head* waits for dev to be merged in: a green PR the merge route refused,
    or a red one dev has the fix for. A refused PR that has since gone red is red."""
    row = load(out).get(url) or {}  # read once: the merge bot may clear the mark at any time
    if not head or row.get("head") != head:
        return state
    fixed = row.get("code") == DEV_FIXED
    return "conflict" if state == ("red" if fixed else "green") else state


def problem(out: Path, url: str, head: str) -> str:
    """What to tell the session that merges dev into *url*, or "" when it isn't marked."""
    row = load(out).get(url) or {}
    if not head or row.get("head") != head:
        return ""
    return FIXED_PROBLEM if row.get("code") == DEV_FIXED else PROBLEM


def due(out: Path, url: str, head: str) -> str:
    """The refused head, where *url* has moved on from it to *head* (dev merged in, or anything else pushed) and is
    to be validated again; else ""."""
    row = load(out).get(url) or {}
    refused = str(row.get("head") or "")
    return refused if refused and head and refused != head else ""


def failed(out: Path, url: str, error: str) -> bool:
    """A try at validating *url* again failed before the server answered. Whether it is tried again: after
    :data:`TRIES` the mark goes."""
    tries = int((load(out).get(url) or {}).get("tries") or 0) + 1
    if tries >= TRIES:
        clear(out, url)
        return False
    _update(out, url, tries=tries, error=error[:300])
    return True
