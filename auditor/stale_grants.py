"""The stale agent PRs the cleanup crew may work although they are drafts: written by :mod:`auditor.stale_prs`, read by
:mod:`auditor.unblock`. Below both, so neither imports the other.

A PR that touches something sensitive is a draft until a person merges it, and :func:`auditor.unblock.state_of` calls
a draft ``draft``: no bot takes it. House rules §2 reserve only its merge, so the nightly duty lists here the ones that
went stale and that no person holds. While a listing lasts, :func:`worked_as` gives the block the PR would show if it
were ready. The labels are read again each time, and a hold put on since ends it: for ``needs-human``, which the server
puts on too, the file keeps whether it was on at the listing (one taken off and put on again meanwhile isn't noticed).

``stale_grants.json`` in the output dir, ``{url: {at, until, held}}``.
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
_CLAUSES = re.compile(r"\.(?:\s|$)|[()\u2014\u2013;,]| - ")
# A PR its own Draft: line says can't go on yet. Among the reasons the word is enough; in what explains them (each clause
# by itself) it has to open the clause, or the clause names the PR, the issue or the decision it waits for.
_BLOCKED = re.compile(r"(?<![-\w])blocked\b", re.IGNORECASE)
_WAITS_ON = re.compile(
    r"\A\W*blocked\b"
    r"|\b(?:wait(?:s|ing)?|depends?|after|needs|until|on top of|stacked on)\b.*?(?:#\d|/(?:pull|issues)/\d|\bPR \d)"
    r"|\b(?:wait(?:s|ing)?|needs|pending|until)\b.{0,30}?\b(?:decision|decides?)\b"
    r"|\b(?:owner|person|user|somebody|someone)(?:['\u2019]s)? (?:to |must |has to )?(?:decision|decides?)\b", re.IGNORECASE)
_DRAFT_LINE = re.compile(r"^[ \t]*\**Draft:\**[ \t]*(.*)$", re.IGNORECASE | re.MULTILINE)


def stated(body: str | None) -> frozenset[str]:
    """The reasons a ``Draft:`` line gives, without what explains them; empty for no line or no reason."""
    m = _DRAFT_LINE.search(body or "")
    return (pr_labels.draft_reasons(f"Draft: {_REASONS_END.split(m.group(1), maxsplit=1)[0]}") if m else None) or frozenset()


def draft_blocks(body: str | None, labels: set[str]) -> str:
    """Why a draft's own ``Draft:`` line keeps agents off it, or "". With a ``touches-*`` label a missing line says
    nothing (a session leaves such a PR a draft: :mod:`auditor.pr_progress`), nor does one naming the sensitive area in
    its own words. Without one, only ``evidence`` and ``sensitive`` are reasons an agent can work past."""
    m = _DRAFT_LINE.search(body or "")
    if m and (_BLOCKED.search(_REASONS_END.split(m.group(1), maxsplit=1)[0])
              or any(_WAITS_ON.search(c) for c in _CLAUSES.split(m.group(1)))):
        return "its `Draft:` line says it waits on something else"
    if labels & pr_labels.TOUCHES:
        return ""
    reasons = stated(body)
    if reasons and reasons <= {pr_labels.DRAFT_EVIDENCE, pr_labels.DRAFT_SENSITIVE}:
        return ""
    return "it is a draft for a reason its `Draft:` line doesn't give in the rules' words"


def active(output_dir: str | Path, now: datetime) -> dict[str, bool]:
    """The URLs whose listing still lasts, and whether ``needs-human`` was on when it was made. An unreadable file lists none: the drafts wait, as they did before."""
    try:
        rows = read_map(Path(output_dir) / NAME)
    except (OSError, ValueError):
        return {}
    now = now if now.tzinfo else now.replace(tzinfo=UTC)
    got = {}
    for url, row in rows.items():
        try:
            until = datetime.fromisoformat(str(row.get("until") or ""))
        except ValueError:
            continue
        if (until if until.tzinfo else until.replace(tzinfo=UTC)) > now:
            got[url] = row.get("held") is True
    return got


def grant(output_dir: str | Path, url: str, *, now: datetime, until: datetime, held: bool) -> None:
    """List *url* until *until*, *held* when ``needs-human`` is on; what has run out goes."""
    file = Path(output_dir) / NAME
    with locked(file):
        live = active(output_dir, now)
        try:
            rows = {u: r for u, r in read_map(file).items() if u in live}
        except ValueError:  # unreadable, so it lists none: written anew
            rows = {}
        rows[url] = {"at": now.isoformat(timespec="seconds"), "until": until.isoformat(timespec="seconds"),
                     "held": held}
        atomic_write_text(file, json.dumps(rows, indent=1, sort_keys=True))


def worked_as(view: Mapping[str, Any], *, held: bool) -> dict[str, Any] | None:
    """*view* as the ready PR a listed draft is worked as; None for one that stays a draft to everyone: a person
    approved it for the landing queue (a push would end that), ``needs-human`` went on since the listing (*held*: it was
    on then), or its ``Draft:`` line says it waits."""
    names = {str((lb or {}).get("name") or "").lower() for lb in view.get("labels") or []}
    if pr_labels.APPROVED_TO_LAND in names or (pr_labels.NEEDS_HUMAN in names and not held) \
            or draft_blocks(str(view.get("body") or ""), names):
        return None
    return {**view, "isDraft": False}
