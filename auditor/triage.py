"""Triage (``/ui/work/triage``): the few tasks per repo worth a person's daytime session, out of thousands of open packs.

The nightly loop takes packs one at a time, so it gains most from what a session does better: the urgent ones now,
many packs in one file in a single PR, and what the loop may not touch. :func:`listing` sorts a repo's open packs into
those four kinds of task, each pack in at most one:

* ``urgent``: one CRITICAL or HIGH pack;
* ``file``: a file with at least :data:`MIN_FILE_PACKS` open packs, worth one PR;
* ``person``: a file (or a pack with none) whose change needs a person (``person_packs.person_only``), so no night clears it;
* ``decide``: one pack agents refused (``clear_packs.to_decide``), whatever its severity. No selection offers it
  again until a person decides, so it is in no other task. ``reported`` has the categories it was refused with and
  ``asked`` the latest report; its hand-off has the agent put the options and their costs to the user, who answers at
  ``decide_url`` (``/ui/decisions``). The user's choice names the pack, so the hand-off passes the cap on open PRs
  (``auditor/pr_cap.py``).

Each task says when its packs were last reported (``seen_at``, the longest ago) and when pack GC may close the first of
them for age (``expires_at``, :func:`auditor.pack_gc.expires_at`; "" when none can: only some kinds expire, and a pack
waiting for a person's decision doesn't until they answer). ``sort`` orders the whole list by either.

Left out: a pack blocked on another repo, as the hand-off leaves it out, until its block ends, and one a fixed comparison sample is waiting
for (working it would cost that comparison a result).

``GET /audit/work/triage`` (MCP ``triage_list``) reads the pack index and claims nothing. A task is picked up through
the hand-off every page uses (``GET /audit/work/handoff``, MCP ``work_handoff``), and its packs leave the list once an
agent claims them.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from auditor import pack_feedback, person_packs, untrusted, work

KINDS = ("urgent", "file", "person", "decide")
SORTS = {"expires": "expires_at", "oldest": "seen_at"}  # a sort's name → the date it goes by, earliest first
MAX_ASKED = 600  # characters of a refusal shown on its task; the brief has it whole
MIN_FILE_PACKS = 5  # fewer than this and the loop's one pack at a time does as well
_SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")


def _task(kind: str, repo: str, entries: list[dict[str, Any]], base_url: str, why: str = "",
          refusals: list[dict[str, Any]] | None = None, expiry: dict[str, datetime] | None = None) -> dict[str, Any]:
    """One task: *entries* in work order, of which a hand-off takes the first ``work.MAX_HANDOFF``, the last of them
    giving way to the first pack to expire when that one comes later. *refusals* is
    the feedback a ``decide`` task's pack was refused with; *expiry* when each pack that can expire does."""
    packs = sorted(entries, key=work.work_order)
    sev = Counter(str(e.get("severity") or "").upper() for e in packs)
    first = packs[0]
    ids = [str(e["id"]) for e in packs]
    soonest = min((i for i in ids if i in (expiry or {})), key=(expiry or {}).__getitem__, default="")
    ids, later = ids[:work.MAX_HANDOFF], ids[work.MAX_HANDOFF:]
    if soonest in later:  # the pack expires_at speaks of: picking the task up for its date must hand it over
        ids[-1] = soonest
    return {"kind": kind, "repo": repo, "path": work.repo_path(first), "title": str(first.get("title") or first["id"]),
            "why": why, "severity": next((s for s in _SEVERITIES if sev[s]), ""),
            "by_severity": {s: sev[s] for s in _SEVERITIES if sev[s]}, "packs": len(packs), "ids": ids,
            "seen_at": _first(work._ts(e.get("detected_at")) for e in packs),
            "expires_at": _first((expiry or {}).get(str(e["id"])) for e in packs),
            "reported": sorted({str(f.get("category")) for f in refusals or ()}),
            "asked": " ".join(str(refusals[-1].get("message") or "").split())[:MAX_ASKED] if refusals else "",
            # where a person answers a refused pack; "" for the other kinds
            "decide_url": work.decision_page(base_url, ids[0]) if kind == "decide" else "",
            "url": f"{base_url.rstrip('/')}/audit/work/handoff?repo={quote(repo, safe='')}"
                   f"&ids={quote(','.join(ids), safe=',')}{'&named=1' if kind == 'decide' else ''}&format=text"}


