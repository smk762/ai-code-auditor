"""Data for the findings pages of the web app (``auditor/routes/findings.py``): the list, the trend, one finding.

The list and the trend are parts of ``ui_runs.findings_data``, the whole answer ``/audit/findings.json`` gives, so the
numbers can't differ between them.
"""
from __future__ import annotations

import re
import sys
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from sqlalchemy import select

from auditor import pack_feedback, ui, ui_packs, ui_runs, ui_wiki
from auditor.agent_pack import (
    BULK_WONTFIX_MAX,
    OVERRIDE_PREFIX,
    AgentCodingPack,
    WontfixCloses,
    bulk_wontfix_others,
    load_pack,
    wontfix_closes,
)
from auditor.db import AuditRun, FindingRecord
from auditor.run_views import SUCCESS_STATUSES, resolve_run

SAME_FILE_LIMIT = 20
_FALSE_POSITIVE = re.compile(r"false[ _-]positive|(the )?finding is wrong|not a (bug|defect)\b", re.IGNORECASE)
_FIXED = re.compile(r"fixed\b|already (fixed|handled)\b", re.IGNORECASE)
_SEE_FEEDBACK = re.compile(r"\b(see|in) (the )?(pack(['’]s)? )?feedback\b", re.IGNORECASE)


def _run_ref(run: dict[str, Any] | None) -> dict[str, Any] | None:
    return {k: run[k] for k in ("run_id", "pipeline", "started_at")} if run else None


def _sum(counts: Iterable[dict[str, int]]) -> int:
    return sum(sum(c.values()) for c in counts)


def findings_list(run_id: str = "", *, output_dir: str | Path, **filters: Any) -> dict[str, Any] | None:
    """One page of a run's findings with its severity × repo matrix. The history comes as one line of totals per repo
    (``trend``) and of all repos (``trend_all``); the packs to hand over, as their ids."""
    d = ui_runs.findings_data(run_id, output_dir=output_dir, **filters)
    if d is None:
        return None
    facets = {k: d["facets"].get(k, []) for k in ("repos", "sources", "types")}
    packs = d["packs"] or {"by_status": {}, "open_total": 0, "open": []}
    return {
        **{k: d[k] for k in ("matrix", "matrix_prev", "pack_matrix", "delta", "total", "filtered_total", "findings",
                             "filters")},
        "run": _run_ref(d["run"]),
        "previous": _run_ref(d["previous"]),
        "facets": facets,
        "trend": {r: [_sum([p["by_repo"].get(r, {})]) for p in d["history"]] for r in facets["repos"]},
        "trend_all": [_sum(p["by_repo"].values()) for p in d["history"]],
        "packs": {"by_status": packs["by_status"], "open_total": packs["open_total"],
                  "open_ids": [p["id"] for p in packs["open"]]},
    }


def findings_trends(run_id: str = "", *, output_dir: str | Path) -> dict[str, Any] | None:
    """Findings per run up to *run_id* (default: the newest), and what agents have done with the packs of the findings
    its last point counts: each repo's from its latest audit, as a run of some repos leaves the others there."""
    d = ui_runs.findings_data(run_id, limit=1, output_dir=output_dir)
    if d is None:
        return None
    last = d["history"][-1]["by_repo"] if d["history"] else {}
    return {"run": _run_ref(d["run"]), "history": d["history"],
            "pack_matrix": ui_runs.pack_matrix_of(_latest_audits(d["history"], last), output_dir)}


def why_kind(note: str, decided_at: str, feedback: dict[str, Any] | None, closes: WontfixCloses) -> str:
    """What sort of reason a wontfix has, from how its note opens; ``other`` when the note doesn't say in those words.
    ``bulk``: one note closed so many packs at once that nobody checked this one (the bar of #645). A pack with
    *feedback* of its own was checked, however many share a note like "see feedback"."""
    if not feedback and bulk_wontfix_others(note, decided_at, closes) >= BULK_WONTFIX_MAX:
        return "bulk"
    said = note.strip().removeprefix(OVERRIDE_PREFIX)
    category = feedback.get("category") if feedback else ""
    if _FALSE_POSITIVE.match(said) or category == "false_positive":
        return "false_positive"
    if _FIXED.match(said) or category == "already_fixed":
        return "fixed"
    return "other" if said or feedback else "none"


def _latest_audits(history: list[dict[str, Any]], repos: Iterable[str]) -> dict[str, set[str]]:
    """run_id -> the *repos* whose latest audit in *history* it is: where the last point's numbers for them come from."""
    out: dict[str, set[str]] = {}
    for repo in repos:
        audit = next(p["run_id"] for p in reversed(history) if repo in p["scanned_repos"])
        out.setdefault(audit, set()).add(repo)
    return out


def _wontfix_after(d: dict[str, Any], output_dir: str | Path) -> list[dict[str, Any]]:
    """The wontfix findings behind the last point of *d*'s history: a repo its run didn't scan counts there with its
    latest audit, so its findings come from that run. *d* is ``findings_data``'s, filtered to wontfix."""
    counted = d["history"][-1]["wontfix"] if d["history"] else {}
    found = []
    for audit, repos in _latest_audits(d["history"], counted).items():
        of = d if audit == d["run"]["run_id"] else ui_runs.findings_data(
            audit, pack_status="wontfix", limit=sys.maxsize, output_dir=output_dir)
        found += [f for f in (of or {}).get("findings", []) if f["repo"] in repos]
    return sorted(found, key=ui_runs.finding_order)


