"""The PRs that wait only for the owner's word, and what every other held PR still misses.

``GET /audit/prs/approvals.json`` and the section on the pull requests page. Read-only on purpose: an approval is the
``approved-to-land`` label a person puts on, on GitHub, and nothing here writes one or lifts a hold. The sort is
:mod:`auditor.pr_sort`'s; this adds who reviewed each PR (:mod:`auditor.review_records`), why it is held, and the exact
steps to land it. Those follow :func:`auditor.landing_queue._approval`: a hold still on when the label goes on turns the
approval down, so the hold comes off first, and a push takes the approval away.
"""
from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auditor import landing_entries, pr_labels, pr_sort, review_records

logger = logging.getLogger(__name__)

MAX_AGE_S = 300  # a page reading every repo: a claim's snapshot is used when there is a newer one
OFF = (pr_labels.NEEDS_HUMAN, pr_labels.HUMAN_ONLY)  # the holds a person takes off before approving, in this order
# What a passed status says it goes by (pre_merge_review.check): the commit that was reviewed, which may not be the newest
_REVIEWED = re.compile(r"reviewed at \S+ on ([0-9a-f]{12})\b")
TURNED_DOWN = (
    f"Approved while {pr_labels.NEEDS_HUMAN} was still on? The server takes {pr_labels.APPROVED_TO_LAND} off again and "
    f"says so in a comment. Take {pr_labels.NEEDS_HUMAN} off, then add {pr_labels.APPROVED_TO_LAND} once more.")
AFTER_PUSH = f"A push after the approval takes it away: add {pr_labels.APPROVED_TO_LAND} again once you have read the change."


def steps(row: Mapping[str, Any], *, queue: bool) -> dict[str, Any]:
    """``{how, why, steps}``: ``label`` where the landing queue may merge the PR, else ``github``, where the owner does."""
    have = set(row["labels"])
    ready = ["On GitHub, press Ready for review."] if row["draft"] else []
    why = ("it changes a file with a code owner" if row["owned"] else "it comes from a fork" if row["fork"]
           else "" if queue else "its repo has no landing queue")
    if why:
        return {"how": "github", "why": f"The server won't merge it: {why}.",
                "steps": ["Read the change.", *ready, "Merge it on GitHub."]}
    off = " and ".join(name for name in OFF if name in have)
    # without it the hold comes back while the touches-* label, which stays, still says why
    lift = f", and add {pr_labels.HOLD_LIFTED} so it doesn't come back" if have & pr_labels.TOUCHES else ""
    return {"how": "label", "why": "", "steps": ["Read the change.", *ready, f"Take {off} off{lift}.",
                                                f"Last, add {pr_labels.APPROVED_TO_LAND}."]}


def _held_for(row: Mapping[str, Any]) -> list[dict[str, str]]:
    """Why it is held: each reason label with what it means, or that the hold gives none."""
    have = set(row["labels"])
    names = sorted((have & pr_labels.HUMAN_REASONS) - {pr_labels.HUMAN_ONLY})
    if pr_labels.HUMAN_ONLY in have:
        names.insert(0, pr_labels.HUMAN_ONLY)
    return [{"label": n, "what": pr_labels.LABELS[n].description} for n in names] or [
        {"label": pr_labels.NEEDS_HUMAN, "what": "No label says why: see its comments"}]


