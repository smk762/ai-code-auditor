"""Readiness failures → one pack per (repo, failed check) (#545, task 4).

The readiness report (``auditor.repo_readiness``) says which checks each repo's ``dev`` fails. ``sync_packs``
(nightly, after the report) turns a failed check into a ``readiness`` pack ``pack-ready-<repo>-<check>``: the
id is stable, so a check that fails night after night is one pack, rewritten only when what it says changed.

A pack follows its check on the latest report, the way the extraction and cycle packs follow theirs:

- **pass**: an open, claimed, in-progress or unverified pack resolves itself (evidence ``readiness``: the
  check and the commit it passed on). A ``validate_patch`` that passes only moves one to ``in_progress``
  (``api_evidence``): the change has to land on ``dev`` and the check pass there.
- **fail**: a missing pack is written, and a ``resolved`` or ``obsolete`` one reopens, both within the caps
  below. A ``wontfix`` stays closed: a person decided the check doesn't fit the repo.
- **unknown**, or a repo the report couldn't read or doesn't have: nothing moves. Unknown never opens, resolves
  or closes, so a missing, empty or partial report closes nothing.
- an active pack (open, claimed, in progress, unverified) whose check a repo the report read no longer
  has is ``obsolete``, so a vanished check cannot keep a ``max_active`` or ``max_per_repo`` slot.

Volume: 32 repos and 18 checks would open well over a hundred packs on the first night. At most
``readiness.packs_max_active`` readiness packs are active (open, claimed, in progress, unverified) at once,
and ``readiness.packs_max_per_repo`` per repo (``config/limits.yaml``); what doesn't fit waits for a night
with room. Room goes first to the checks that make CI a merge signal (``MERGE_SIGNAL_CHECKS``), then by level
(Runs before Guarded), then by the check's place in ``CHECKS``; repos take turns, the ones with the fewest
active packs first, so every repo gets its first pack before any gets a second.

Checks in ``readiness.pack_checks_held`` are reported but open no pack (a held check's existing pack still
resolves or closes as above): #545 task 5 settles the type-check and coverage ones centrally in argus-ci.
The unattended pack loop leaves readiness packs alone unless ``readiness.pack_loop_eligible`` (they edit a
scanned repo's CI, so a person or an interactive agent picks them); they stay on the board and in bundles.

Nothing here gates a merge, moves autonomy, or touches a finding pack.
"""
from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auditor import limits, person_close
from auditor.repo_readiness import CHECKS, FAIL, MERGE_SIGNAL_CHECKS, PASS, load_report

logger = logging.getLogger(__name__)

KIND = "readiness"
ACTIVE = ("open", "claimed", "in_progress", "unverified")
REOPEN = ("resolved", "obsolete")
_ORDER = {c.id: i for i, c in enumerate(CHECKS)}
_LEVEL = {c.id: c.level for c in CHECKS}

