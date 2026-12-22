"""Data for the repo summary cards and the packs board of the web UI."""
from __future__ import annotations

import json
import re
import subprocess
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable

from argus_cortex.fs import PathRefused, safe_join, safe_name
from sqlalchemy import select

from auditor import ui
from auditor.db import AuditRun, FindingRecord, RepoRun


PACK_STATUSES = ui.PACK_STATUSES
SEVERITIES = ui.SEVERITIES
BOARD_PER_COLUMN = 50


def _has_wiki(out_dir: Path, repo_name: str) -> bool:
    try:
        name = safe_name(repo_name, label="repo")
        return safe_join(out_dir / "wiki", f"{name}/INDEX.json", label="wiki index").is_file()
    except PathRefused:
        return False


def _sev_rank(sev: str) -> int:
    s = str(sev or "").upper()
    return SEVERITIES.index(s) if s in SEVERITIES else len(SEVERITIES)


def _pack_entries(output_dir: str | Path) -> list[dict[str, Any]]:
    from auditor.agent_pack import index_path

    path = index_path(output_dir)
    if not path.exists():
        return []
    return list(json.loads(path.read_text(encoding="utf-8")).get("packs") or [])


# ── repo cards ───────────────────────────────────────────────────────────────

_HEX_SHA = re.compile(r"[0-9a-fA-F]{4,64}")