def findings_wontfix(run_id: str = "", *, output_dir: str | Path) -> dict[str, Any] | None:
    """The findings the trend leaves out of a run's column as wontfix, the most severe first, each with the note that
    closed its pack. A note that is empty or only points at the pack's feedback comes with the last verdict there."""
    d = ui_runs.findings_data(run_id, pack_status="wontfix", limit=sys.maxsize, output_dir=output_dir)
    if d is None:
        return None
    findings = _wontfix_after(d, output_dir)
    closes = wontfix_closes(output_dir) if findings else {}
    rows = []
    for f in findings:
        pack_id = f["pack"]["id"]
        data = load_pack(output_dir, pack_id) or {}
        note, at = str(data.get("status_note") or "").strip(), str(data.get("status_updated_at") or "")
        said = pack_feedback.verdicts(pack_feedback.for_pack(output_dir, pack_id)) \
            if not note or _SEE_FEEDBACK.search(note) else []
        feedback = said[-1] if said else None
        rows.append({
            **{k: f[k] for k in ("id", "repo", "path", "line", "severity", "title", "source")},
            "pack_id": pack_id, "decided_at": at or None, "note": note,
            "feedback": str(feedback.get("message") or "") if feedback else "",
            "kind": why_kind(note, at, feedback, closes),
        })
    return {"run": _run_ref(d["run"]), "findings": rows, "by_kind": dict(Counter(r["kind"] for r in rows))}


def _in_file(session: Any, run_id: str, f: dict[str, Any]) -> list[dict[str, Any]]:
    rows = session.execute(select(FindingRecord).where(
        FindingRecord.run_id == run_id, FindingRecord.repo == f["repo"], FindingRecord.file_path == f["file_path"],
    ).order_by(FindingRecord.id)).scalars().all()
    return [ui_runs._finding_dict(r) for r in rows]


def _sighting(session: Any, run: AuditRun | None, f: dict[str, Any], mine: list[dict[str, Any]]) -> dict[str, Any] | None:
    """*run* and the same finding in it (``finding`` is None when that run didn't report it), and whether the run
    couldn't review all of the file (over budget, cache-only miss)."""
    if run is None:
        return None
    hit = ui_runs.counterpart(f, mine, _in_file(session, run.run_id, f))
    return {
        "run_id": run.run_id, "started_at": run.started_at.isoformat() if run.started_at else None,
        "finding": {k: hit[0][k] for k in ("id", "title", "severity", "line")} | {"reworded": hit[1]} if hit else None,
        "unreviewed": ui_runs.unreviewed(run.metadata_json or {}, f),
    }


def _audits_around(session: Any, run: AuditRun, repo: str) -> tuple[AuditRun | None, AuditRun | None]:
    """The last finished run of this pipeline before *run* that scanned *repo*, and the newest one after it. A run that
    didn't scan the repo says nothing about its findings."""
    if run.started_at is None:
        return None, None

    def first(when: Any) -> AuditRun | None:
        q = select(AuditRun).where(
            AuditRun.pipeline == run.pipeline, AuditRun.status.in_(SUCCESS_STATUSES), when,
        ).order_by(AuditRun.started_at.desc())
        # Read in batches until one scanned the repo: a limit would hide the scans of a repo left out for that long.
        with session.scalars(q, execution_options={"yield_per": ui_runs.BASELINE_LOOKBACK}) as runs:
            return next((r for r in runs if repo in ((r.metadata_json or {}).get("scanned_repos") or [])), None)

    return first(AuditRun.started_at < run.started_at), first(AuditRun.started_at > run.started_at)


def _pack_text(output_dir: str | Path, ref: dict[str, Any] | None) -> dict[str, Any] | None:
    """The finding's pack with what it says is wrong and what to do, as safe HTML. A findings row keeps only the
    title."""
    data = load_pack(output_dir, ref["id"]) if ref else None
    if ref is None or data is None:
        return None
    pack = AgentCodingPack.from_dict(data, fallback_id=ref["id"])
    return {
        **ref,
        "title": str(pack.narrative.get("title") or ref["id"]),
        "description_html": ui.render_markdown(str(pack.narrative.get("description") or ""), id_prefix="what-"),
        "recommendation_html": ui.render_markdown(pack._brief_text()[0], id_prefix="fix-"),
        "draft_pr_url": str((pack.repair or {}).get("draft_pr_url") or ""),
        "merged_prs": ui_packs.merged_prs(output_dir, pack.work_item_id),
    }


def finding_detail(finding_id: int, output_dir: str | Path) -> dict[str, Any] | None:
    """One stored finding: its run, the same finding in the run before and in the newest one, its pack, the other
    findings in its file, and the wiki pages about that file. None for an unknown id."""
    with ui._db_session() as s:
        rec = s.get(FindingRecord, finding_id)
        if rec is None:
            return None
        f = ui_runs._finding_dict(rec)
        run = resolve_run(s, rec.run_id)
        mine = _in_file(s, rec.run_id, f)
        previous, newest = (_sighting(s, r, f, mine)
                            for r in (_audits_around(s, run, f["repo"]) if run else (None, None)))
        out = {
            "finding": f,
            "run": {"run_id": rec.run_id, "pipeline": run.pipeline if run else "",
                    "started_at": run.started_at.isoformat() if run and run.started_at else None},
            "previous": previous,
            "newest": newest,
        }
    others = sorted((m for m in mine if m["id"] != f["id"]), key=lambda m: (ui_runs._sev_rank(m), m["line"]))
    return out | {
        "pack": _pack_text(output_dir, ui_runs._pack_lookup(output_dir).get((f["repo"], f["file_path"], f["title"]))),
        "same_file": others[:SAME_FILE_LIMIT],
        "same_file_total": len(others),
        "wiki": ui_wiki.pages_about(output_dir, f["repo"], f["path"]),
    }