# What each check asks of the repo: the pack's title and the first line of its recommendation.
GUIDE: dict[str, tuple[str, str]] = {
    "readme": ("Add a README", "Add a README at the top of the repo: what it is, how to run it, how to test it."),
    "test_env": ("Make the tests collect in the validator's env",
                 "Declare every test dependency so `pytest --collect-only` (or the project's test runner) works in a "
                 "fresh env from the repo's own manifests."),
    "tests": ("Add tests", "Add a test suite that exercises the repo's main paths."),
    "linter": ("Configure a linter", "Configure a linter (ruff for Python, eslint or biome for JS/TS) in the repo."),
    "type_checker": ("Configure a type checker",
                     "Configure a type checker (mypy, pyright or ty for Python; tsconfig.json for TypeScript)."),
    "ci_tests": ("Make CI run the tests", "Add a CI step that runs the test suite on every push and PR."),
    "ci_lint": ("Make CI run a linter", "Add a CI step that runs the linter (or type checker)."),
    "agent_doc": ("Add an AGENTS.md or CLAUDE.md",
                  "Add an AGENTS.md or CLAUDE.md that says how to set up, test and work in the repo."),
    "doc_imports": ("Fix agent-doc imports that don't resolve",
                    "Fix or remove the `@` imports in the agent docs that name files that aren't there."),
    "doc_refs": ("Fix agent docs that name code which is gone",
                 "Each reference listed names a path, symbol, command or route that isn't on dev. Point it at "
                 "where the code is now, or delete the sentence if what it describes is gone; "
                 "`ai-audit readiness --doc-refs --repo <repo>` lists every one with its line. Change the docs, "
                 "not the code."),
    "setup_command": ("Say in the agent docs how to set up",
                      "Give the setup command (`uv sync`, `npm ci`, …) in AGENTS.md or CLAUDE.md."),
    "test_command": ("Say in the agent docs how to test",
                     "Give the test command (`pytest`, `npm test`, …) in AGENTS.md or CLAUDE.md."),
    "suite_rules_ci": ("Run argus-ci's suite rules in CI",
                       "Call argus-ci's suite-rules reusable workflow from this repo's CI."),
    "deps_pinned": ("Pin the dependencies",
                    "Commit a lockfile (uv.lock, package-lock.json, .terraform.lock.hcl) or fully pinned "
                    "requirements for every project."),
    "branch_rules": ("Check the branch rules in CI",
                     "Add a workflow that checks the branch rules (PRs into dev; main follows dev)."),
    "ci_green": ("Make CI green on dev",
                 "CI fails on dev's latest commit: fix what the failing jobs report. Never skip, xfail or delete a "
                 "test or loosen a check to get there."),
    "ci_type_check": ("Run a type checker in CI",
                      "Add a CI step that runs the type checker (mypy, pyright, ty or tsc). If the repo has errors "
                      "today, check against a baseline of them that may only shrink, so no new error lands."),
    "coverage_threshold": ("Enforce a coverage threshold in CI",
                           "Make CI fail under a coverage threshold (pytest `--cov-fail-under`, coverage "
                           "`fail_under`, jest `coverageThreshold`, vitest `thresholds`). Set it at today's "
                           "coverage, so it can only rise."),
}
# Where an agent starts: the file the check reads.
WHERE = {"readme": "README.md", "agent_doc": "AGENTS.md", "doc_imports": "AGENTS.md", "setup_command": "AGENTS.md",
         "doc_refs": "AGENTS.md",
         "test_command": "AGENTS.md", "ci_tests": ".github/workflows", "ci_lint": ".github/workflows",
         "suite_rules_ci": ".github/workflows", "branch_rules": ".github/workflows", "ci_green": ".github/workflows",
         "ci_type_check": ".github/workflows", "coverage_threshold": ".github/workflows"}


def pack_id(repo: str, check: str) -> str:
    return f"pack-ready-{repo}-{check.replace('_', '-')}"


def _rank(check: str) -> tuple[int, int, int]:
    return (0 if check in MERGE_SIGNAL_CHECKS else 1, _LEVEL.get(check, 9), _ORDER.get(check, 99))


def build_pack(repo: str, check: dict[str, Any], dev_sha: str, *, public_base_url: str = "", run_id: str = ""):
    from auditor.agent_pack import AgentCodingPack

    cid = str(check["id"])
    title, what = GUIDE.get(cid, (str(check.get("label") or cid), f"Make the readiness check `{cid}` pass."))
    detail = str(check.get("detail") or "")
    pid = pack_id(repo, cid)
    base = public_base_url.rstrip("/")
    signal = cid in MERGE_SIGNAL_CHECKS
    return AgentCodingPack(
        work_item_id=pid, kind=KIND,
        priority={"severity": "MEDIUM" if signal else "LOW", "score": 0.5 if signal else 0.3},
        repo={"name": repo, "path": "", "base_branch": "dev"},
        location={"file_path": WHERE.get(cid, ""), "line": 0, "symbol": "", "code_snippet": "", "evidence": detail},
        narrative={
            "title": f"{title} ({repo})",
            "description": "\n".join([
                f"The nightly readiness check `{cid}` ({check.get('label') or cid}, level "
                f"{_LEVEL.get(cid, '?')}) fails on dev ({dev_sha[:12]}): {detail}", "",
                what, "",
                "This pack resolves itself when the check passes on dev in a nightly readiness run "
                "(`ai-audit readiness --repo " + repo + "` shows it now). A passing validate_patch moves it to "
                "in_progress until then."
                + (" CI that runs the tests and is green on dev is what lets a merge rely on it." if signal else "")]),
            "recommendation": what,
            "acceptance_criteria": [f"`ai-audit readiness` reports `{cid}` as pass for {repo} on dev",
                                    "No test skipped, deleted or loosened, and no check switched off, to get there"],
            "missing_evidence": "",
            "finding_type": KIND,  # not a bug: validate_patch asks no repro of it
        },
        impact={"impacted_repos": [repo], "call_path": [], "directly_changed": []},
        governance={"architecture_rules_hit": [], "related_findings": [],
                    "readiness": {"check": cid, "level": _LEVEL.get(cid), "label": check.get("label") or cid,
                                  "dev_sha": dev_sha, "detail": detail}},
        verification={"suggested_test_commands": [], "validate_endpoint": "POST /audit/validate_patch",
                      "readiness_check": cid},
        repair={"pack_url": f"{base}/audit/packs/{pid}" if base else "", "slug": f"readiness/{repo}-{cid}"},
        provenance={"source": "repo_readiness", "run_id": run_id, "detected_at": datetime.now(UTC).isoformat()},
    )


