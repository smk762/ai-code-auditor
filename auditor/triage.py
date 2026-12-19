"""Triage (``/ui/work/triage``): the few tasks per repo worth a person's daytime session, out of thousands of open packs.

The nightly loop takes packs one at a time, so it gains most from what a session does better: the urgent ones now,
many packs in one file in a single PR, and what the loop may not touch. :func:`listing` sorts a repo's open packs into
those three kinds of task, each pack in at most one:

* ``urgent``: one CRITICAL or HIGH pack;
* ``file``: a file with at least :data:`MIN_FILE_PACKS` open packs, worth one PR, not counting those whose feedback
  stops the loop (``pack_loop.BLOCKING_FEEDBACK``: judged wrong, too big for one PR, or untestable);
* ``person``: a file (or a pack with none) whose change needs a person (``pack_loop.person_only``), so no night clears it.

Left out: a pack blocked on another repo, as the hand-off leaves it out, and one a fixed comparison sample is waiting
for (working it would cost that comparison a result).

``GET /audit/work/triage`` (MCP ``triage_list``) reads the pack index and claims nothing. A task is picked up through
the hand-off every page uses (``GET /audit/work/handoff``, MCP ``work_handoff``), and its packs leave the list once an
agent claims them.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import quote

from auditor import pack_feedback, work

KINDS = ("urgent", "file", "person")
MIN_FILE_PACKS = 5  # fewer than this and the loop's one pack at a time does as well
_SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")


def _task(kind: str, repo: str, entries: list[dict[str, Any]], base_url: str, why: str = "") -> dict[str, Any]:
    """One task: *entries* in work order, of which a hand-off takes the first ``work.MAX_HANDOFF``."""
    packs = sorted(entries, key=work.work_order)
    sev = Counter(str(e.get("severity") or "").upper() for e in packs)
    first = packs[0]
    ids = [str(e["id"]) for e in packs[:work.MAX_HANDOFF]]
    return {"kind": kind, "repo": repo, "path": work.repo_path(first), "title": str(first.get("title") or first["id"]),
            "why": why, "severity": next((s for s in _SEVERITIES if sev[s]), ""),
            "by_severity": {s: sev[s] for s in _SEVERITIES if sev[s]}, "packs": len(packs), "ids": ids,
            "url": f"{base_url.rstrip('/')}/audit/work/handoff?repo={quote(repo, safe='')}"
                   f"&ids={quote(','.join(ids), safe=',')}&format=text"}


def _rank(t: dict[str, Any]) -> tuple[Any, ...]:
    """Urgent first, then files, then a person's. Files by how many MEDIUM packs one PR could clear, then by all."""
    by = t["by_severity"]
    return (KINDS.index(t["kind"]), _SEVERITIES.index(t["severity"]) if t["kind"] == "urgent" else 0,
            -by.get("MEDIUM", 0), -t["packs"], t["repo"], t["path"], t["ids"][0])


def tasks(output_dir: str | Path, base_url: str) -> list[dict[str, Any]]:
    """Every repo's tasks, the most worth doing first."""
    from auditor import clear_packs, pack_loop

    out = Path(output_dir)
    sampled = clear_packs.awaiting_sample(out)
    found: list[dict[str, Any]] = []
    files: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for e in work.work_entries(out):
        pid = str(e.get("id") or "")
        if not pid or str(e.get("status") or "open") not in work.HANDED_OVER or pid in sampled:
            continue
        if pack_feedback.blocked_on_repo(out, pid):
            continue
        repo, why = str(e["repo"]), pack_loop.person_only(e)
        if str(e.get("severity") or "").upper() in work.FIRST_SEVERITIES:
            found.append(_task("urgent", repo, [e], base_url, why))
            continue
        path = work.repo_path(e)
        if why:
            files["person", repo, path or pid, why].append(e)
        elif path and not any(f.get("category") in pack_loop.BLOCKING_FEEDBACK for f in pack_feedback.for_pack(out, pid)):
            files["file", repo, path, ""].append(e)
    found += [_task(kind, repo, es, base_url, why) for (kind, repo, _, why), es in files.items()
              if kind == "person" or len(es) >= MIN_FILE_PACKS]
    return sorted(found, key=_rank)


def listing(output_dir: str | Path, repo: str = "", *, kind: str = "", base_url: str, limit: int = 50,
            offset: int = 0) -> dict[str, Any]:
    """One page of *repo*'s tasks (every repo's when empty), of one *kind* or all.

    ``repos`` counts each repo's tasks per kind, for the picker; ``counts`` the chosen repo's, whatever the kind."""
    every = tasks(output_dir, base_url)
    per_repo: dict[str, Counter[str]] = defaultdict(Counter)
    for t in every:
        per_repo[t["repo"]][t["kind"]] += 1
    here = [t for t in every if not repo or t["repo"] == repo]
    rows = [t for t in here if not kind or t["kind"] == kind]
    counts = Counter(t["kind"] for t in here)
    return {"repo": repo, "kind": kind, "tasks": rows[offset:offset + limit], "total": len(rows), "limit": limit,
            "offset": offset, "counts": {k: counts[k] for k in KINDS}, "min_file_packs": MIN_FILE_PACKS,
            "repos": [{"repo": r, **{k: c[k] for k in KINDS}} for r, c in sorted(per_repo.items())]}
