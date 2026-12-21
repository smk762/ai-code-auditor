"""Agent PRs the merge route refused because ``dev`` changed the lines next to their changes (#1432's
``dev_moved_here``): who takes them from there.

A PR's diff is against the commit it branched from, so a validated change can sit among other lines on ``dev`` by the
time it merges, and the merge route refuses it (:mod:`auditor.server_merge`). Nothing used to act on that refusal: the
merge bot asked again every 15 minutes and the PR waited for a person. Now each refusal is marked here, by the PR's
head, and the cleanup crew takes it in two steps:

1. **Merge dev in.** While the PR's head is the one refused, the conflict bot sees the PR as ``conflict``
   (:func:`blocks`): a session as its author merges ``origin/dev`` into the branch and pushes. Its prompt says why
   (:data:`PROBLEM`).
2. **Validate again.** The new head's diff is against today's ``dev``, so no validated run matches it yet. On its next
   pass the merge bot sends that diff to ``validate_patch`` once, as the PR's author (:func:`due`, :func:`sent`), then
   asks for the merge as usual once the run is recorded. A run that takes longer than the bot's call goes on in the
   server. If the same head is refused again, it is marked again.

``pack_loop/dev_moved.json``, ``{url: {head, code, at, validated_head, validated_at}}``. Nothing here merges,
validates or decides: the merge route and validate_patch do.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auditor.fsutil import atomic_write_text
from auditor.pr_lease import REPORT_DIR, locked

NAME = "dev_moved.json"
CODES = ("dev_moved_here",)  # the merge route's refusals that merging dev in answers
PROBLEM = ("dev changed the lines next to this PR's changes after they were validated, so the merge route won't "
           "merge it. Merge origin/dev into the branch even if it merges cleanly, commit, and push: the merge bot "
           "validates the new diff and asks for the merge.")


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
    _update(out, url, head=head, code=code, at=(now or datetime.now(UTC)).isoformat(timespec="seconds"))


def clear(out: Path, url: str) -> None:
    if url in load(out):
        _update(out, url)


def blocks(out: Path, url: str, head: str) -> bool:
    """Whether *url* at *head* waits for dev to be merged in: its head is still the one refused."""
    row = load(out).get(url) or {}
    return bool(head) and row.get("head") == head


def due(out: Path, url: str, head: str) -> bool:
    """Whether *url*'s new *head* (dev merged in since the refusal) still needs its one validation."""
    row = load(out).get(url) or {}
    return bool(row) and bool(head) and row.get("head") != head and row.get("validated_head") != head


def sent(out: Path, url: str, head: str, *, now: datetime | None = None) -> None:
    _update(out, url, validated_head=head, validated_at=(now or datetime.now(UTC)).isoformat(timespec="seconds"))