def _material(d: dict[str, Any]) -> Any:
    """What a rewrite compares: the check's verdict text, not timestamps or the commit it was read on."""
    nar = d.get("narrative") or {}
    r = (d.get("governance") or {}).get("readiness") or {}
    return (nar.get("title"), nar.get("recommendation"), r.get("check"), r.get("detail"),
            (d.get("priority") or {}).get("severity"))


def plan(report: dict[str, Any] | None, existing: dict[str, dict[str, Any]], *,
         max_active: int, max_per_repo: int, held: tuple[str, ...] = ()) -> dict[str, Any]:
    """What a sync would do, from the report and the readiness packs there are now (id → pack data).
    Pure: it writes nothing. Returns ``open`` (new or reopened ids, in the order they got room), ``resolve``,
    ``refresh``, ``obsolete`` and ``waiting`` (failed checks the caps left for a later night)."""
    repos = (report or {}).get("repos") or {}
    status = {pid: str(d.get("status") or "open") for pid, d in existing.items()}

    def reopened_since(pid: str) -> bool:  # by a person, after this report: only a later one may close it again
        return person_close.reopened_after(existing[pid].get("status_history"), (report or {}).get("generated_at"))
    wanted: dict[str, tuple[str, dict[str, Any], str]] = {}  # pid → (repo, check, dev_sha), for every check read
    unread: set[str] = set()
    resolve, refresh, candidates, held_now = [], [], [], []
    for repo, r in sorted(repos.items()):
        checks = [c for c in r.get("checks") or [] if isinstance(c, dict) and c.get("id")]
        if not checks:
            unread.add(repo)
            continue
        sha = str(r.get("dev_sha") or "")
        for c in checks:
            pid = pack_id(repo, str(c["id"]))
            wanted[pid] = (repo, c, sha)
            st = status.get(pid)
            if c.get("status") == PASS and st in ACTIVE and not reopened_since(pid):
                resolve.append(pid)
            elif c.get("status") == FAIL:
                if st in ACTIVE or (st == "obsolete" and person_close.record(existing[pid])):
                    refresh.append(pid)  # one a person closed as obsolete stays so, and a changed verdict asks them
                elif st is None or st in REOPEN:
                    if str(c["id"]) in held:
                        held_now.append(pid)
                    else:
                        candidates.append(pid)
    # only a repo the report read can make a pack obsolete: absent (missing, empty or partial report) is unread.
    # known before the caps, so a pack this sync retires does not keep a max_active or max_per_repo slot.
    read = set(repos) - unread
    obsolete = {pid for pid, st in status.items() if st in ACTIVE and pid not in wanted
                and str(((existing[pid].get("repo") or {}).get("name")) or "") in read and not reopened_since(pid)}
    active_by_repo: dict[str, int] = {}
    for pid, st in status.items():
        if st in ACTIVE and pid not in resolve and pid not in obsolete:
            repo = str(((existing[pid].get("repo") or {}).get("name")) or "")
            active_by_repo[repo] = active_by_repo.get(repo, 0) + 1
    room = max(0, max_active - sum(active_by_repo.values()))
    queues: dict[str, list[str]] = {}
    for pid in sorted(candidates, key=lambda p: (_rank(str(wanted[p][1]["id"])), p)):
        queues.setdefault(wanted[pid][0], []).append(pid)
    opened: list[str] = []
    while room > 0:
        # the repo with the fewest active packs, then the one whose next check ranks first
        ready = [(active_by_repo.get(repo, 0), _rank(str(wanted[q[0]][1]["id"])), repo)
                 for repo, q in queues.items() if q and active_by_repo.get(repo, 0) < max_per_repo]
        if not ready:
            break
        _, _, repo = min(ready)
        opened.append(queues[repo].pop(0))
        active_by_repo[repo] = active_by_repo.get(repo, 0) + 1
        room -= 1
    waiting = [p for q in queues.values() for p in q]
    return {"open": opened, "resolve": sorted(resolve), "refresh": sorted(refresh), "obsolete": sorted(obsolete),
            "waiting": sorted(waiting), "held": sorted(held_now), "_wanted": wanted}


