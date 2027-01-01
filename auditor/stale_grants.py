"""The stale agent PRs the cleanup crew may work although they are drafts: written by :mod:`auditor.stale_prs`, read by
:mod:`auditor.unblock`. Below both, so neither imports the other.

A PR that touches something sensitive is a draft until a person merges it, and :func:`auditor.unblock.state_of` calls
a draft ``draft``: no bot takes it. House rules §2 reserve only its merge, so the nightly duty lists here the ones that
went stale and that no person holds. While a listing lasts, :func:`worked_as` gives the block the PR would show if it
were ready. The labels are read again each time: a hold put on since ends it, whatever the file says.

``stale_grants.json`` in the output dir, ``{url: {at, until}}``.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auditor import pr_labels
from auditor.fsutil import atomic_write_text
from auditor.pr_lease import locked, read_map

NAME = "stale_grants.json"
# Only the reasons themselves count, the line up to its first full stop, bracket or dash: what follows explains them.
_REASONS_END = re.compile(r"\.(?:\s|$)|[(\u2014\u2013;]| - ")
# A PR its own Draft: line says can't go on yet: on another PR or on somebody's decision.
_WAITS_ON = re.compile(r"(?<![-\w])blocked\b|\b(?:wait(?:s|ing)?|depends?|after|needs)\b[^.;]{0,40}#\d", re.IGNORECASE)
_DRAFT_LINE = re.compile(r"^[ \t]*\**Draft:\**[ \t]*(.*)$", re.IGNORECASE | re.MULTILINE)


def draft_blocks(body: str | None, labels: set[str]) -> str:
    """Why a draft's own ``Draft:`` line keeps agents off it, or "". With a ``touches-*`` label a missing line says
    nothing (a session leaves such a PR a draft: :mod:`auditor.pr_progress`), nor does one naming the sensitive area in
    its own words. Without one, only ``evidence`` and ``sensitive`` are reasons an agent can work past."""
    m = _DRAFT_LINE.search(body or "")
    if m and _WAITS_ON.search(_REASONS_END.split(m.group(1), maxsplit=1)[0]):
        return "its `Draft:` line says it waits on something else"
    if labels & pr_labels.TOUCHES:
        return ""
    reasons = pr_labels.draft_reasons(f"Draft: {_REASONS_END.split(m.group(1), maxsplit=1)[0]}") if m else None
    if reasons and reasons <= {pr_labels.DRAFT_EVIDENCE, pr_labels.DRAFT_SENSITIVE}:
        return ""
    return "it is a draft for a reason its `Draft:` line doesn't give in the rules' words"


def active(output_dir: str | Path, now: datetime) -> frozenset[str]:
    """The URLs whose listing still lasts. An unreadable file lists none: the drafts wait, as they did before."""
    try:
        rows = read_map(Path(output_dir) / NAME)
    except (OSError, ValueError):
        return frozenset()
    now = now if now.tzinfo else now.replace(tzinfo=UTC)
    got = set()
    for url, row in rows.items():
        try:
            until = datetime.fromisoformat(str(row.get("until") or ""))
        except ValueError:
            continue
        if (until if until.tzinfo else until.replace(tzinfo=UTC)) > now:
            got.add(url)
    return frozenset(got)


def grant(output_dir: str | Path, url: str, *, now: datetime, until: datetime) -> None:
    """List *url* until *until*; what has run out goes."""
    file = Path(output_dir) / NAME
    with locked(file):
        live = active(output_dir, now)
        try:
            rows = {u: r for u, r in read_map(file).items() if u in live}
        except ValueError:  # unreadable, so it lists none: written anew
            rows = {}
        rows[url] = {"at": now.isoformat(timespec="seconds"), "until": until.isoformat(timespec="seconds")}
        atomic_write_text(file, json.dumps(rows, indent=1, sort_keys=True))


def worked_as(view: Mapping[str, Any]) -> dict[str, Any] | None:
    """*view* as the ready PR a listed draft is worked as; None for one that stays a draft to everyone: a person
    approved it for the landing queue (a push would end that), or its ``Draft:`` line says it waits."""
    names = {str((lb or {}).get("name") or "").lower() for lb in view.get("labels") or []}
    if pr_labels.APPROVED_TO_LAND in names or draft_blocks(str(view.get("body") or ""), names):
        return None
    return {**view, "isDraft": False}
