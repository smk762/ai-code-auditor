"""Data for the runs list, run summary and findings pages of the web UI.

Findings are compared between runs in two passes. First by ``(repo, file_path, finding_type,
title)``, leaving out line numbers because unrelated edits shift them. Then, because LLM findings
are reworded from run to run, a leftover "new" and "fixed" pair in the same repo, file and type
counts as the same issue when their titles share enough words (Jaccard ≥ 0.3, or ≥ 0.2 within
10 lines). On real nightly runs the second pass pairs ~30% of the exact-title churn, and spot
checks of the pairs were all the same issue. A run's baseline is the latest earlier
finished-ok run of the same pipeline that scanned at least one of the same repos, so a nightly
single-repo audit is compared with the last audit of that repo, not with whichever repo ran
the night before.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from argus_cortex.fs import PathRefused, safe_join
from sqlalchemy import func, select

from auditor import ui
from auditor.bombadil import SOURCE as BOMBADIL_SOURCE
from auditor.db import AuditRun, FindingRecord, RepoRun, as_utc
from auditor.finding_match import reworded_score
from auditor.run_views import SUCCESS_STATUSES, repo_run_to_dict, resolve_run, run_to_dict

SEVERITIES = ui.SEVERITIES
BASELINE_LOOKBACK = 50
DELTA_LIST_LIMIT = 200
FINDINGS_LIMIT = 500
HISTORY_RUNS = 30  # runs plotted in the findings trend
PROMPT_PACK_LIMIT = 200  # open packs listed for the "copy agent prompt" handoff
# When one finding has several packs, active work is shown first: a closed twin is either a
# duplicate (wontfix "duplicate of …") or a fix the finding came back after (resolved).
PACK_STATUS_ORDER = ("in_progress", "claimed", "unverified", "open", "wontfix", "resolved", "obsolete")

# Markdown reports each pipeline writes to output_dir (overwritten by the next run).
REPORTS_BY_PIPELINE: dict[str, list[str]] = {
    "repo-audit": ["nightly_repo_report.md", "security_report.md"],
    "ecosystem-audit": [
        "ecosystem_report.md", "architecture_violations.md", "pattern_proposals.md",
        "extraction_candidates.md", "nightly_repo_report.md", "security_report.md",
    ],
}
# A report file counts as "from this run" if written between start and finish (+ slack).
REPORT_SLACK = timedelta(minutes=10)


Key = tuple[str, str, str, str]


def _key(f: dict[str, Any]) -> Key:
    return (f["repo"], f["file_path"], f["type"], f["title"])


def _reworded(a: dict[str, Any], b: dict[str, Any]) -> float:
    """Title similarity if a and b look like the same issue reworded, else 0."""
    if (a["repo"], a["file_path"], a["type"]) != (b["repo"], b["file_path"], b["type"]):
        return 0.0
    # lines are compared even when 0 here, as before: both runs record the same line scheme
    return reworded_score(a["title"], b["title"], a["line"] + 1, b["line"] + 1)


def _display_path(repo: str, path: str) -> str:
    """Repo-relative path for display (stored paths are absolute paths on the audit host)."""
    marker = f"/{repo}/"
    return path.split(marker, 1)[1] if marker in path else path


def _finding_dict(r: FindingRecord) -> dict[str, Any]:
    return {
        "id": r.id,  # stable while the run is stored: a run's rows are written once, when it finishes
        "repo": r.repo,
        "file_path": r.file_path,
        "path": _display_path(r.repo, r.file_path),
        "line": r.line,
        "type": r.finding_type,
        "severity": str(r.severity or "INFO").upper(),
        "title": r.title,
        "source": r.source,
    }


def _findings(session, run_id: str) -> list[dict[str, Any]]:
    rows = session.execute(select(FindingRecord).where(FindingRecord.run_id == run_id)).scalars().all()
    return [_finding_dict(r) for r in rows]


def _sev_counts(findings: Iterable[dict[str, Any]]) -> dict[str, int]:
    c = Counter(f["severity"] for f in findings)
    return {s: c.get(s, 0) for s in SEVERITIES} | {k: v for k, v in c.items() if k not in SEVERITIES}


def _complete_sev(counts: dict[str, int]) -> dict[str, int]:
    """Every severity key, 0 where *counts* has none, so ``by_repo[repo]["CRITICAL"]`` is a number."""
    return {s: int(counts.get(s, 0)) for s in SEVERITIES} | {k: int(v) for k, v in counts.items() if k not in SEVERITIES}


def _sev_rank(f: dict[str, Any]) -> int:
    return SEVERITIES.index(f["severity"]) if f["severity"] in SEVERITIES else len(SEVERITIES)


def finding_order(f: dict[str, Any]) -> tuple[int, str, str, int]:
    """The order findings are listed in: most severe first, then by place."""
    return _sev_rank(f), f["repo"], f["file_path"], f["line"]


def _baseline(session, run: AuditRun) -> AuditRun | None:
    if run.started_at is None:
        return None
    repos = set((run.metadata_json or {}).get("scanned_repos") or [])
    candidates = session.execute(
        select(AuditRun)
        .where(
            AuditRun.pipeline == run.pipeline,
            AuditRun.status.in_(SUCCESS_STATUSES),
            AuditRun.started_at < run.started_at,
        )
        .order_by(AuditRun.started_at.desc())
        .limit(BASELINE_LOOKBACK)
    ).scalars().all()
    for c in candidates:
        theirs = set((c.metadata_json or {}).get("scanned_repos") or [])
        if repos & theirs or not (repos or theirs):  # an unscoped run only matches another unscoped one
            return c
    return None


def _changed(current: list[dict[str, Any]], previous: list[dict[str, Any]]) -> tuple[
        list[dict[str, Any]], list[dict[str, Any]], list[tuple[int, int]]]:
    """The findings only in *current*, those only in *previous*, and which of them are one issue reworded (pairs of
    positions in the two lists)."""
    cur_keys = {_key(f) for f in current}
    prev_keys = {_key(f) for f in previous}
    new = [f for f in current if _key(f) not in prev_keys]
    fixed = [f for f in previous if _key(f) not in cur_keys]
    # Second pass: pair reworded findings greedily, best title match first.
    by_file: dict[tuple, list[int]] = defaultdict(list)
    for i, f in enumerate(fixed):
        by_file[(f["repo"], f["file_path"], f["type"])].append(i)
    candidates = sorted(
        ((score, ni, fi) for ni, n in enumerate(new)
         for fi in by_file.get((n["repo"], n["file_path"], n["type"]), [])
         if (score := _reworded(n, fixed[fi])) > 0),
        reverse=True,
    )
    pairs: list[tuple[int, int]] = []
    paired_new: set[int] = set()
    paired_fixed: set[int] = set()
    for _score, ni, fi in candidates:
        if ni not in paired_new and fi not in paired_fixed:
            paired_new.add(ni)
            paired_fixed.add(fi)
            pairs.append((ni, fi))
    return new, fixed, pairs


def unreviewed(run: dict[str, Any], f: dict[str, Any]) -> bool:
    """Whether *run* couldn't review all of the finding's file (over budget, cache-only miss): what it doesn't report
    there is missing, not fixed."""
    missed = ((run.get("extra") or {}).get("unreviewed_files") or {}).get(f["repo"]) or []
    return f["path"] in missed or f["file_path"] in missed


def _delta(current: list[dict[str, Any]], previous: list[dict[str, Any]], repos: set[str],
           run: dict[str, Any] | None = None) -> dict[str, Any]:
    """New/fixed findings. Only repos this run scanned count, so a repo it skipped isn't 'fixed', and nor is a
    finding in a file *run* (``run_to_dict``'s) didn't review all of: those are ``not_reviewed`` (#985).
    Bombadil findings are excluded: they attach to the newest run outside the scan (#1036)."""
    current = [f for f in current if f.get("source") != BOMBADIL_SOURCE]
    previous = [f for f in previous if f.get("source") != BOMBADIL_SOURCE]
    if repos:
        previous = [f for f in previous if f["repo"] in repos]
    new, fixed, pairs = _changed(current, previous)
    paired_new, paired_fixed = {ni for ni, _ in pairs}, {fi for _, fi in pairs}
    gone = [f for i, f in enumerate(fixed) if i not in paired_fixed]
    return {
        "new": [f for i, f in enumerate(new) if i not in paired_new],
        "fixed": [f for f in gone if not unreviewed(run or {}, f)],
        "not_reviewed": [f for f in gone if unreviewed(run or {}, f)],
        "reworded": len(pairs),
    }


def counterpart(finding: dict[str, Any], mine: list[dict[str, Any]],
                theirs: list[dict[str, Any]]) -> tuple[dict[str, Any], bool] | None:
    """*finding* (one of *mine*) as another run reported it (*theirs*), and whether it was reworded; None if that run
    didn't report it. The rows of its file are enough on both sides: pairs never cross a file."""
    if same := next((f for f in theirs if _key(f) == _key(finding)), None):
        return same, False
    new, fixed, pairs = _changed(mine, theirs)
    return next(((fixed[fi], True) for ni, fi in pairs if new[ni]["id"] == finding["id"]), None)


def _wontfix_counts(session, run_ids: list[str], packs: dict[tuple[str, str, str], dict[str, Any]],
                    ) -> dict[str, dict[str, Counter]]:
    """Per run, repo and severity: the findings whose pack is wontfix now (*packs* is ``_pack_lookup``'s)."""
    out: dict[str, dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
    if not any(p["status"] == "wontfix" for p in packs.values()):
        return out
    for run_id, repo, sev, path, title, n in session.execute(
        select(FindingRecord.run_id, FindingRecord.repo, FindingRecord.severity, FindingRecord.file_path,
               FindingRecord.title, func.count())
        .where(FindingRecord.run_id.in_(run_ids))
        .group_by(FindingRecord.run_id, FindingRecord.repo, FindingRecord.severity, FindingRecord.file_path,
                  FindingRecord.title)
    ).all():
        if (packs.get((repo, path, title)) or {}).get("status") == "wontfix":
            out[run_id][repo][str(sev or "INFO").upper()] += int(n)
    return out


def _history(session, upto: AuditRun, packs: dict[tuple[str, str, str], dict[str, Any]]) -> list[dict[str, Any]]:
    """Findings over the last ``HISTORY_RUNS`` finished runs that stored findings, up to ``upto``.

    Each point is the state after that run: every repo counts with its latest audit so far, so a
    single-repo nightly run moves only its own repo's counts and the others carry forward. A repo
    the run scanned with no findings drops to zero. Repos last audited before the window's first
    run are not counted until they are audited again inside it.

    ``new_repos`` lists the repos a point counts for the first time (none on the first point), so
    a run that widens the scan set isn't read as findings appearing. ``unreviewed`` counts, per
    repo, the files the run couldn't review (over budget, cache-only miss): a drop there is a
    blind spot, not fixes.

    ``wontfix`` is the part of ``by_repo`` whose pack is wontfix now, whenever that was decided: taken off every
    point alike, a decision doesn't read as findings going away on the day it was made.
    """
    if upto.started_at is None:
        return []
    runs = session.execute(
        select(AuditRun)
        .where(
            AuditRun.status.in_(SUCCESS_STATUSES),
            AuditRun.started_at <= upto.started_at,
            AuditRun.run_id.in_(select(FindingRecord.run_id).distinct()),
        )
        .order_by(AuditRun.started_at.desc())
        .limit(HISTORY_RUNS)
    ).scalars().all()[::-1]
    if not runs:
        return []
    counts: dict[str, dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
    for run_id, repo, sev, n in session.execute(
        select(FindingRecord.run_id, FindingRecord.repo, FindingRecord.severity, func.count())
        .where(FindingRecord.run_id.in_([r.run_id for r in runs]))
        .group_by(FindingRecord.run_id, FindingRecord.repo, FindingRecord.severity)
    ).all():
        counts[run_id][repo][str(sev or "INFO").upper()] += int(n)
    declined = _wontfix_counts(session, [r.run_id for r in runs], packs)
    state: dict[str, dict[str, int]] = {}
    wontfix: dict[str, dict[str, int]] = {}
    points = []
    seen: set[str] = set()
    for r in runs:
        mine = counts.get(r.run_id, {})
        scanned = set((r.metadata_json or {}).get("scanned_repos") or []) | set(mine)
        new_repos = sorted(scanned - seen) if points else []
        seen |= scanned
        for repo in scanned:
            state[repo] = dict(mine.get(repo, {}))
            wontfix[repo] = dict(declined.get(r.run_id, {}).get(repo, {}))
        points.append({
            "run_id": r.run_id,
            "pipeline": r.pipeline,
            "started_at": r.started_at.isoformat() if r.started_at else None,
            "scanned_repos": sorted(scanned),
            "new_repos": new_repos,
            "unreviewed": {repo: len(files) for repo, files in sorted(
                (((r.metadata_json or {}).get("extra") or {}).get("unreviewed_files") or {}).items()) if files},
            # A repo with findings still lists every severity (0 where it has none): a missing key is not a zero.
            "by_repo": {repo: _complete_sev(c) for repo, c in sorted(state.items()) if c},
            "wontfix": {repo: c for repo, c in sorted(wontfix.items()) if c},
        })
    return points


# ── runs list ────────────────────────────────────────────────────────────────

def runs_data(pipeline: str = "", status: str = "", limit: int = 100, offset: int = 0) -> dict[str, Any]:
    """One page of runs, newest first. ``total`` counts the runs that match the filters, the facets count every run."""
    with ui._db_session() as s:
        wanted = [x.strip() for x in status.split(",") if x.strip()]
        q = select(AuditRun).order_by(AuditRun.started_at.desc(), AuditRun.run_id).limit(limit).offset(offset)
        if pipeline:
            q = q.where(AuditRun.pipeline == pipeline)
        if status:
            q = q.where(AuditRun.status.in_(wanted))
        runs = [run_to_dict(r) for r in s.execute(q).scalars().all()]
        facets = s.execute(select(AuditRun.pipeline, AuditRun.status, func.count())
                           .group_by(AuditRun.pipeline, AuditRun.status)).all()
        stored = dict(s.execute(
            select(FindingRecord.run_id, func.count())
            .where(FindingRecord.run_id.in_([r["run_id"] for r in runs]))
            .group_by(FindingRecord.run_id)
        ).all()) if runs else {}
    pipelines: Counter = Counter()
    statuses: Counter = Counter()
    for p, st, n in facets:
        pipelines[p] += n
        statuses[st] += n
    for r in runs:
        r["findings_stored"] = int(stored.get(r["run_id"], 0))
    total = sum(int(n) for p, st, n in facets if (not pipeline or p == pipeline) and (not status or st in wanted))
    return {
        "runs": runs,
        "total": total,
        "pipelines": dict(sorted(pipelines.items())),
        "statuses": dict(sorted(statuses.items())),
        "filters": {"pipeline": pipeline, "status": status, "limit": limit, "offset": offset},
    }


# ── run summary ──────────────────────────────────────────────────────────────

def _reports(run: dict[str, Any], output_dir: Path) -> list[dict[str, Any]]:
    started = datetime.fromisoformat(run["started_at"]) if run["started_at"] else None
    finished = datetime.fromisoformat(run["finished_at"]) if run["finished_at"] else None
    out = []
    for name in REPORTS_BY_PIPELINE.get(run["pipeline"], []):
        try:
            path = safe_join(output_dir, name, label="report")
        except PathRefused:
            continue
        if not path.is_file():
            continue
        mtime = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
        from_this_run = bool(
            started and finished
            and as_utc(started) - REPORT_SLACK <= mtime <= as_utc(finished) + REPORT_SLACK
        )
        out.append({"name": name, "url": f"/ui/reports/{name}", "modified_at": mtime.isoformat(timespec="seconds"),
                    "from_this_run": from_this_run})
    return out


def run_summary(run_id: str, output_dir: str | Path) -> dict[str, Any] | None:
    with ui._db_session() as s:
        row = s.execute(select(AuditRun).where(AuditRun.run_id == run_id)).scalar_one_or_none()
        if row is None:
            return None
        run = run_to_dict(row)
        repos = [repo_run_to_dict(r) for r in s.execute(
            select(RepoRun).where(RepoRun.run_id == run_id).order_by(RepoRun.updated_at.asc())
        ).scalars().all()]
        current = _findings(s, run_id)
        base = _baseline(s, row)
        previous = run_to_dict(base) if base else None
        prev_findings = _findings(s, base.run_id) if base else []

    findings: dict[str, Any] = {"stored": len(current), "by_severity": _sev_counts(current), "delta": None}
    by_repo: dict[str, Counter] = defaultdict(Counter)
    for f in current:
        by_repo[f["repo"]][f["severity"]] += 1
    findings["by_repo"] = {r: dict(c) for r, c in sorted(by_repo.items())}
    if base:
        d = _delta(current, prev_findings, set(run["scanned_repos"]), run)
        cur_counts = _sev_counts(f for f in current if f.get("source") != BOMBADIL_SOURCE)
        prev_counts = _sev_counts(
            f for f in prev_findings
            if f.get("source") != BOMBADIL_SOURCE and (not run["scanned_repos"] or f["repo"] in run["scanned_repos"])
        )
        findings["delta"] = {
            "new": len(d["new"]),
            "fixed": len(d["fixed"]),
            "not_reviewed": len(d["not_reviewed"]),
            "reworded": d["reworded"],
            "by_severity": {sev: cur_counts.get(sev, 0) - prev_counts.get(sev, 0) for sev in SEVERITIES},
            "new_findings": sorted(d["new"], key=_sev_rank)[:DELTA_LIST_LIMIT],
            "fixed_findings": sorted(d["fixed"], key=_sev_rank)[:DELTA_LIST_LIMIT],
        }
    return {
        "run": run,
        "repos": repos,
        "previous": previous,
        "findings": findings,
        "reports": _reports(run, Path(output_dir)),
        "combined_report_url": f"/audit/reports/{run_id}" if run["status"] in SUCCESS_STATUSES else None,
    }


# ── findings ─────────────────────────────────────────────────────────────────

def _pack_matrix(findings: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Pack work on *findings*, each with its ``pack``, per repo."""
    out: dict[str, dict[str, Any]] = {}
    for f in findings:
        st = (f.get("pack") or {}).get("status") or "none"
        cell = out.setdefault(f["repo"], {"by_status": {}, "resolved_by_severity": {}, "open_by_severity": {}})
        cell["by_status"][st] = cell["by_status"].get(st, 0) + 1
        if st in ("resolved", "open"):  # open: what the page's default agent prompt picks from
            bucket = cell[f"{st}_by_severity"]
            bucket[f["severity"]] = bucket.get(f["severity"], 0) + 1
    return dict(sorted(out.items()))


def pack_matrix_of(audits: dict[str, set[str]], output_dir: str | Path) -> dict[str, dict[str, Any]]:
    """Pack work on the findings each run of *audits* (run_id -> repos) stored for those repos."""
    packs = _pack_lookup(output_dir)
    with ui._db_session() as s:
        found = [f for run_id, repos in audits.items() for f in _findings(s, run_id) if f["repo"] in repos]
    for f in found:
        f["pack"] = packs.get((f["repo"], f["file_path"], f["title"]))
    return _pack_matrix(found)


def _pack_lookup(output_dir: str | Path) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Specialist packs from ``agent_packs/INDEX.json`` keyed by ``(repo, file_path, title)``.

    Every pipeline that stores findings also emits a pack per finding with the same repo, path
    and title, so that key links them. Where several packs share it (a nightly and a diff-audit
    pack for the same issue), ``PACK_STATUS_ORDER`` picks one: a claimed pack over its open
    twin, and an open pack over a closed one. A pack closed as a duplicate (``duplicate_of``) is shown as its keeper,
    since the finding's work continues there.
    """
    from auditor.agent_pack import index_path

    try:
        data = json.loads(index_path(output_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    packs = data.get("packs") if isinstance(data, dict) else None
    # malformed or legacy entries (not objects, or no id) can't be linked: skip them
    entries = [e for e in packs if isinstance(e, dict) and e.get("id")] if isinstance(packs, list) else []
    rank = {st: i for i, st in enumerate(PACK_STATUS_ORDER)}
    by_id = {e["id"]: e for e in entries}
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for e in entries:
        if e.get("layer") == "world_model" or not e.get("title"):
            continue
        k = (str(e.get("repo") or ""), str(e.get("file_path") or ""), str(e["title"]))
        # A closed duplicate stands for its keeper, following A→B→C chains (cycle-safe).
        visited = {e["id"]}
        while (dup := e.get("duplicate_of")) and dup not in visited and dup in by_id:
            visited.add(dup)
            e = by_id[dup]
        status = str(e.get("status") or "open")
        cur = out.get(k)
        if cur is None or rank.get(status, len(rank)) < rank.get(cur["status"], len(rank)):
            out[k] = {"id": e["id"], "status": status, "kind": e.get("kind") or ""}
    return out


def findings_data(
    run_id: str = "",
    *,
    repo: str = "",
    severity: str = "",
    source: str = "",
    type: str = "",  # query-parameter name
    q: str = "",
    change: str = "all",
    pack_status: str = "",
    limit: int = FINDINGS_LIMIT,
    offset: int = 0,
    output_dir: str | Path = "",
) -> dict[str, Any] | None:
    """Findings for one run (default: newest finished run with findings), filtered.

    ``change``: ``all`` (this run), ``new`` (not in the baseline run) or ``fixed`` (in the
    baseline, gone now). The severity × repo matrix and facets cover the whole run, not the
    filtered rows, so the filters can be read off them.

    With ``output_dir``, each row gets ``pack`` (``{id, status, kind}`` or None) from the agent
    pack index, ``pack_status`` filters on it (comma-separated; ``none`` = no pack), and
    ``packs`` summarises the filtered rows' packs, including the open ones to hand an agent.
    """
    filters = {"repo": repo, "severity": severity, "source": source, "type": type, "q": q,
               "change": change, "pack_status": pack_status, "limit": limit, "offset": offset}
    with ui._db_session() as s:
        row = resolve_run(s, run_id or None)
        if row is None:  # same keys as the full response below
            return None if run_id else {"run": None, "previous": None, "matrix": {}, "facets": {},
                                        "findings": [], "total": 0, "filtered_total": 0, "delta": None,
                                        "matrix_prev": None, "pack_matrix": None, "history": [],
                                        "packs": None, "filters": filters}
        run = run_to_dict(row)
        current = _findings(s, row.run_id)
        base = _baseline(s, row)
        previous = run_to_dict(base) if base else None
        prev_findings = _findings(s, base.run_id) if base else []
        packs = _pack_lookup(output_dir) if output_dir else {}
        history = _history(s, row, packs)
        base_repos = set((base.metadata_json or {}).get("scanned_repos") or []) if base else set()

    # Repos the baseline didn't scan: their findings are all "new" only because nothing was there to compare.
    first_scan = sorted(set(run["scanned_repos"]) - base_repos) if base_repos else []

    d = _delta(current, prev_findings, set(run["scanned_repos"]), run) if base else None
    # Baseline counts per repo and severity, over the repos this run scanned, for the matrix's +/-.
    matrix_prev: dict[str, dict[str, int]] | None = None
    if base:
        matrix_prev = defaultdict(dict)
        for f in prev_findings:
            if not run["scanned_repos"] or f["repo"] in run["scanned_repos"]:
                matrix_prev[f["repo"]][f["severity"]] = matrix_prev[f["repo"]].get(f["severity"], 0) + 1
        matrix_prev = dict(sorted(matrix_prev.items()))
    new_keys = {_key(f) for f in d["new"]} if d else set()
    for f in current:
        f["is_new"] = bool(d) and f.get("source") != BOMBADIL_SOURCE and _key(f) in new_keys

    matrix: dict[str, dict[str, int]] = defaultdict(lambda: {s: 0 for s in SEVERITIES})
    for r in run["scanned_repos"]:  # a scanned repo with no findings still gets its (all-zero) row
        matrix[r]
    for f in current:
        matrix[f["repo"]][f["severity"]] = matrix[f["repo"]].get(f["severity"], 0) + 1
    facets = {
        "repos": sorted(matrix),
        "sources": sorted({f["source"] for f in current}),
        "types": sorted({f["type"] for f in current}),
    }

    if change == "fixed":
        rows = list(d["fixed"]) if d else []
    elif change == "new":
        rows = list(d["new"]) if d else []
    else:
        rows = current
    if output_dir:
        for f in (*current, *(d["fixed"] if d else ())):
            f["pack"] = packs.get((f["repo"], f["file_path"], f["title"]))
    # Pack work on this run's findings, whole run like the matrix: the scan counts above only
    # change on the next scan, so this is where a fix an agent already validated shows up.
    pack_matrix = _pack_matrix(current) if output_dir else None
    ps_set = {x.strip().lower() for x in pack_status.split(",") if x.strip()}
    sev_set = {x.strip().upper() for x in severity.split(",") if x.strip()}
    ql = q.strip().lower()
    rows = [
        f for f in rows
        if (not repo or f["repo"] == repo)
        and (not sev_set or f["severity"] in sev_set)
        and (not source or f["source"] == source)
        and (not type or f["type"] == type)
        and (not ql or ql in f["title"].lower() or ql in f["path"].lower())
        and (not ps_set or ((f.get("pack") or {}).get("status") or "none") in ps_set)
    ]
    rows.sort(key=finding_order)
    pack_summary = None
    if output_dir:
        by_status = Counter((f.get("pack") or {}).get("status") or "none" for f in rows)
        seen: set[str] = set()
        open_packs = []
        for f in rows:
            pk = f.get("pack")
            if pk and pk["status"] == "open" and pk["id"] not in seen:
                seen.add(pk["id"])
                open_packs.append({"id": pk["id"], "repo": f["repo"], "severity": f["severity"],
                                   "type": f["type"], "path": f["path"], "line": f["line"],
                                   "title": f["title"]})
        pack_summary = {"by_status": dict(by_status), "open_total": len(open_packs),
                        "open": open_packs[:PROMPT_PACK_LIMIT]}
    return {
        "run": run,
        "previous": previous,
        "matrix": {r: matrix[r] for r in facets["repos"]},
        "matrix_prev": matrix_prev,
        "pack_matrix": pack_matrix,
        "history": history,
        "facets": facets,
        "delta": {"new": len(d["new"]), "fixed": len(d["fixed"]),
                  "not_reviewed": len(d["not_reviewed"]), "reworded": d["reworded"],
                  "first_scan_repos": first_scan,
                  "first_scan_new": sum(f["repo"] in first_scan for f in d["new"])} if d else None,
        "total": len(current),
        "filtered_total": len(rows),
        "findings": rows[offset:offset + limit],
        "packs": pack_summary,
        "filters": filters,
    }