def _first(dates: Iterable[datetime | None]) -> str:
    """The earliest of *dates* as ISO 8601 UTC, or "" when there is none."""
    return min((d.astimezone(UTC).isoformat() for d in dates if d), default="")


def expiries(out: Path, entries: list[dict[str, Any]], *, now: datetime | None = None) -> dict[str, datetime]:
    """When each of *entries* that can expire does. One blocked or waiting for a person has no date: its clock is stopped."""
    from auditor import blocked_packs, pack_gc
    from auditor.agent_pack import pack_file_path
    from auditor.trust_metrics import load_packs

    now = now or datetime.now(UTC)
    paths = [pack_file_path(out, str(e["id"])) for e in entries if e.get("kind") in pack_gc.TTL_KINDS]
    if not paths:
        return {}
    starts, ttl = blocked_packs.expiry_from(out, now=now), pack_gc.ttl_days()
    found = {p.id: pack_gc.expires_at(p, ttl_days=ttl, expiry_from=starts.get(p.id)) for p in load_packs(out, paths)
             if starts.get(p.id, datetime.min.replace(tzinfo=UTC)) < now}
    return {pid: at for pid, at in found.items() if at}


def _rank(t: dict[str, Any], entries: list[dict[str, Any]]) -> tuple[Any, ...]:
    """Urgent first, in the order the loop works packs (``work.work_order``), then files, then a person's: those by how
    many MEDIUM packs one PR could clear, then by all, then by their first pack's place in that same order. Last the
    refused ones, in the work order."""
    by = t["by_severity"]
    size = (0, 0) if t["kind"] in ("urgent", "decide") else (-by.get("MEDIUM", 0), -t["packs"])
    return KINDS.index(t["kind"]), *size, min(work.work_order(e) for e in entries)


Group = tuple[str, str, str, list[dict[str, Any]]]  # a task before it is drawn: kind, repo, why, its packs' index entries


def _grouped(output_dir: str | Path) -> tuple[list[Group], dict[str, list[dict[str, Any]]]]:
    """Every repo's tasks, unranked, and what each refused pack was refused with."""
    from auditor import clear_packs

    out = Path(output_dir)
    sampled = clear_packs.awaiting_sample(out)
    undecided = clear_packs.to_decide(out, sampled=sampled)
    decide: list[Group] = []
    groups: list[Group] = []
    files: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for e in work.work_entries(out):
        pid = str(e.get("id") or "")
        if not pid or str(e.get("status") or "open") not in work.HANDED_OVER or pid in sampled:
            continue
        if pack_feedback.blocked_on_repo(out, pid):
            continue
        repo, why = str(e["repo"]), person_packs.person_only(e)
        if pid in undecided:
            decide.append(("decide", repo, why, [e]))
            continue
        if pack_feedback.refused(out, pid):  # a block still holds it, under a later report
            continue
        if str(e.get("severity") or "").upper() in work.FIRST_SEVERITIES:
            groups.append(("urgent", repo, why, [e]))
            continue
        path = work.repo_path(e)
        if why:
            files["person", repo, path or pid, why].append(e)
        elif path:
            files["file", repo, path, ""].append(e)
    groups += [(kind, repo, why, es) for (kind, repo, _, why), es in files.items()
               if kind == "person" or len(es) >= MIN_FILE_PACKS]
    return groups + decide, undecided


def groups(output_dir: str | Path) -> list[Group]:
    """Every repo's tasks as their packs' index entries, all of each (a task's ``ids`` are only the first few)."""
    return _grouped(output_dir)[0]