def _review(row: Mapping[str, Any], records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Who reviewed it and what came of it: the review of the newest commit, or of the earlier one the status says still
    counts (:mod:`auditor.review_carry`). A review whose own fixes are that commit counts as one of it."""
    named = _REVIEWED.match(row["review_note"]) if row["review"] == "passed" else None
    commit = named.group(1) if named else row["head"]
    mine = [r for r in records if r["pr"] == row["number"] and commit
            and any(str(sha or "").startswith(commit) for sha in (r["head"], r["fix_head"]))]
    r = mine[0] if mine else None  # newest first
    return {"state": row["review"], "note": row["review_note"], "reviewer": r["reviewer"] if r else "",
            "outcome": r["outcome"] if r else "", "findings": r["findings"] if r else None,
            "fixed": r["fixed"] if r else None, "same_agent": bool(r and r["same_agent"])}


def _row(row: Mapping[str, Any], records: Sequence[Mapping[str, Any]], *, queue: bool) -> dict[str, Any]:
    return {**{k: row[k] for k in ("repo", "number", "title", "url", "head", "days", "additions", "deletions", "files",
                                   "author", "draft", "ci")},
            "held_for": _held_for(row), "review": _review(row, records), **steps(row, queue=queue)}


def by_label(repo: str) -> bool:
    """Whether a label approves a PR of *repo*: the landing queue takes approved PRs there."""
    try:
        cfg = landing_entries.load_config()
    except Exception:  # the page then sends the owner to GitHub's own merge button, which always works
        logger.exception("approval list: the landing queue's config can't be read")
        return False
    return cfg.enabled and repo in cfg.repos


def _repos(out: Path) -> list[str]:
    """The repos agents have a PR open in, as far as this host knows: one the pack loop gave to a person too."""
    from auditor import unblock

    return sorted({p["repo"] for p in unblock.tracked(out, handed=True).values() if p["repo"]})


def build(output_dir: str | Path, *, repos: Iterable[str] | None = None, now: datetime | None = None) -> dict[str, Any]:
    """The whole list. A repo GitHub can't be read for, or whose PRs can't be worked out, is in
    ``unread`` with why, never silently missing."""
    out = Path(output_dir)
    now = now or datetime.now(UTC)
    ready: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    unheld: list[dict[str, Any]] = []
    unread: list[dict[str, str]] = []
    groups: Counter[str] = Counter()
    names = _repos(out) if repos is None else list(repos)

    def read(repo: str) -> list[dict[str, Any]] | str:
        """The repo's PRs, sorted, a ``ready`` one with its row as ``listed``; or why there are none to show."""
        try:
            got = pr_sort.rows(out, repo, pr_sort.snapshot(out, repo, max_age_s=MAX_AGE_S), now=now)
            queue, records = by_label(repo), review_records.listing(out, repo=repo, limit=1000)["records"]
            return [{**r, "listed": _row(r, records, queue=queue)} if r["group"] == "ready" else r for r in got]
        except pr_sort.Unreadable as exc:
            return str(exc)
        except Exception as exc:  # one repo's odd record must not take the others' list away
            logger.exception("approval list: the PRs of %s couldn't be worked out", repo)
            return f"its PRs couldn't be worked out ({type(exc).__name__})"

    with ThreadPoolExecutor(max_workers=4) as pool:
        lists = dict(zip(names, pool.map(read, names), strict=True))
    for repo, got in lists.items():
        if isinstance(got, str):
            unread.append({"repo": repo, "why": got})
            continue
        groups.update(r["group"] for r in got)
        ready += [r["listed"] for r in pr_sort.group(got, "ready")]
        for r in pr_sort.group(got, "person"):
            kept = {k: r[k] for k in ("repo", "number", "title", "url", "days", "author", "ci", "missing", "why")}
            (held if set(r["labels"]) & pr_sort.HELD else unheld).append(kept)
    for rows in (ready, held, unheld):
        rows.sort(key=lambda r: (-r["days"], r["repo"], r["number"]))
    held.sort(key=lambda r: len(r["missing"]))  # stable: the nearest to ready first, oldest first among equals
    counts = Counter(k for r in held for k in r["missing"])
    alone = Counter(r["missing"][0] for r in held if len(r["missing"]) == 1)
    return {"ready": ready, "held": held, "unheld": unheld, "unread": unread,
            "missing": [{"key": k, "what": what, "count": counts[k], "only": alone[k]}
                        for k, what in pr_sort.MISSING.items() if counts[k]],
            "groups": {g: groups[g] for g in pr_sort.GROUPS}, "notes": [TURNED_DOWN, AFTER_PUSH]}
