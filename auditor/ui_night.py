"""Data for the conductor / night summary page.

A rest session leaves ``reports/conductor/<run_id>/<task>.json`` (one file per mission: the
task and its result) and a mithrandir record (``reports/mithrandir/LATEST.json`` and
``archive/*.json``) with decisions, draft PRs and scanner counts. Mission outcomes are taken
from the mission files: the mithrandir worker stats don't count ``PARTIAL`` missions, and its
``cost_usd_est`` is not filled in, so spend comes from the spend ledger's ``conductor`` lane
inside the session window instead.
"""
from __future__ import annotations

import json
import logging
import re
from collections import Counter
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from auditor.page_section import section
from conductor.scanner_failures import label, scanner_keys

logger = logging.getLogger(__name__)

SESSION_RE = re.compile(r"^rest-(\d{8}T\d{6})-[0-9a-f]+$")
MISSION_STATUSES = ["COMPLETED", "PARTIAL", "FAILED", "ESCALATED"]
# Spend is attributed to a session from its start until the next session (at most this long).
MAX_SESSION_SPAN = timedelta(hours=12)
HISTORY_LIMIT = 30
_SHOWN = ("title", "severity", "recommendation")


def _session_start(run_id: str) -> datetime | None:
    m = SESSION_RE.match(run_id)
    if not m:
        return None
    return datetime.strptime(m.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("night: skip unreadable %s: %s", path, exc)
        return None
    return data if isinstance(data, dict) else None


def _mithrandir_records(output_dir: Path) -> dict[str, dict[str, Any]]:
    """run_id → mithrandir record (archive first, LATEST wins for its run)."""
    root = output_dir / "mithrandir"
    out: dict[str, dict[str, Any]] = {}
    for path in sorted((root / "archive").glob("*.json")) + [root / "LATEST.json"]:
        if path.is_file() and (rec := _read_json(path)) and rec.get("run_id"):
            out[str(rec["run_id"])] = rec
    return out


def _mission(path: Path) -> dict[str, Any] | None:
    data = _read_json(path)
    if data is None:
        return None
    task, result = data.get("task") or {}, data.get("result") or {}
    task_id = str(task.get("id") or result.get("task_id") or path.stem)
    mission = str(task.get("mission") or "")
    # task ids are "<repo>-<mission>-<nnn>"
    repo = task_id.rsplit(f"-{mission}-", 1)[0] if mission and f"-{mission}-" in task_id else task_id
    findings = [f for f in (result.get("findings") or []) if isinstance(f, dict)]
    return {
        "id": task_id,
        "repo": repo,
        "mission": mission,
        "title": task.get("title") or task_id,
        "status": str(result.get("status") or "UNKNOWN").upper(),
        "summary": str(result.get("summary") or ""),
        "escalate_reason": str(result.get("escalate_reason") or ""),
        # title, severity and recommendation are shown: text, whatever JSON the worker put there
        "findings": [
            {k: str(f[k]) if k in _SHOWN and f.get(k) is not None else f.get(k) for k in ("id", "title", "severity", "category", "missing_evidence", "evidence", "recommendation")}
            for f in findings
        ],
    }


def _top_findings(findings: dict[str, Any] | None, missions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The record's top findings. A record that stored none gets the most severe its missions reported, ranked the
    way the conductor ranks them, so this list never reads empty beside a reported finding."""
    stored = (findings or {}).get("top") or []
    if stored:
        return stored
    from conductor.wrapup import top_findings_from_worker_results

    tops = top_findings_from_worker_results([{"repo": m["repo"], "findings": m["findings"]} for m in missions])
    return [t.to_dict() for t in tops]


def _scanner_errors(rec: dict[str, Any] | None) -> list[str]:
    """The record's "repo: error" scanner failures; records before #648 kept them only in ``worker_stats``."""
    rec = rec or {}
    errs = rec.get("scanner_errors")
    if errs is None:
        errs = (rec.get("worker_stats") or {}).get("scanner_errors")
    return [str(e).strip().splitlines()[0] if str(e).strip() else "no error text" for e in errs or []]


def _scanner_repeated(rec: dict[str, Any] | None) -> list[str]:
    """Scanner keys that failed this night and the night before (``conductor.scanner_failures``)."""
    keys = (rec or {}).get("scanner_repeated")
    return [str(k) for k in keys] if isinstance(keys, list) else []


def _cut(text: str, limit: int) -> str:
    """*text* in at most *limit* characters, ending in … when some was dropped."""
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _problems(missions: list[dict[str, Any]], rec: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Things a human should look at, grouped so 12 identical failures read as one line."""
    reasons: dict[str, list[str]] = {}
    decisions = (rec or {}).get("decisions_needed") or []
    asked = {str(d.get("id")) for d in decisions}
    for m in missions:
        if m["status"] in ("ESCALATE", "ESCALATED") and str(m["id"]) in asked:
            continue  # listed below, as the decision it asks for
        # stripped first, so a whitespace-only reason falls through instead of leaving no first line
        summary = str(m.get("summary") or "").strip()
        if m["status"] in ("FAILED", "ESCALATED", "ESCALATE"):  # a worker's own word is ESCALATE
            reason = str(m.get("escalate_reason") or "").strip() or summary or "no reason recorded"
            reasons.setdefault(f"{m['status'].lower()}: {_cut(reason.splitlines()[0], 300)}", []).append(m["id"])
        elif re.search(r"\bnot (available|found)\b", summary, re.IGNORECASE):
            reasons.setdefault(f"incomplete: {_cut(summary.splitlines()[0], 300)}", []).append(m["id"])
    out = [{"kind": "mission", "text": text, "missions": ids} for text, ids in reasons.items()]
    # A scanner's silence is not a clean result (#648): a failed scanner run is a problem to look at.
    repeated = set(_scanner_repeated(rec))
    for err in _scanner_errors(rec):
        again = sorted(repeated & scanner_keys(err))
        out.append({"kind": "scanner", "text": f"scanner failed: {_cut(err, 400)}",
                    "repeated": [label(k) for k in again]})
    for d in decisions:
        # whole: this is what a person is asked to do, and the page has no other place that shows it uncut
        out.append({"kind": "decision", "text": str(d.get("summary") or "").strip(),
                    "repo": d.get("repo"), "id": d.get("id")})
    return out


def _mirror_sync_rows(rows: Any) -> list[dict[str, Any]]:
    """A run's ``mirror_sync`` rows as the page shows them: repo, cause, count and action, from this build's table
    (a cause it doesn't know reads as ``other``), whatever the file held."""
    from conductor.mirrors import FETCH_FAILURE_ACTIONS

    out = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or not r.get("repo"):
            continue
        cause = str(r.get("cause") or "other")
        cause = cause if cause in FETCH_FAILURE_ACTIONS else "other"
        try:
            n = max(0, int(r.get("packs_skipped") or 0))
        except (TypeError, ValueError, OverflowError):
            n = 0
        out.append({"repo": str(r["repo"]), "cause": cause, "packs_skipped": n, "action": FETCH_FAILURE_ACTIONS[cause]})
    return out


def _at(value: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def _pack_loop_runs(output_dir: Path, start: datetime, end: datetime | None) -> list[tuple[datetime, list[Any]]]:
    """Each pack-loop run that began in [*start*, *end*) and skipped a repo for a failed mirror fetch: its start and
    its raw rows. From ``mirror_sync-<date>.jsonl`` (one line per such run), and from ``LATEST.json`` for a run
    written before that log was kept (its reasons classified again, never shown)."""
    from auditor.pack_loop import (
        MIRROR_SYNC,
        MIRROR_SYNC_LOG,
        REPORT_DIR,
        mirror_sync_summary,
    )

    d = output_dir / REPORT_DIR
    runs: dict[str, tuple[datetime, list[Any]]] = {}
    last = (end or datetime.now(UTC)).date()
    day = start.date()
    while day <= last:
        path = d / f"{MIRROR_SYNC_LOG}{day.isoformat()}.jsonl"
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else []
        except OSError:
            lines = []
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            at = _at(row.get("run_started_at")) if isinstance(row, dict) else None
            if at is not None and at >= start and (end is None or at < end):
                runs[str(row["run_started_at"])] = (at, row.get(MIRROR_SYNC))
        day += timedelta(days=1)
    path = d / "LATEST.json"
    rep = _read_json(path) if path.is_file() else None
    at = _at(rep.get("started_at")) if rep else None
    if rep and at is not None and at >= start and (end is None or at < end) and str(rep["started_at"]) not in runs:
        rows = rep.get(MIRROR_SYNC)
        if not isinstance(rows, list):
            pre = rep.get("preflight")
            rows = mirror_sync_summary({}, ((str((o.get("pick") or {}).get("repo") or ""), str(o.get("preflight") or ""))
                                            for o in (pre if isinstance(pre, list) else [])
                                            if isinstance(o, dict) and isinstance(o.get("pick") or {}, dict)))
        runs[str(rep["started_at"])] = (at, rows)
    return sorted(runs.values(), key=lambda r: r[0])


def _mirror_sync_problems(loop: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Each repo the pack loop skipped for a failed mirror fetch: a notice, like a single scanner error."""
    return [{"kind": "mirror_sync", "severity": "notice", "repo": r["repo"], "cause": r["cause"],
             "packs_skipped": r["packs_skipped"], "action": r["action"],
             "text": f"the pack loop's mirror fetch failed ({r['cause']}); "
                     f"{r['packs_skipped']} pack(s) skipped. To do: {r['action']}"}
            for r in (loop or {}).get("rows") or []]


def _conductor_rows(starts: list[datetime]) -> list[tuple]:
    """The conductor lane's ledger rows since the earliest of *starts*: one read of the ledger for every session
    shown, since a read takes about 50 ms with the API's lock held."""
    from auditor.spend_ledger import get_ledger

    return [r for r in get_ledger().rows_since(min(starts).timestamp()) if r[1] == "conductor"] if starts else []


def _spend(rows: list[tuple], start: datetime, end: datetime) -> dict[str, Any]:
    lane = [r for r in rows if start.timestamp() <= r[0] < end.timestamp()]
    return {"usd": round(sum(r[7] for r in lane), 4), "calls": len(lane),
            "input_tokens": sum(r[4] for r in lane), "output_tokens": sum(r[5] for r in lane)}


def _session(output_dir: Path, run_dir: Path, rec: dict[str, Any] | None, end: datetime | None,
             *, ledger: list[tuple] | None, detail: bool, pack_loop: dict[str, Any] | None = None) -> dict[str, Any]:
    missions = [m for p in sorted(run_dir.glob("*.json")) if (m := _mission(p))]
    counts = Counter(m["status"] for m in missions)
    start = _session_start(run_dir.name)
    findings = (rec or {}).get("findings") or {}
    spend = None
    if start and ledger is not None:
        spend = _spend(ledger, start, min(end or start + MAX_SESSION_SPAN, start + MAX_SESSION_SPAN))
    out: dict[str, Any] = {
        "run_id": run_dir.name,
        "started_at": start.isoformat() if start else None,
        "missions_total": len(missions),
        "mission_counts": {s: counts.get(s, 0) for s in MISSION_STATUSES} | {
            s: n for s, n in counts.items() if s not in MISSION_STATUSES},
        "findings_reported": sum(len(m["findings"]) for m in missions),
        "confirmed": findings.get("confirmed"),
        "dismissed": findings.get("dismissed"),
        "manual_review": findings.get("manual_review"),
        "draft_prs": list((rec or {}).get("draft_prs") or []),
        # fixes trust-gated autonomy kept at `report` (#61): confirmed, but no PR
        "autonomy_held": list(((rec or {}).get("worker_stats") or {}).get("autonomy_held") or []),
        # findings from PARTIAL workers: packs, but no PR until a worker finishes checking them
        "unverified_held": list(((rec or {}).get("worker_stats") or {}).get("unverified_held") or []),
        "decisions_needed": len((rec or {}).get("decisions_needed") or []),
        "scanner_errors": _scanner_errors(rec),
        "scanner_repeated": [label(k) for k in _scanner_repeated(rec)],
        "ended_reason": (rec or {}).get("ended_reason"),
        "headline": (rec or {}).get("summary_one_liner"),
        "spend": spend,
    }
    if detail:
        out |= {
            "missions": missions,
            "problems": _problems(missions, rec) + _mirror_sync_problems(pack_loop),
            "pack_loop": pack_loop,
            "window": (rec or {}).get("window"),
            "repos": (rec or {}).get("repos") or [],
            "scanner_counts": (rec or {}).get("scanner_counts") or {},
            "top_findings": _top_findings((rec or {}).get("findings"), missions),
            "briefing_md": (rec or {}).get("body_md") or "",
            "mithrandir_generated_at": (rec or {}).get("generated_at"),
        }
    return out


def _loop_of(output_dir: Path, run_dir: Path, end: datetime | None) -> dict[str, Any] | None:
    """The pack-loop runs that began inside this session's night, from the session's start until the next session's
    (the newest session's night has no end, so a loop run after a night without a session still shows): each repo a
    failed mirror fetch skipped, its last cause and the packs skipped across those runs. None when there were none."""
    start = _session_start(run_dir.name)
    if start is None:
        return None
    runs = _pack_loop_runs(output_dir, start, end)
    if not runs:
        return None
    by_repo: dict[str, dict[str, Any]] = {}
    for _at_, rows in runs:
        for r in _mirror_sync_rows(rows):
            seen = by_repo.get(r["repo"])
            by_repo[r["repo"]] = {**r, "packs_skipped": r["packs_skipped"] + (seen["packs_skipped"] if seen else 0)}
    return {"started_at": runs[-1][0].isoformat(), "runs": len(runs),
            "rows": [by_repo[k] for k in sorted(by_repo)]} if by_repo else None


def night_data(output_dir: str | Path, run_id: str = "") -> dict[str, Any] | None:
    """The selected session (default: newest) in detail, plus a short history of sessions.

    Returns None only when ``run_id`` is given and doesn't exist.
    """
    out_dir = Path(output_dir)
    root = out_dir / "conductor"
    runs = sorted((p for p in root.glob("rest-*") if p.is_dir() and SESSION_RE.match(p.name)),
                  key=lambda p: p.name, reverse=True) if root.is_dir() else []
    if run_id and run_id not in {p.name for p in runs}:
        return None
    records = _mithrandir_records(out_dir)
    selected = next((p for p in runs if p.name == run_id), runs[0] if runs else None)
    # each session's spend window ends where the next (newer) one starts
    ends = {runs[i].name: _session_start(runs[i - 1].name) for i in range(1, len(runs))}
    starts = [at for p in {*runs[:HISTORY_LIMIT], *([selected] if selected else [])} if (at := _session_start(p.name))]
    # ledger trouble must not hide the night
    ledger: list[tuple] | None = section("spend", lambda: _conductor_rows(starts), None, page="night")
    history = [_session(out_dir, p, records.get(p.name), ends.get(p.name), ledger=ledger, detail=False)
               for p in runs[:HISTORY_LIMIT]]
    return {
        "session": _session(out_dir, selected, records.get(selected.name), ends.get(selected.name), ledger=ledger, detail=True,
                            pack_loop=_loop_of(out_dir, selected, ends.get(selected.name)))
        if selected else None,
        "history": history,
    }
