"""The heads an agent's own follow-up sessions pushed to its PR, so the new diff is validated as that agent.

A PR's agent is the one whose token validated the exact diff it carries (:mod:`auditor.merge_trust`). The session that
opens a PR validates it, but a later one (a CI fix, a review's fixes, a merge of dev) pushes a new diff and validates
nothing. The PR then credited nobody: the merge route refused it, and once merged it earned its agent no trust.

:func:`mark` notes the head such a session left (``pack_loop.ci_pass``, while it holds the PR's lease), and ``since``:
the head the first of an unbroken run of these sessions started on. Once the PR is green, the merge bot sends its diff
to ``validate_patch`` once, as its author, only where

- the PR's head is still the marked one: a push by anyone else since is nobody's here, and
- the author's own run validated the diff at ``since``: a commit from anyone else before the sessions breaks that.

A head that was tried keeps its row (``tried``), so the next session's push continues the same run.

``pack_loop/followup_heads.json``, ``{url: {head, since, agent, at, tried, tries, error}}``. Nothing here validates or
decides: validate_patch and the merge route do.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auditor.fsutil import atomic_write_text
from auditor.pr_lease import REPORT_DIR, locked

NAME = "followup_heads.json"
TRIES = 3  # calls that fail before the server answers, before the head is given up


def _file(out: Path) -> Path:
    return Path(out) / REPORT_DIR / NAME


def load(out: Path) -> dict[str, dict[str, Any]]:
    try:
        got = json.loads(_file(out).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): v for k, v in got.items() if isinstance(v, dict)} if isinstance(got, dict) else {}


def _write(out: Path, rows: dict[str, dict[str, Any]]) -> None:
    atomic_write_text(_file(out), json.dumps(rows, indent=1, sort_keys=True))


def mark(out: Path, url: str, *, start: str, head: str, agent: str, now: datetime | None = None) -> None:
    """*agent*'s session on its own PR *url* started on *start* and left it at *head*."""
    if not (start and head and agent) or start == head:
        return
    file = _file(out)
    file.parent.mkdir(parents=True, exist_ok=True)
    with locked(file):
        rows = load(out)
        old = rows.get(url) or {}
        goes_on = old.get("head") == start and old.get("agent") == agent and old.get("since")
        rows[url] = {"head": head, "since": old["since"] if goes_on else start, "agent": agent, "tried": "",
                     "tries": 0, "error": "", "at": (now or datetime.now(UTC)).isoformat(timespec="seconds")}
        _write(out, rows)


def due(out: Path, url: str, head: str, agent: str) -> str:
    """The head whose diff *agent* must have validated, where *url* at *head* is to be validated as *agent*; else ""."""
    row = load(out).get(url) or {}
    if not head or row.get("head") != head or row.get("agent") != agent or row.get("tried") == head:
        return ""
    return str(row.get("since") or "")


def tried(out: Path, url: str, head: str) -> None:
    """*head* had its one validation, whatever came of it."""
    with locked(_file(out)):
        rows = load(out)
        if (rows.get(url) or {}).get("head") == head:
            rows[url]["tried"] = head
            _write(out, rows)


def failed(out: Path, url: str, head: str, error: str) -> bool:
    """A try failed before the server answered. Whether *head* is tried again: not after :data:`TRIES`."""
    with locked(_file(out)):
        rows = load(out)
        row = rows.get(url) or {}
        if row.get("head") != head:
            return False
        row.update(tries=int(row.get("tries") or 0) + 1, error=error[:300])
        again = row["tries"] < TRIES
        if not again:
            row["tried"] = head
        _write(out, rows)
        return bool(again)


def prune(out: Path, keep: set[str]) -> None:
    """Drop the rows of PRs not in *keep* (merged or closed)."""
    if not set(load(out)) - keep:
        return
    with locked(_file(out)):
        _write(out, {u: r for u, r in load(out).items() if u in keep})