def _commit_time(repo_path: Path, sha: str) -> str | None:
    """Committer date of *sha* from the local mirror (None if it isn't fetched yet)."""
    # sha comes from polled GitHub data: only a hex object name may reach git, never an option
    if not sha or not _HEX_SHA.fullmatch(sha) or not (repo_path / ".git").exists():
        return None
    try:
        r = subprocess.run(["git", "-C", str(repo_path), "show", "-s", "--format=%cI", "--end-of-options", sha],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


def _mirror_head(repo_path: Path) -> str | None:
    """HEAD of the local mirror: the code the audits actually scanned."""
    if not (repo_path / ".git").exists():
        return None
    try:
        r = subprocess.run(["git", "-C", str(repo_path), "rev-parse", "HEAD"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


def _violations_by_repo(output_dir: Path, repo_names: list[str]) -> dict[str, int] | None:
    """Per-repo architecture violation counts; None if no report exists yet.

    Prefers the JSON sidecar; reports written before it existed are parsed from the
    markdown headings (each starts with the violating repo's name).
    """
    side = output_dir / "architecture_violations.json"
    if side.is_file():
        data = json.loads(side.read_text(encoding="utf-8"))
        return dict(Counter(v.get("repo", "") for v in data.get("violations") or []))
    md = output_dir / "architecture_violations.md"
    if not md.is_file():
        return None
    names = sorted(repo_names, key=len, reverse=True)  # longest first: argus-cortex before argus
    counts: Counter = Counter()
    for heading in re.findall(r"^### (.+)$", md.read_text(encoding="utf-8"), re.MULTILINE):
        for name in names:
            if heading.startswith(name) and heading[len(name):len(name) + 1] in ("", ":", " "):
                counts[name] += 1
                break
    return dict(counts)


def _findings_by_repo(repos: list[str]) -> dict[str, Any] | None:
    """Severity and new-since-baseline counts for each of *repos*, from the newest finished run that scanned it.

    The newest run can leave a repo out (one repo audited by hand, a scan that failed), which says nothing about its
    findings: its numbers are then an older run's, and ``run`` says which and when (#987). A repo no run has scanned
    has no entry."""
    from auditor.bombadil import SOURCE as BOMBADIL_SOURCE
    from auditor.run_views import SUCCESS_STATUSES, resolve_run
    from auditor.ui_runs import _baseline, _delta, _findings

    with ui._db_session() as s:
        newest = resolve_run(s, None)
        if newest is None:
            return None
        stored: dict[str, set[str]] = defaultdict(set)
        # A Bombadil finding attached to a run is not that run scanning the repo.
        scanned = select(FindingRecord.run_id, FindingRecord.repo).where(FindingRecord.source != BOMBADIL_SOURCE)
        for run_id, repo in s.execute(scanned.distinct()).all():
            stored[run_id].add(repo)
        runs = s.execute(select(AuditRun).where(AuditRun.status.in_(SUCCESS_STATUSES))
                         .order_by(AuditRun.started_at.desc())).scalars().all()
        # an ecosystem run lists the repos it scanned but stores no findings, so its silence isn't a clean scan
        storing = {r.pipeline for r in runs if r.run_id in stored}
        left, by_repo = set(repos), {}
        for row in runs:
            if not left:
                break
            if row.pipeline not in storing:
                continue
            mine = left & (stored[row.run_id] | set((row.metadata_json or {}).get("scanned_repos") or []))
            if not mine:
                continue
            left -= mine
            current = [f for f in _findings(s, row.run_id) if f["repo"] in mine]
            base = _baseline(s, row)
            sev: dict[str, Counter] = defaultdict(Counter)
            for f in current:
                sev[f["repo"]][f["severity"]] += 1
            new = Counter(f["repo"] for f in _delta(current, _findings(s, base.run_id), mine)["new"]) if base else Counter()
            for repo in mine:
                by_repo[repo] = {"by_severity": dict(sev[repo]), "total": sum(sev[repo].values()), "new": new[repo],
                                 "run": _run_ref(row), "latest": row.run_id == newest.run_id,
                                 "has_baseline": base is not None}
        return {"run": _run_ref(newest), "has_baseline": _baseline(s, newest) is not None, "by_repo": by_repo}


def _run_ref(row: AuditRun) -> dict[str, Any]:
    return {"run_id": row.run_id, "pipeline": row.pipeline,
            "started_at": row.started_at.isoformat() if row.started_at else None}


def _last_audits() -> dict[str, dict[str, Any]]:
    with ui._db_session() as s:
        rows = s.execute(
            select(RepoRun.repo_name, RepoRun.status, RepoRun.updated_at, RepoRun.run_id, AuditRun.pipeline)
            .join(AuditRun, AuditRun.run_id == RepoRun.run_id)
            .order_by(RepoRun.updated_at.desc())
        ).all()
    out: dict[str, dict[str, Any]] = {}
    for name, status, at, run_id, pipeline in rows:
        out.setdefault(name, {"run_id": run_id, "pipeline": pipeline, "status": status,
                              "at": at.isoformat() if at else None})
    return out


def _github_work(output_dir: Path) -> dict[str, Any] | None:
    """Open PRs and issues per repo from ``pr_intel.json`` (hourly), with how many are blocked.

    A PR is blocked when PR intel says so (conflicts, failing checks, waiting on review or on
    another PR). An issue is blocked when it waits on another open item, other than a PR that
    will close it (that is progress, not a block). A repo whose issues the token may not read has ``issues`` None.
    ``None`` when PR intel hasn't run."""
    try:
        intel = json.loads((output_dir / "pr_intel.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    by_repo: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"prs": {"open": 0, "blocked": 0}, "issues": {"open": 0, "blocked": 0}})
    fixes: dict[str, set[str]] = defaultdict(set)  # issue ref -> refs of open PRs that close it
    for p in intel.get("prs") or []:
        w = by_repo[p.get("repo", "")]["prs"]
        w["open"] += 1
        w["blocked"] += p.get("state") == "blocked"
        for c in p.get("closes") or []:
            fixes[f"{str(c.get('slug', '')).split('/')[-1]}#{c.get('number')}"].add(p.get("ref", ""))
    for i in intel.get("issues") or []:
        w = by_repo[i.get("repo", "")]["issues"]
        w["open"] += 1
        w["blocked"] += any(ref not in fixes[i.get("ref", "")] for ref in i.get("waits_on") or [])
    for name in intel.get("issues_unread") or []:
        by_repo[str(name)]["issues"] = None
    failed = {str(e.get("repo") if isinstance(e, dict) else e).split(":")[0] for e in intel.get("errors") or []}
    return {"generated_at": intel.get("generated_at"), "by_repo": dict(by_repo), "failed": failed}


def _github_slugs() -> dict[str, str]:
    """``owner/name`` per mirror, from its clone URL (so repos with nothing open still link)."""
    import yaml

    try:
        from auditor.profile import config_path

        cfg = yaml.safe_load(config_path("repo_mirrors.yaml").read_text(encoding="utf-8")) or {}
    except (OSError, ValueError, yaml.YAMLError):
        return {}
    out: dict[str, str] = {}
    for m in (cfg.get("mirrors") if isinstance(cfg, dict) else None) or []:
        if not isinstance(m, dict):
            continue
        # https://github.com/owner/name(.git), ssh://git@github.com/owner/name and scp-style git@github.com:owner/name
        if got := _GITHUB_URL.fullmatch(str(m.get("url") or "").strip()):
            out[str(m.get("name"))] = got.group(1).removesuffix(".git")
    return out


_GITHUB_URL = re.compile(r"(?:(?:https?|ssh|git)://(?:[^@/]+@)?github\.com/|git@github\.com:)([\w.-]+/[\w.-]+?)/?")


def _test_env_by_repo(out_dir: Path) -> dict[str, dict[str, Any]] | None:
    """Per repo from the last test-env report: projects ready vs. not, and what's missing."""
    from auditor.test_env_readiness import BAD, load_report

    rep = load_report(out_dir)
    if rep is None:
        return None
    out = {}
    for name, r in (rep.get("repos") or {}).items():
        projects = r.get("projects") or []
        bad = [{"project": p["project"], "status": p["status"], "missing": p.get("missing") or []}
               for p in projects if p["status"] in BAD]
        out[name] = {"projects": len(projects), "ready": sum(p["status"] == "ready" for p in projects),
                     "failing": bad, "error": r.get("error") or "", "at": rep.get("generated_at")}
    return out


def _readiness_by_repo(out_dir: Path) -> dict[str, Any] | None:
    """Per repo from the last readiness report (#164): level, why unknown, and the checks that failed."""
    from auditor.repo_readiness import load_report

    rep = load_report(out_dir)
    if rep is None:
        return None
    keep = ("id", "label", "level", "status", "detail")
    return {"at": rep.get("generated_at"), "comparison": rep.get("comparison"),
            "by_repo": {name: {"level": r.get("level"), "name": r.get("name"), "at_least": r.get("at_least"),
                               "reason": r.get("reason") or "",
                               "next_level": [{k: c.get(k) for k in keep} for c in r.get("next_level") or []],
                               "failing": [{k: c.get(k) for k in keep} for c in r.get("failing") or []],
                               "outcomes": r.get("outcomes")}
                        for name, r in (rep.get("repos") or {}).items()}}


def _autonomy_by_repo(out_dir: Path) -> dict[str, Any]:
    """Trust ranks (#546): the default rank, and per repo each (agent, tier) unit with a PR there. Repos gate
    nothing: the rank is the unit's, the same in every repo, unless an override pins this repo."""
    from auditor.autonomy import ANY, load_config, load_state

    cfg = load_config()
    by_repo: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for key, u in (load_state(out_dir).get("units") or {}).items():
        for repo, n in (u.get("by_repo") or {}).items():
            by_repo[repo].append({"unit": key, "agent": u.get("agent"), "tier": u.get("tier"), "rank": u.get("rank"),
                                  "run": u.get("run", 0), "n": u.get("n"), "eligible_for": u.get("eligible_for"),
                                  "harms": u.get("harms", 0), "waiting": len(u.get("candidates") or []),
                                  "verdict": (u.get("effectiveness") or {}).get("verdict"),
                                  "prior": (u.get("prior") or {}).get("text"),
                                  "reason": u.get("reason"), "prs_here": n})
    pins = {o["repo"]: o for o in cfg.overrides if o["repo"] != ANY and o["agent"] == ANY and o["tier"] == ANY}
    return {"default": cfg.default, "ceiling": cfg.ceiling, "earn": dict(cfg.earn), "by_repo": dict(by_repo),
            "pinned": pins}


def repos_data(output_dir: str | Path, only: str = "") -> dict[str, Any]:
    """One card per enabled repo, or *only* that one's. Each source degrades on its own (listed in ``errors``)."""
    from auditor.config import load_ecosystem_config
    from auditor.merge_poll import load_state, merge_poll_state_path

    out_dir = Path(output_dir)
    errors: list[str] = []

    from auditor.page_section import section

    repos = [r for r in load_ecosystem_config().repos if r.enabled]
    names = [r.name for r in repos]
    poll: dict[str, Any] = section("merge poll", lambda: load_state(merge_poll_state_path(out_dir)), {}, errors,
                                   page="repos")
    tips = poll.get("repos") or {}
    audits: dict[str, dict[str, Any]] = section("audits", _last_audits, {}, errors, page="repos")
    findings = section("findings", lambda: _findings_by_repo([only] if only else names), None, errors, page="repos")
    violations = section("violations", lambda: _violations_by_repo(out_dir, names), None, errors, page="repos")
    entries: list[dict[str, Any]] = section("packs", lambda: _pack_entries(out_dir), [], errors, page="repos")
    work = section("pr intel", lambda: _github_work(out_dir), None, errors, page="repos")
    slugs: dict[str, str] = section("mirror slugs", _github_slugs, {}, errors, page="repos")
    test_env = section("test env", lambda: _test_env_by_repo(out_dir), None, errors, page="repos")
    autonomy = section("autonomy", lambda: _autonomy_by_repo(out_dir), None, errors, page="repos")
    readiness = section("readiness", lambda: _readiness_by_repo(out_dir), None, errors, page="repos")

    packs: dict[str, Counter] = defaultdict(Counter)
    open_high: Counter = Counter()
    for e in entries:
        if e.get("layer") == "world_model":
            continue
        st = str(e.get("status") or "open")
        packs[e.get("repo", "")][st] += 1
        if st == "open" and str(e.get("severity", "")).upper() in ("CRITICAL", "HIGH"):
            open_high[e.get("repo", "")] += 1

    cards = []
    for repo in repos:
        if only and repo.name != only:
            continue
        tip = tips.get(repo.name) or {}
        sha = str(tip.get("sha") or "")
        local = Path(repo.path) if repo.path and "://" not in repo.path else None
        mirror = _mirror_head(local) if local else None
        cards.append({
            "name": repo.name,
            "github_url": f"https://github.com/{tip.get('slug') or slugs.get(repo.name)}"
                          if tip.get("slug") or slugs.get(repo.name) else None,
            "tip": {
                "branch": tip.get("branch") or poll.get("branch"),
                "sha": sha or None,
                "committed_at": _commit_time(local, sha) if local else None,
                "checked_at": tip.get("checked_at"),
                # mirrors sync in the nightly rest window, so they can trail the polled tip
                "mirror_sha": mirror,
                "mirror_behind": bool(mirror and mirror != sha),
            } if sha else None,
            "last_audit": audits.get(repo.name),
            # None: no run has scanned it (unknown, not zero)
            "findings": findings["by_repo"].get(repo.name) if findings else None,
            "packs": {st: packs[repo.name].get(st, 0) for st in PACK_STATUSES} | {"open_high": open_high[repo.name]},
            "violations": violations.get(repo.name, 0) if violations is not None else None,
            "wiki": _has_wiki(out_dir, repo.name),
            # None: the check hasn't run (or skipped this repo); see auditor/test_env_readiness.py
            "test_env": (test_env or {}).get(repo.name),
            # None: the readiness check hasn't run (or skipped this repo); see auditor/repo_readiness.py
            "readiness": (readiness or {}).get("by_repo", {}).get(repo.name),
            # None: the autonomy config couldn't be read
            "autonomy": None if autonomy is None else {
                "default": autonomy["default"], "pinned": autonomy["pinned"].get(repo.name),
                "units": sorted(autonomy["by_repo"].get(repo.name, []), key=lambda x: x["unit"])},
            # None: PR intel hasn't run, or failed for this repo (unknown, not zero)
            "github": (None if work is None or repo.name in work["failed"] else
                       work["by_repo"].get(repo.name) or {"prs": {"open": 0, "blocked": 0},
                                                           "issues": {"open": 0, "blocked": 0}}),
        })
    return {
        "repos": cards,
        "findings_run": findings["run"] if findings else None,
        "findings_has_baseline": bool(findings and findings["has_baseline"]),
        "poll_updated_at": poll.get("updated_at"),
        "pr_intel_at": work["generated_at"] if work else None,
        "autonomy": None if autonomy is None else {k: autonomy[k] for k in ("default", "ceiling", "earn")},
        # level beside waived and unverified rates (#164): report-only
        "readiness": None if readiness is None else {"at": readiness["at"], "comparison": readiness["comparison"]},
        "errors": errors,
    }


REPO_PAGE_ROWS = 8  # findings, packs and runs listed on a repo's page; its lists have the rest


def _repo_audits(repo: str) -> list[dict[str, Any]]:
    with ui._db_session() as s:
        rows = s.execute(
            select(RepoRun.run_id, AuditRun.pipeline, RepoRun.status, RepoRun.updated_at)
            .join(AuditRun, AuditRun.run_id == RepoRun.run_id)
            .where(RepoRun.repo_name == repo).order_by(RepoRun.updated_at.desc()).limit(REPO_PAGE_ROWS)
        ).all()
    return [{"run_id": run_id, "pipeline": pipeline, "status": status, "at": at.isoformat() if at else None}
            for run_id, pipeline, status, at in rows]


def _top_findings(repo: str, run_id: str) -> list[dict[str, Any]]:
    from auditor.ui_runs import _findings

    with ui._db_session() as s:
        rows = [f for f in _findings(s, run_id) if f["repo"] == repo]
    return sorted(rows, key=lambda f: (_sev_rank(f["severity"]), f["path"], f["line"]))[:REPO_PAGE_ROWS]


def _top_packs(output_dir: Path, repo: str) -> list[dict[str, Any]]:
    """The repo's packs still to do, most severe then highest score first."""
    from auditor.ui_runs import _display_path

    rows = [e for e in _pack_entries(output_dir) if e.get("repo") == repo and e.get("layer") != "world_model"
            and str(e.get("status") or "open") in ("open", "claimed", "in_progress", "unverified")]
    rows.sort(key=lambda e: (_sev_rank(e.get("severity", "")), -float(e.get("score") or 0), e.get("id", "")))
    return [{"id": str(e.get("id") or ""), "title": str(e.get("title") or ""), "severity": str(e.get("severity") or ""),
             "status": str(e.get("status") or "open"),
             "path": _display_path(repo, e["file_path"]) if e.get("file_path") else ""} for e in rows[:REPO_PAGE_ROWS]]


def _repo_prs(output_dir: Path, repo: str) -> list[dict[str, Any]]:
    from auditor.pr_intel import load_report

    keep = ("ref", "number", "title", "url", "state", "next_action", "idle_days")
    return [
        {k: p.get(k) for k in keep}
        for p in (load_report(output_dir) or {}).get("prs") or []
        if isinstance(p, dict) and p.get("repo") == repo
    ]


def repo_page(output_dir: str | Path, repo: str) -> dict[str, Any] | None:
    """One repo's own page: its card, recent audits, worst findings, packs to do and open PRs. None if it isn't an
    enabled repo."""
    from auditor.page_section import section

    out_dir = Path(output_dir)
    d = repos_data(out_dir, only=repo)
    if not d["repos"]:
        return None
    errors, findings = d["errors"], d["repos"][0]["findings"]

    def rows(name: str, fn: Callable[[], list[dict[str, Any]]]) -> list[dict[str, Any]]:
        none: list[dict[str, Any]] = []
        return section(name, fn, none, errors, page="repo")

    return {
        "repo": d["repos"][0],
        **{k: d[k] for k in ("poll_updated_at", "pr_intel_at")},
        "audits": rows("recent audits", lambda: _repo_audits(repo)),
        "top_findings": rows("top findings", lambda: _top_findings(repo, findings["run"]["run_id"]) if findings else []),
        "top_packs": rows("top packs", lambda: _top_packs(out_dir, repo)),
        "prs": rows("pull requests", lambda: _repo_prs(out_dir, repo)),
        "errors": errors,
    }


# ── packs board ──────────────────────────────────────────────────────────────

def pack_facets(entries: list[dict[str, Any]]) -> dict[str, list[str]]:
    """The values each filter can take, over every pack."""
    return {name: sorted({str(e.get(key) or "") for e in entries} - {""}) for name, key in
            (("repos", "repo"), ("kinds", "kind"), ("layers", "layer"), ("classes", "finding_class"))}


def filter_packs(output_dir: str | Path, *, repo: str = "", layer: str = "", kind: str = "", severity: str = "",
                 q: str = "", cls: str = "") -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Every pack's index entry, and those the filters match: most severe, then highest score first. A class's filter
    matches its packs and its class pack."""
    entries = _pack_entries(output_dir)
    sev_set = {x.strip().upper() for x in severity.split(",") if x.strip()}
    ql = q.strip().lower()
    rows = [
        e for e in entries
        if (not repo or e.get("repo") == repo)
        and (not layer or e.get("layer") == layer)
        and (not kind or e.get("kind") == kind)
        and (not cls or e.get("finding_class") == cls or e.get("id") == f"pack-class-{cls.replace('_', '-')}")
        and (not sev_set or str(e.get("severity", "")).upper() in sev_set)
        and (not ql or any(ql in str(e.get(k, "")).lower() for k in ("id", "title", "file_path", "repo")))
    ]
    rows.sort(key=lambda e: (_sev_rank(e.get("severity", "")), -float(e.get("score") or 0), e.get("id", "")))
    return entries, rows


def pack_card(e: dict[str, Any]) -> dict[str, Any]:
    from auditor.ui_runs import _display_path

    return {k: e.get(k) for k in ("id", "title", "repo", "kind", "layer", "severity", "score",
                                  "status_updated_at", "draft_pr_url", "detected_at",
                                  "finding_class", "class_parent", "class_exception")} | {
        "path": _display_path(e.get("repo", ""), e.get("file_path", "")) if e.get("file_path") else ""}


def packs_board(
    output_dir: str | Path,
    *,
    per_column: int = BOARD_PER_COLUMN,
    **filters: str,
) -> dict[str, Any]:
    """Packs grouped by lifecycle status, most severe then highest score first.

    Totals are after filtering; each column lists at most ``per_column`` cards. A negative
    cap is zero (it must not drop a tail via a negative slice). Facets cover every pack,
    so the filters can be read off them.
    """
    per_column = max(0, per_column)
    entries, rows = filter_packs(output_dir, **filters)
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in rows:
        grouped[str(e.get("status") or "open")].append(e)
    statuses = PACK_STATUSES + sorted(set(grouped) - set(PACK_STATUSES))
    return {
        "columns": [{"status": st, "total": len(grouped.get(st, [])),
                     "packs": [pack_card(e) for e in grouped.get(st, [])[:per_column]]} for st in statuses],
        "total": len(rows),
        "facets": pack_facets(entries),
        "filters": {k: filters.get(k, "") for k in ("repo", "layer", "kind", "severity", "q", "cls")}
        | {"per_column": per_column},
    }


def _class_meta(output_dir: str | Path, pack: Any) -> dict[str, Any]:
    """Class pack links for the page (#54): a class pack's children and guards, a child's parent."""
    gov = pack.governance or {}
    fc = gov.get("finding_class") or {}
    out: dict[str, Any] = {"finding_class": fc.get("id") or "",
                           # model-given classes failed the gate on a fresh blind set: the page says so (#53)
                           "class_unverified": str(fc.get("by") or "").startswith("consensus:"),
                           "class_parent": gov.get("class_parent") or "",
                           "class_exception": gov.get("class_exception") or None}
    if pack.kind != "class_guard":
        return out
    by_id = {e.get("id"): e for e in _pack_entries(output_dir)}
    kids = []
    for cid in gov.get("children") or []:
        e = by_id.get(cid) or {}
        kids.append({"id": cid, "title": e.get("title", ""), "repo": e.get("repo", ""), "path": e.get("file_path", ""),
                     "line": e.get("line", 0), "status": e.get("status", ""), "severity": e.get("severity", ""),
                     "exception": bool(e.get("class_exception"))})
    guards = [{"repo": r, "commit": g.get("commit", ""), "proof_test": g.get("proof_test", ""),
               "proof": g.get("proof") or {}} for r, g in sorted((gov.get("class_guard") or {}).items())]
    return {**out, "class_id": gov.get("class_id", ""), "guard_type": gov.get("guard_type", ""),
            "children": kids, "guards": guards}