def _existing(output_dir: str | Path) -> dict[str, dict[str, Any]]:
    from auditor.agent_pack import list_packs, load_pack

    out = {}
    for entry in list_packs(output_dir, kind=KIND, limit=1_000_000):
        pid = str(entry.get("id") or "")
        if pid and (d := load_pack(output_dir, pid)) is not None:
            out[pid] = d
    return out


def sync_packs(output_dir: str | Path | None = None, *, dry_run: bool = False, public_base_url: str = "",
               run_id: str = "") -> dict[str, Any]:
    """Bring the readiness packs in line with the latest readiness report (see the module docstring)."""
    from auditor.agent_pack import (
        AgentCodingPack,
        load_pack,
        pack_lock,
        rebuild_index,
        refresh_pack_rag,
        reopen_found_back,
        write_pack,
    )

    out = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    report = load_report(out)
    if report is None:
        return {"skipped": "no readiness report"}
    held = limits.words("readiness.pack_checks_held")
    max_active, max_per_repo = limits.count("readiness.packs_max_active"), limits.count("readiness.packs_max_per_repo")
    caps = {"held": held, "max_active": max_active, "max_per_repo": max_per_repo}
    with pack_lock(out):
        existing = _existing(out)
        p = plan(report, existing, max_active=max_active, max_per_repo=max_per_repo, held=held)
        wanted = p.pop("_wanted")
        counts = {k: len(v) for k, v in p.items()}
        if dry_run:
            return {"dry_run": True, **counts, "caps": caps, "would_open": p["open"]}
        changed = False
        for pid in p["resolve"]:
            data = load_pack(out, pid)
            if not data or str(data.get("status") or "open") not in ACTIVE:
                continue
            repo, c, sha = wanted[pid]
            pack = AgentCodingPack.from_dict(data, fallback_id=pid)
            pack.apply_status("resolved", f"readiness check {c['id']} passes on dev ({sha[:12]}): "
                                          f"{str(c.get('detail') or '')[:200]}")
            pack.verification["evidence"] = {"kind": "readiness", "check": c["id"], "dev_sha": sha,
                                             "detail": str(c.get("detail") or "")[:300],
                                             "report_at": report.get("generated_at")}
            write_pack(pack, out, preserve_status=False)
            refresh_pack_rag(out, pack.to_dict())
            changed = True
        for pid in p["refresh"]:
            repo, c, sha = wanted[pid]
            pack = build_pack(repo, c, sha, public_base_url=public_base_url, run_id=run_id)
            if _material(existing[pid]) != _material(pack.to_dict()):
                write_pack(pack, out)  # carries the status over
                refresh_pack_rag(out, load_pack(out, pid))  # the RAG doc shows the new text, with the kept status
                changed = True
        for pid in p["open"]:
            repo, c, sha = wanted[pid]
            pack = build_pack(repo, c, sha, public_base_url=public_base_url, run_id=run_id)
            if pid in existing:  # resolved or obsolete, failing again
                write_pack(pack, out)
                reopen_found_back(pack, out, f"readiness check {c['id']} fails on dev again ({sha[:12]})")
            else:
                write_pack(pack, out, preserve_status=False)
            refresh_pack_rag(out, pack.to_dict())
            changed = True
        for pid in p["obsolete"]:
            data = load_pack(out, pid)
            if not data or str(data.get("status") or "open") not in ACTIVE:
                continue
            pack = AgentCodingPack.from_dict(data, fallback_id=pid)
            pack.apply_status("obsolete", "the readiness report no longer has this check for this repo")
            write_pack(pack, out, preserve_status=False)
            refresh_pack_rag(out, pack.to_dict())
            changed = True
        if changed:
            rebuild_index(out, public_base_url=public_base_url)
    return {**counts, "caps": caps}


def sync_quietly(output_dir: str | Path | None = None, **kw: Any) -> dict[str, Any]:
    """Nightly step: never fails the run. ``readiness.packs_max_active: 0`` opens none."""
    try:
        from conductor.publish import public_base_url

        return sync_packs(output_dir, public_base_url=public_base_url(), **kw)
    except Exception as exc:  # a housekeeping failure must not fail the audit; logged with its trace
        logger.exception("readiness packs failed")
        return {"error": str(exc)[:300]}