def tasks(output_dir: str | Path, base_url: str) -> list[dict[str, Any]]:
    """Every repo's tasks, the most worth doing first."""
    found, undecided = _grouped(output_dir)
    expiry = expiries(Path(output_dir), [e for *_, es in found for e in es])
    ranked = [(_task(kind, repo, es, base_url, why, undecided[str(es[0]["id"])] if kind == "decide" else None, expiry), es)
              for kind, repo, why, es in found]
    return [t for t, es in sorted(ranked, key=lambda x: _rank(*x))]


def listing(output_dir: str | Path, repo: str = "", *, kind: str = "", base_url: str, limit: int = 50,
            offset: int = 0, sort: str = "") -> dict[str, Any]:
    """One page of *repo*'s tasks (every repo's when empty), of one *kind* or all, the most worth doing first or by a
    date of :data:`SORTS`, a task without one last.

    ``repos`` counts each repo's tasks per kind, for the picker; ``counts`` the chosen repo's, whatever the kind."""
    every = tasks(output_dir, base_url)
    per_repo: dict[str, Counter[str]] = defaultdict(Counter)
    for t in every:
        per_repo[t["repo"]][t["kind"]] += 1
    here = [t for t in every if not repo or t["repo"] == repo]
    rows = [t for t in here if not kind or t["kind"] == kind]
    if by := SORTS.get(sort):
        rows.sort(key=lambda t: (not t[by], t[by]))  # stable: ties keep their rank
    counts = Counter(t["kind"] for t in here)
    return {"repo": repo, "kind": kind, "tasks": rows[offset:offset + limit], "total": len(rows), "limit": limit,
            "offset": offset, "counts": {k: counts[k] for k in KINDS}, "min_file_packs": MIN_FILE_PACKS,
            "repos": [{"repo": r, **{k: c[k] for k in KINDS}} for r, c in sorted(per_repo.items())]}


def as_json(got: dict[str, Any]) -> dict[str, Any]:
    """A :func:`listing` as the route answers it: an agent may read it, so what the scanned repo or an agent wrote is in
    untrusted-data blocks. The page takes the text out again (``unfence`` in web/src/lib/untrusted.ts)."""
    return {**got, "tasks": [untrusted.fields(t, "path", "title", "asked") for t in got["tasks"]]}


def as_text(got: dict[str, Any]) -> str:
    """A :func:`listing` for an agent to read (``format=text``): what the scanned repo or an agent wrote (paths, titles,
    a refusal's message) only in one untrusted-data block, numbered like the tasks."""
    tasks_ = got["tasks"]
    lines = [f"{len(tasks_)} of {got['total']} task(s)" + (f", from number {got['offset'] + 1}" if got["offset"] else "")
             + ". To pick one up, fetch its hand-off and follow it. This list claims nothing.", ""]
    for n, t in enumerate(tasks_, start=1):
        lines += [f"{n}. {t['kind']} | {t['repo']} | {t['severity'] or 'n/a'} | {t['packs']} pack(s): {', '.join(t['ids'])}"
                  + (f" | refused as {', '.join(t['reported'])}" if t["reported"] else "")
                  + (f" | needs a person: {t['why']}" if t["why"] else "")
                  + (f" | last reported {t['seen_at'][:10]}" if t["seen_at"] else "")
                  + (f" | expires {t['expires_at'][:10]}" if t["expires_at"] else ""),
                  f"   curl -s \"{t['url']}\"",
                  *([f"   the user answers at {t['decide_url']}"] if t["decide_url"] else [])]
    if tasks_:
        lines += ["", "What each is about, by number: path | title | why agents refused it.", untrusted.NOTE, "",
                  untrusted.block("\n".join(f"{n}. " + " | ".join(" ".join(str(t[k]).split()) for k in ("path", "title", "asked"))
                                            for n, t in enumerate(tasks_, start=1)))]
    return "\n".join(lines) + "\n"
