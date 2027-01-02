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

Left out: a pack blocked on another repo, as the hand-off leaves it out, until its block ends, and one a fixed comparison sample is waiting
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

from auditor import pack_feedback, person_packs, untrusted, work

KINDS = ("urgent", "file", "person", "decide")
MAX_ASKED = 600  # characters of a refusal shown on its task; the brief has it whole
MIN_FILE_PACKS = 5  # fewer than this and the loop's one pack at a time does as well
_SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")


def _task(kind: str, repo: str, entries: list[dict[str, Any]], base_url: str, why: str = "",
          refusals: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """One task: *entries* in work order, of which a hand-off takes the first ``work.MAX_HANDOFF``. *refusals* is
    the feedback a ``decide`` task's pack was refused with."""
    packs = sorted(entries, key=work.work_order)
    sev = Counter(str(e.get("severity") or "").upper() for e in packs)
    first = packs[0]
    ids = [str(e["id"]) for e in packs[:work.MAX_HANDOFF]]
    return {"kind": kind, "repo": repo, "path": work.repo_path(first), "title": str(first.get("title") or first["id"]),
            "why": why, "severity": next((s for s in _SEVERITIES if sev[s]), ""),
            "by_severity": {s: sev[s] for s in _SEVERITIES if sev[s]}, "packs": len(packs), "ids": ids,
            "reported": sorted({str(f.get("category")) for f in refusals or ()}),
            "asked": " ".join(str(refusals[-1].get("message") or "").split())[:MAX_ASKED] if refusals else "",
            # where a person answers a refused pack; "" for the other kinds
            "decide_url": work.decision_page(base_url, ids[0]) if kind == "decide" else "",
            "url": f"{base_url.rstrip('/')}/audit/work/handoff?repo={quote(repo, safe='')}"
                   f"&ids={quote(','.join(ids), safe=',')}{'&named=1' if kind == 'decide' else ''}&format=text"}


def _rank(t: dict[str, Any], entries: list[dict[str, Any]]) -> tuple[Any, ...]:
    """Urgent first, in the order the loop works packs (``work.work_order``), then files, then a person's: those by how
    many MEDIUM packs one PR could clear, then by all, then by their first pack's place in that same order. Last the
    refused ones, in the work order."""
    by = t["by_severity"]
    size = (0, 0) if t["kind"] in ("urgent", "decide") else (-by.get("MEDIUM", 0), -t["packs"])
    return KINDS.index(t["kind"]), *size, min(work.work_order(e) for e in entries)


def tasks(output_dir: str | Path, base_url: str) -> list[dict[str, Any]]:
    """Every repo's tasks, the most worth doing first."""
    from auditor import clear_packs

    out = Path(output_dir)
    sampled = clear_packs.awaiting_sample(out)
    undecided = clear_packs.to_decide(out, sampled=sampled)
    decide: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    groups: list[tuple[str, str, str, list[dict[str, Any]]]] = []
    files: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for e in work.work_entries(out):
        pid = str(e.get("id") or "")
        if not pid or str(e.get("status") or "open") not in work.HANDED_OVER or pid in sampled:
            continue
        if pack_feedback.blocked_on_repo(out, pid):
            continue
        repo, why = str(e["repo"]), person_packs.person_only(e)
        if pid in undecided:
            decide.append((_task("decide", repo, [e], base_url, why, undecided[pid]), [e]))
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
    ranked = [(_task(kind, repo, es, base_url, why), es) for kind, repo, why, es in groups] + decide
    return [t for t, es in sorted(ranked, key=lambda x: _rank(*x))]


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
                  + (f" | needs a person: {t['why']}" if t["why"] else ""),
                  f"   curl -s \"{t['url']}\"",
                  *([f"   the user answers at {t['decide_url']}"] if t["decide_url"] else [])]
    if tasks_:
        lines += ["", "What each is about, by number: path | title | why agents refused it.", untrusted.NOTE, "",
                  untrusted.block("\n".join(f"{n}. " + " | ".join(" ".join(str(t[k]).split()) for k in ("path", "title", "asked"))
                                            for n, t in enumerate(tasks_, start=1)))]
    return "\n".join(lines) + "\n"
