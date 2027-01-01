"""Trust metrics (#52): false-resolve, reopen, recurrence, scan persistence, agent PR reverts, flow."""
from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import re

import auditor.agent_pack  # ValidatedPass is looked up at call time: these files must load on dev
from auditor import trust_metrics as tm
from auditor.agent_pack import (
    emit_packs_from_findings,
    load_pack,
    update_pack_status,
)
from auditor.contracts import Finding
from auditor.db import AuditRun, FindingRecord

T0 = datetime(2026, 11, 1, tzinfo=UTC)


def at(hours: float) -> str:
    return (T0 + timedelta(hours=hours)).isoformat()


def pack(pid: str, *, title: str = "Bug", path: str = "/m/x/app.py", line: int = 10, status: str = "open",
         history: list[tuple[str, float, str]] = (), kind: str = "nightly", detected: float = 0, run: str = "r0",
         repo: str = "x", **gov) -> tm.PackView:
    return tm.pack_view({
        "work_item_id": pid, "kind": kind, "status": status,
        "repo": {"name": repo}, "location": {"file_path": path, "line": line},
        "narrative": {"title": title}, "provenance": {"detected_at": at(detected), "run_id": run},
        "governance": gov,
        "status_history": [{"status": s, "at": at(h), "note": n} for s, h, n in history],
    })


def scan(run: str, hours: float, findings: list[tuple[str, str, int]] = (), repo: str = "x", ftype: str = "bug") -> tm.Scan:
    return tm.Scan(run_id=run, repo=repo, at=T0 + timedelta(hours=hours),
                   findings=[{"path": p, "title": t, "line": ln, "type": ftype} for p, t, ln in findings])


LINT = "validate_patch passed (repo=x, tool=lint_only)"
PYTEST = "validate_patch passed (repo=x, tool=pytest)"


# ── false resolve / reopen ───────────────────────────────────────────────────

@pytest.mark.parametrize(("line", "want"), [("42", 42), (42, 42), ("42-45", 0), ("12.5", 0), ("N/A", 0), ([7], 0), (None, 0)])
def test_a_line_that_is_not_a_number_reads_as_no_line_and_does_not_fail_the_view(line: object, want: int) -> None:
    view = tm.pack_view({"work_item_id": "w", "repo": {"name": "r"}, "location": {"file_path": "a.py", "line": line}})
    assert view.line == want


def test_false_resolve_counts_validator_tools_and_manual() -> None:
    packs = [
        pack("a", status="resolved", history=[("claimed", 1, ""), ("resolved", 2, LINT)]),
        pack("b", status="resolved", history=[("claimed", 1, ""), ("resolved", 2, PYTEST)]),
        pack("c", status="resolved", history=[("resolved", 2, "Already fixed on dev by #9")]),
        pack("d", status="resolved", repo="y", history=[("resolved", 2, "validate_patch passed (repo=y, tool=pytest+npm_checks)")]),
    ]
    m = tm.false_resolve_metric(tm.resolution_events(packs))
    assert (m["resolutions"], m["validator"], m["lint_only"], m["manual"]) == (4, 3, 1, 1)
    assert m["rate"] == pytest.approx(1 / 3, abs=1e-4)
    assert m["methods"]["validator:pytest+npm_checks"] == 1
    assert m["by_repo"]["x"]["rate"] == 0.5 and m["by_repo"]["y"]["rate"] == 0.0
    assert (m["since_bar"], m["rate_since_bar"]) == (0, None)


def test_false_resolve_since_bar_leaves_out_pre_bar_resolutions() -> None:
    bar = "validate_patch passed (repo=x, tool={}, evidence={})"
    packs = [pack(c, status="resolved", history=[("resolved", 2, LINT)]) for c in "abc"]  # before the bar
    packs += [pack("d", status="resolved", history=[("resolved", 3, bar.format("pytest", "repro"))]),
              pack("e", status="resolved", history=[("resolved", 3, bar.format("lint_only", "waiver"))])]
    m = tm.false_resolve_metric(tm.resolution_events(packs))
    assert m["rate"] == pytest.approx(4 / 5, abs=1e-4)
    assert (m["since_bar"], m["lint_only_since_bar"], m["rate_since_bar"]) == (2, 1, 0.5)


def test_a_repro_is_tested_even_when_the_project_run_was_lint_only() -> None:
    note = "validate_patch passed (repo=x, tool=lint_only, evidence={})"
    packs = [pack("a", status="resolved", history=[("resolved", 3, note.format("repro"))]),
             pack("b", status="resolved", history=[("resolved", 3, note.format("waiver"))])]
    m = tm.false_resolve_metric(tm.resolution_events(packs))
    assert (m["lint_only"], m["lint_only_since_bar"], m["rate_since_bar"]) == (1, 1, 0.5)


def test_resolved_twice_is_two_resolutions_but_repeats_are_one() -> None:
    p = pack("a", status="resolved", history=[
        ("resolved", 1, LINT), ("resolved", 1.5, LINT),  # same resolution re-sent
        ("claimed", 2, "came back"), ("resolved", 3, PYTEST),
    ])
    events = tm.resolution_events([p])
    assert [e["method"] for e in events] == ["validator:lint_only", "validator:pytest"]
    r = tm.reopen_metric([p])
    assert (r["ever_resolved"], r["reopened"], r["ids"]) == (1, 1, ["a"])


def test_reopen_ignores_wontfix_and_never_resolved() -> None:
    packs = [
        pack("a", history=[("claimed", 1, ""), ("wontfix", 2, "")]),
        pack("b", history=[("resolved", 1, ""), ("wontfix", 2, "superseded")]),
        pack("c", history=[("claimed", 1, ""), ("open", 2, "")]),
    ]
    r = tm.reopen_metric(packs)
    assert (r["ever_resolved"], r["reopened"], r["rate"]) == (1, 0, 0.0)


# ── recurrence ───────────────────────────────────────────────────────────────

def test_recurrence_pending_until_a_later_scan() -> None:
    p = pack("a", title="Missing timeout on HTTP call", status="resolved", history=[("resolved", 5, PYTEST)])
    r = tm.recurrence_metric([p], [scan("s1", 1, [("app.py", "Missing timeout on HTTP call", 10)])])
    assert (r["observed"], r["pending"], r["rate"]) == (0, 1, None)
    r = tm.recurrence_metric([p], [scan("s2", 6, [])])
    assert (r["observed"], r["regressed"], r["rate"]) == (1, 0, 0.0)


def test_recurrence_from_later_scan_reworded_and_moved_line() -> None:
    p = pack("a", title="Missing timeout on outbound HTTP call", line=10, status="resolved",
             history=[("resolved", 5, LINT)])
    r = tm.recurrence_metric([p], [scan("s2", 6, [("app.py", "Outbound HTTP call has no timeout", 40)])])
    assert (r["observed"], r["regressed"]) == (1, 1)
    assert r["examples"][0]["evidence"].startswith("scan s2")


def test_a_patched_fix_is_judged_from_when_it_landed_on_dev() -> None:
    """validate_patch passing is not the fix shipping: scans of dev before the merge still read the
    unfixed code, so they can't show the fix failed to hold."""
    issue = ("app.py", "Missing timeout on HTTP call", 10)
    p = pack("a", title="Missing timeout on HTTP call", status="resolved", history=[("resolved", 5, PYTEST)])
    before_merge = scan("s2", 6, [issue])
    # not landed: neither observed nor regressed, counted apart
    r = tm.recurrence_metric([p], [before_merge], {"a": None})
    assert (r["observed"], r["regressed"], r["pending"], r["unlanded"]) == (0, 0, 0, 1)
    assert r["unlanded_by_repo"] == {"x": 1}
    # landed at 8: the scan at 6 read code without the fix, the one at 9 is the real test
    landed = {"a": T0 + timedelta(hours=8)}
    r = tm.recurrence_metric([p], [before_merge], landed)
    assert (r["observed"], r["pending"]) == (0, 1)
    r = tm.recurrence_metric([p], [before_merge, scan("s3", 9, [])], landed)
    assert (r["observed"], r["regressed"]) == (1, 0)
    r = tm.recurrence_metric([p], [before_merge, scan("s3", 9, [issue])], landed)
    assert (r["observed"], r["regressed"]) == (1, 1)
    # a scan of the landing commit itself reads the fix
    r = tm.recurrence_metric([p], [scan("s3", 8, [issue])], landed)
    assert r["regressed"] == 1
    # the old behaviour without landing data
    assert tm.recurrence_metric([p], [before_merge])["regressed"] == 1


def test_fix_landings_from_a_naming_pr_else_the_first_change_to_the_file() -> None:
    def resolved(pid: str, note: str = PYTEST, hours: float = 5, path: str = "/m/x/app.py") -> tm.PackView:
        return pack(pid, path=path, status="resolved", history=[("resolved", hours, note)])

    packs = [resolved("named"), resolved("file"), resolved("waiting", path="/m/x/other.py"),
             resolved("manual", note="Already fixed on dev by #9"), resolved("old", hours=-50),
             pack("open"), resolved("elsewhere", path="/m/y/app.py")]
    packs[-1].repo = "y"
    changes = {"x": [(T0 + timedelta(hours=3), {"app.py", "other.py"}),   # before the resolutions
                     (T0 + timedelta(hours=7), {"app.py", "README.md"})]}
    prs = [{"merged_at": at(9), "pack_ids": ["named"]}]
    got = tm.fix_landings(packs, changes, prs, since=T0 - timedelta(hours=24))
    assert got == {"named": T0 + timedelta(hours=9), "file": T0 + timedelta(hours=7), "waiting": None}


def test_path_changes_reads_first_parent_merges(tmp_path: Path) -> None:
    def git(*a: str) -> str:
        return subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True, text=True).stdout

    git("init", "-q", "-b", "dev")
    git("config", "user.email", "t@t"); git("config", "user.name", "t")
    (tmp_path / "a.py").write_text("1\n"); git("add", "."); git("commit", "-qm", "base")
    git("checkout", "-qb", "fix"); (tmp_path / "b.py").write_text("2\n"); git("add", "."); git("commit", "-qm", "fix")
    git("checkout", "-q", "dev"); git("merge", "-q", "--no-ff", "-m", "merge fix", "fix")
    changes = tm.MirrorCommits(tmp_path).path_changes("2000-01-01")
    assert [paths for _, paths in changes] == [{"a.py"}, {"b.py"}]  # the merge, not the branch commit


def test_finding_moved_to_another_file_is_not_a_recurrence() -> None:
    p = pack("a", title="Missing timeout on HTTP call", status="resolved", history=[("resolved", 5, PYTEST)])
    r = tm.recurrence_metric([p], [scan("s2", 6, [("other.py", "Missing timeout on HTTP call", 10)])])
    assert (r["observed"], r["regressed"]) == (1, 0)


def test_recurrence_link_is_definitive_and_one_finding_explains_one_resolution() -> None:
    a = pack("a", title="Client-controlled base URL enables SSRF", status="resolved", history=[("resolved", 5, PYTEST)])
    b = pack("b", title="Client-controlled callback URL enables SSRF", line=40, status="resolved",
             history=[("resolved", 5, PYTEST)])
    new = pack("n", title="Client-controlled base URL enables SSRF", detected=8, run="r9")
    r = tm.recurrence_metric([a, b, new], [scan("s2", 8, [])])
    assert r["regressed"] == 1  # n explains a (exact title), not also b
    assert [e["pack_id"] for e in r["examples"]] == ["a"]

    linked = pack("m", title="Totally reworded", detected=8, run="r9", recurrence_of="b")
    r = tm.recurrence_metric([a, b, linked], [scan("s2", 8, [])])
    assert {e["pack_id"]: e["evidence"] for e in r["examples"]} == {"b": "pack m (recurrence_of)"}


def test_same_run_pack_is_not_evidence() -> None:
    a = pack("a", title="Pickle loaded unsafely", status="resolved", run="r1", history=[("resolved", 5, PYTEST)])
    twin = pack("t", title="Pickle loaded unsafely", run="r1", detected=6)
    r = tm.recurrence_metric([a, twin], [scan("s2", 8, [])])
    assert r["regressed"] == 0


def test_disputed_vs_regressed() -> None:
    a = pack("a", title="Coverage metric computed for unlabelled items", status="resolved",
             history=[("resolved", 5, "Already handled: tag_coverage returns None")])
    b = pack("b", title="Lock file followed through a symlink", path="/m/x/lock.py", status="resolved",
             history=[("resolved", 5, PYTEST)])
    s = scan("s2", 6, [("app.py", "Coverage metric computed for unlabelled items", 10),
                       ("lock.py", "Lock file followed through a planted symlink", 10)])
    r = tm.recurrence_metric([a, b], [s])
    assert (r["observed"], r["regressed"], r["disputed"]) == (2, 1, 1)
    assert r["rate"] == 0.5 and r["dispute_rate"] == 0.5
    assert {e["pack_id"]: e["kind"] for e in r["examples"]} == {"a": "disputed", "b": "regressed"}


def test_non_finding_kinds_are_ignored() -> None:
    p = pack("w", kind="world_model", status="resolved", history=[("resolved", 5, "")])
    assert tm.recurrence_metric([p], [scan("s2", 6, [])])["observed"] == 0


def test_scan_of_code_older_than_the_resolution_is_not_evidence() -> None:
    """The mirrors lag dev until the nightly sync: a scan that ran after a fix but read older
    code (and the packs it emitted) can't show the fix didn't hold (2026-11-17: 48 false
    regressions, every one from a scan of code committed before the resolution)."""
    p = pack("a", title="Missing timeout on HTTP call", status="resolved", history=[("resolved", 5, PYTEST)])
    stale = scan("r9", 8, [("app.py", "Missing timeout on HTTP call", 10)])
    stale.code_at = T0 + timedelta(hours=1)
    linked = pack("n", title="Missing timeout on HTTP call", detected=8, run="r9", recurrence_of="a")
    r = tm.recurrence_metric([p, linked], [stale])
    assert (r["observed"], r["regressed"], r["pending"]) == (0, 0, 1)

    fresh = scan("r10", 9, [("app.py", "Missing timeout on HTTP call", 10)])
    fresh.code_at = T0 + timedelta(hours=6)
    r = tm.recurrence_metric([p, linked], [stale, fresh])
    assert (r["observed"], r["regressed"]) == (1, 1)
    assert r["examples"][0]["evidence"].startswith("scan r10")


def test_unknown_code_time_falls_back_to_the_scan_start() -> None:
    p = pack("a", title="Missing timeout on HTTP call", status="resolved", history=[("resolved", 5, PYTEST)])
    r = tm.recurrence_metric([p], [scan("s2", 6, [("app.py", "Missing timeout on HTTP call", 10)])])
    assert (r["observed"], r["regressed"]) == (1, 1)


def test_load_scans_reads_the_recorded_commit(memdb) -> None:
    from auditor import ui

    with memdb() as s:
        s.add(AuditRun(run_id="repo-1", pipeline="repo-audit", status="success", started_at=T0 + timedelta(hours=10),
                       metadata_json={"scanned_repos": ["x", "y"], "extra": {"scanned_code": {
                           "x": {"sha": "abc", "committed_at": at(2)}}}}))
        s.add(FindingRecord(run_id="repo-1", repo="x", file_path="/home/smk/x/app.py", line=3,
                            finding_type="bug", severity="HIGH", title="t", source="llm", created_at=T0))
    with ui._db_session() as s:
        scans = {sc.repo: sc for sc in tm.load_scans(s, since=T0 - timedelta(days=1))}
    assert scans["x"].code_at == T0 + timedelta(hours=2) and scans["x"].code_time == T0 + timedelta(hours=2)
    assert scans["y"].code_at is None and scans["y"].code_time == T0 + timedelta(hours=10)


def _git(cwd: Path, *args: str, date: str | None = None) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@x", "HOME": str(cwd), "PATH": "/usr/bin:/bin"}
    if date:
        env |= {"GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date}
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True).stdout.strip()


def test_code_time_comes_from_the_mirror_reflog_and_head_commit(tmp_path: Path) -> None:
    from auditor.repo_resolver import head_commit

    repo = tmp_path / "x"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    # Relative to now: a fixed date went stale once "30 days ago" passed it (2026-12-01).
    now = datetime.now(UTC)
    committed = (now - timedelta(days=1)).replace(microsecond=0)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "one", date=committed.isoformat())
    code = head_commit(repo)
    assert code["sha"] == _git(repo, "rev-parse", "HEAD")
    assert tm._parse_ts(code["committed_at"]) == committed  # git may write Z or +00:00
    assert head_commit(tmp_path / "nope") == {}

    later, before_reflog = scan("s", 0), scan("s0", 0)
    later.at, before_reflog.at = now + timedelta(minutes=5), now - timedelta(days=30)
    recorded = scan("s1", 0)
    recorded.code_at = T0
    tm.attach_code_times([later, before_reflog, recorded], {"x": repo})
    assert later.code_at == committed  # the commit's time, not the scan's
    assert before_reflog.code_at is None  # the reflog doesn't reach back: unknown, not the oldest entry
    assert recorded.code_at == T0  # the run's own record wins


# ── scan persistence and flow ────────────────────────────────────────────────

def test_scan_persistence_excludes_findings_resolved_in_between() -> None:
    s1 = scan("s1", 0, [("app.py", "Race on cache write", 1), ("app.py", "Pickle loaded unsafely", 5), ("b.py", "Flaky", 1)])
    s2 = scan("s2", 10, [("app.py", "Race on cache write", 2)])
    fixed = pack("f", title="Pickle loaded unsafely", line=5, history=[("resolved", 5, PYTEST)], status="resolved")
    r = tm.scan_persistence_metric([s1, s2], [fixed])
    assert (r["findings"], r["refound"]) == (2, 1)  # the pickle finding is left out; "Flaky" vanished
    assert r["rate"] == 0.5


def test_scan_persistence_tells_one_rule_firing_twice_in_a_file_apart() -> None:
    """pack-ai-code-auditor-dba6d09e45: a title that is a scanner's rule id matched the same rule anywhere in the
    file, so the hit at line 300 stood in for the vanished one at line 5, and a fix of one left the other out."""
    rule = "python.lang.security.audit.formatted-sql-query"
    s1 = scan("s1", 0, [("db.py", rule, 5), ("db.py", rule, 300), ("db.py", rule, 600), ("app.py", "Race on cache write", 1)])
    s2 = scan("s2", 10, [("db.py", rule, 303), ("app.py", "Race on cache write", 250)])
    fixed = pack("f", title=rule, line=602, path="/m/x/db.py", history=[("resolved", 5, PYTEST)], status="resolved")
    r = tm.scan_persistence_metric([s1, s2], [fixed])
    # line 600's is fixed and left out; line 300's is found again at 303; line 5's is gone. The sentence title is
    # the same issue wherever it moved to.
    assert (r["findings"], r["refound"]) == (3, 2)


def test_flow_pairs_rewordings_and_counts_by_type() -> None:
    s1 = scan("s1", 0, [("app.py", "Model unloaded while inference running", 10), ("app.py", "Gone bug", 50)])
    s2 = scan("s2", 24, [("app.py", "Model unloaded during running inference", 11), ("c.py", "New bug", 1)])
    flow = tm.flow_metric([s1, s2])
    [(_week, f)] = flow.items()
    assert f == {"new": {"bug": 1}, "gone": {"bug": 1}}


def test_load_scans_skips_runs_that_store_no_findings(memdb) -> None:
    """Ecosystem runs list scanned_repos but store no findings; they are not empty scans."""
    from auditor import ui

    with memdb() as s:
        for rid, pipe, h in [("repo-1", "repo-audit", 0), ("eco-1", "ecosystem-audit", 5), ("repo-2", "repo-audit", 10),
                             ("repo-fail", "repo-audit", 12)]:
            s.add(AuditRun(run_id=rid, pipeline=pipe, status="failed" if "fail" in rid else "success",
                           started_at=T0 + timedelta(hours=h), metadata_json={"scanned_repos": ["x", "y"]}))
        s.add(FindingRecord(run_id="repo-1", repo="x", file_path="/home/smk/mirrors/x/app.py", line=3,
                            finding_type="bug", severity="HIGH", title="t", source="llm", created_at=T0))
        s.add(FindingRecord(run_id="repo-2", repo="x", file_path="/home/smk/x/app.py", line=3,
                            finding_type="bug", severity="HIGH", title="t", source="llm", created_at=T0))
    with ui._db_session() as s:
        scans = tm.load_scans(s, since=T0 - timedelta(days=1))
        assert tm.load_scans(s, since=T0 + timedelta(hours=11)) == []  # lookback window
    assert [(sc.run_id, sc.repo, len(sc.findings)) for sc in scans] == [
        ("repo-1", "x", 1), ("repo-1", "y", 0), ("repo-2", "x", 1), ("repo-2", "y", 0)]
    assert {f["path"] for sc in scans for f in sc.findings} == {"app.py"}  # mirror vs home checkout
    assert tm.scan_persistence_metric(scans, [])["rate"] == 1.0


# ── agent PRs ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("title,body,expected", [
    ("fix: resolve 21 ai-code-auditor findings (races, safety)", "", True),
    ("Fix 12 ai-code-auditor findings", "", True),
    ("fix: ai-code-auditor nightly — 43 packs (41 resolved)", "", True),
    ("fix(miso): unload on idle", "Resolves pack-voluptas-0123456789", True),
    ("docs: add ai-code-auditor agent pack awareness", "pack-x-0123456789", False),
    ("Release sync: dev → main", "fixes ai-code-auditor findings", False),
    ("feat: new page", "mentions ai-code-auditor findings in passing", False),
])
def test_is_agent_pr(title: str, body: str, expected: bool) -> None:
    assert tm.is_agent_pr(title, body) is expected


PR = {"repo": "x", "slug": "o/x", "number": 7, "title": "fix: resolve 3 ai-code-auditor findings",
      "merged_at": at(0), "merge_sha": "m" * 40, "commit_shas": ["c" * 40]}


def test_followups_revert_and_fix_forward_and_window() -> None:
    commits = [
        ("r1", at(24), 'Revert "fix: resolve 3 ai-code-auditor findings"\n\nThis reverts commit ' + "m" * 40 + "."),
        ("f1", at(30), "fix: follow-up for #7 edge case"),
        ("late", at(24 * 20), "Revert #7"),
        ("other", at(10), "fix: unrelated #70"),
        ("c" * 40, at(-1), "the PR's own commit"),
    ]
    # a revert counts at any date (#546); a window bounds only the fix-forward
    assert tm.classify_followups(PR, commits) == {"reverts": ["r1", "late"], "fixes": ["f1"]}
    assert tm.classify_followups(PR, commits, window_days=14) == {"reverts": ["r1", "late"], "fixes": ["f1"]}
    late_fix = ("f-late", at(24 * 20), "fix: follow-up for #7 after the window")
    assert tm.classify_followups(PR, [*commits, late_fix], window_days=14)["fixes"] == ["f1"]


def test_revert_of_a_revert_counts_once_against_the_original() -> None:
    commits = [
        ("r1", at(24), "Revert \"fix: resolve 3 ai-code-auditor findings\"\n\nThis reverts commit " + "m" * 40),
        ("r2", at(48), 'Revert "Revert "fix: resolve 3 ai-code-auditor findings""\n\nThis reverts commit r1.'),
    ]
    assert tm.classify_followups(PR, commits)["reverts"] == ["r1"]
    m = tm.agent_pr_metric([PR], lambda repo, since: commits, now=T0 + timedelta(days=30))
    assert (m["merged"], m["observed"], m["mature"], m["reverted"], m["rate"], m["mature_rate"]) == (1, 1, 1, 1, 1.0, 1.0)


def test_agent_pr_without_mirror_is_unobserved() -> None:
    def no_mirror(repo: str, since: str):
        raise FileNotFoundError(repo)
    m = tm.agent_pr_metric([PR], no_mirror, now=T0 + timedelta(days=1))
    assert (m["merged"], m["observed"], m["rate"]) == (1, 0, None)
    assert m["prs"][0]["mature"] is False


def test_mirror_git_log_reads_real_commits(tmp_path: Path) -> None:
    repo = tmp_path / "x"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)
    git("init", "-q", "-b", "dev")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "fix: one\n\nbody #7")
    log = tm.mirror_git_log({"x": repo})("x", "2000-01-01")
    assert len(log) == 1 and log[0][2].startswith("fix: one") and "#7" in log[0][2]


def test_fetch_agent_prs_filters_and_paginates() -> None:
    def node(n: int, title: str, body: str = "", merged: bool = True, repo: str = "x") -> dict:
        return {"number": n, "title": title, "body": body, "url": f"https://g/{repo}/{n}",
                "mergedAt": at(n) if merged else None, "repository": {"name": repo, "nameWithOwner": f"o/{repo}"},
                "mergeCommit": {"oid": f"m{n}"},
                "commits": {"nodes": [{"commit": {"oid": f"c{n}", "message": f"fix\n\nAgent: cursor\nPack: pack-x-{n}"
                                                  if n == 3 else "fix"}}]}}
    pages = {
        None: {"pageInfo": {"hasNextPage": True, "endCursor": "p2"},
               "nodes": [node(1, "Fix 2 ai-code-auditor findings"), node(2, "docs: ai-code-auditor packs")]},
        "p2": {"pageInfo": {"hasNextPage": False}, "nodes": [node(3, "fix: x", "pack-x-0123456789"),
                                                            node(4, "Fix ai-code-auditor findings", repo="elsewhere")]},
    }
    calls = []

    def gql(query: str, variables: dict) -> dict:
        calls.append(variables)
        return {"search": pages[variables["cursor"]] if "ai-code-auditor" in variables["q"] else
                {"pageInfo": {"hasNextPage": False}, "nodes": [node(3, "fix: x", "pack-x-0123456789")]}}

    prs = tm.fetch_agent_prs(gql, "o", repos={"x"}, start="2026-11", now=T0 + timedelta(days=40))
    assert [(p["number"], p["pack_ids"]) for p in prs] == [(1, []), (3, ["pack-x-0123456789", "pack-x-3"])]
    # one query per repo, month and search term: none reaches GitHub's 1000-result cap
    firsts = sorted(c["q"] for c in calls if c["cursor"] is None)
    assert len(firsts) == 4 and all(q.startswith("repo:o/x is:pr is:merged merged:2026-1") for q in firsts)
    assert {q.split()[3] for q in firsts} == {"merged:2026-11-01..2026-11-30", "merged:2026-12-01..2026-12-31"}
    assert prs[0]["commit_shas"] == ["c1"] and prs[0]["merge_sha"] == "m1"
    assert [p["claimed_agents"] for p in prs] == [[], ["cursor"]]  # what the trailers claim: display only
    # a row cached before the key was renamed still shows its claim
    assert tm.claimed_agents({"agents": ["cursor"]}) == ["cursor"] and tm.claimed_agents({}) == []


def _capped_github(per_day: dict[str, int]):
    """GitHub's search as it answers: every match in ``issueCount``, at most 1000 listed, 50 a page, no error."""
    prs = [{"number": n, "title": "Fix ai-code-auditor findings", "body": "", "url": f"https://g/x/{n}",
            "mergedAt": f"{day}T10:00:00Z", "repository": {"name": "x", "nameWithOwner": "o/x"}}
           for n, day in enumerate(d for d, k in per_day.items() for _ in range(k))]

    def gql(_query: str, v: dict) -> dict:
        first, last = re.search(r"merged:(\S+?)\.\.(\S+)", v["q"]).groups()
        hits = [p for p in prs if first <= p["mergedAt"][:10] <= last]
        i = int(v["cursor"] or 0)
        more = i + 50 < min(len(hits), 1000)
        return {"search": {"issueCount": len(hits), "nodes": hits[:1000][i:i + 50],
                           "pageInfo": {"hasNextPage": more, "endCursor": str(i + 50)}}}
    return gql


@pytest.mark.parametrize("per_day", [
    {f"2026-12-{d:02d}": 70 for d in range(1, 32)},                     # a month over the cap
    {"2026-12-01": 3, "2026-12-30": 1000, "2026-12-31": 1000},          # two full days at its end
    {"2026-12-05": 1000},                                               # at the cap: no split
])
def test_every_merged_pr_is_listed_when_a_month_passes_the_search_cap(per_day) -> None:
    """ai-code-auditor passed 1000 in December 2026: about 600 merged PRs fell off their agents' records."""
    got = tm.fetch_agent_prs(_capped_github(per_day), "o", repos={"x"}, start="2026-12",
                             now=datetime(2026, 12, 31, tzinfo=UTC))
    assert len(got) == sum(per_day.values())


def test_a_listing_that_cannot_be_whole_raises_and_keeps_the_saved_list(tmp_path, monkeypatch) -> None:
    from auditor import merge_poll, pr_intel

    now = datetime(2026, 12, 31, tzinfo=UTC)
    with pytest.raises(tm.IncompleteSearch, match="1001 PRs in one day"):
        tm.fetch_agent_prs(_capped_github({"2026-12-05": 1001}), "o", repos={"x"}, start="2026-12", now=now)
    with pytest.raises(tm.IncompleteSearch, match="more than 2 pages"):
        tm.fetch_agent_prs(_capped_github({"2026-12-05": 101}), "o", repos={"x"}, start="2026-12", now=now, max_pages=2)
    saved = tmp_path / tm.PRS_CACHE_NAME
    saved.write_text('{"prs": [{"number": 7}]}')
    monkeypatch.setattr(tm, "suite_repos", lambda p=None: {"x"})
    monkeypatch.setattr(merge_poll, "github_token", lambda: "t")
    monkeypatch.setattr(pr_intel, "github_graphql", lambda _t: _capped_github({"2026-12-05": 1001}))
    with pytest.raises(tm.IncompleteSearch):
        tm.refresh_prs(tmp_path)
    assert tm.load_prs_cache(tmp_path) == [{"number": 7}]


@pytest.mark.parametrize("answer, why", [
    ({"search": {"issueCount": 120, "nodes": [{"number": n, "url": f"https://g/x/{n}"} for n in range(50)],
                 "pageInfo": {"hasNextPage": False}}}, "matches 120 PRs and listed 50"),
    ({"search": None}, "gave no answer"),
])
def test_a_short_answer_from_github_does_not_pass_for_a_whole_listing(answer, why) -> None:
    with pytest.raises(tm.IncompleteSearch, match=why):
        tm.fetch_agent_prs(lambda _q, _v: answer, "o", repos={"x"}, start="2026-12",
                           now=datetime(2026, 12, 31, tzinfo=UTC))


def test_a_pr_merged_while_the_list_is_read_is_not_a_short_answer() -> None:
    """The count goes up between two pages and the new PR isn't on either: the next refresh lists it."""
    github = _capped_github({"2026-12-05": 60})

    def gql(query: str, v: dict) -> dict:
        got = github(query, v)
        got["search"]["issueCount"] += bool(v["cursor"])
        return got
    got = tm.fetch_agent_prs(gql, "o", repos={"x"}, start="2026-12", now=datetime(2026, 12, 31, tzinfo=UTC))
    assert len(got) == 60


# ── end to end ───────────────────────────────────────────────────────────────

def test_refresh_writes_report_and_appends_history(tmp_path: Path, memdb, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    f = Finding(id="llm:u:1", type="bug", severity="HIGH", repo="x", file_path="/m/x/app.py", line=10,
                title="Missing timeout on HTTP call", description="d", evidence="e", recommendation="r", source="llm")
    [p] = emit_packs_from_findings([f], output_dir=tmp_path, kind="nightly", run_id="run-1")
    update_pack_status(tmp_path, p.work_item_id, "claimed")
    update_pack_status(tmp_path, p.work_item_id, "resolved", LINT,
                       via_validate_patch=auditor.agent_pack.ValidatedPass("r", pack_id=p.work_item_id))
    (tmp_path / tm.PRS_CACHE_NAME).write_text(json.dumps({"prs": [PR]}))
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text("mirrors: []\n")
    _one_scan(memdb)

    r1 = tm.refresh(tmp_path, mirrors_path=mirrors)
    r2 = tm.refresh(tmp_path, mirrors_path=mirrors)
    assert r1["headline"]["false_resolve_rate"] == 1.0
    assert r1["agent_prs"]["merged"] == 1 and r1["agent_prs"]["observed"] == 0
    assert tm.load_report(tmp_path)["headline"]["at"] == r2["headline"]["at"]
    assert len(tm.load_history(tmp_path)) == 2


def test_emit_links_a_comeback_to_its_resolved_pack(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")

    def f(title: str, line: int = 10) -> Finding:
        return Finding(id=f"llm:u:{line}", type="bug", severity="HIGH", repo="x", file_path="/m/x/s3.py", line=line,
                       title=title, description="d", evidence="e", recommendation="r", source="llm")

    [fixed] = emit_packs_from_findings([f("Pickle loaded with weights_only=False")], output_dir=tmp_path,
                                       kind="nightly", run_id="run-1")
    update_pack_status(tmp_path, fixed.work_item_id, "resolved", PYTEST,
                       via_validate_patch=auditor.agent_pack.ValidatedPass("r", pack_id=fixed.work_item_id))
    [back] = emit_packs_from_findings([f("Pickle loaded with weights_only=False here too", 12)],
                                      output_dir=tmp_path, kind="nightly", run_id="run-2")
    assert back.work_item_id != fixed.work_item_id
    data = load_pack(tmp_path, back.work_item_id)
    assert data["status"] == "open" and data["governance"]["recurrence_of"] == fixed.work_item_id
    # a re-emit of the comeback keeps the link
    [again] = emit_packs_from_findings([f("Pickle loaded with weights_only=False here too", 12)],
                                       output_dir=tmp_path, kind="nightly", run_id="run-2")
    assert load_pack(tmp_path, again.work_item_id)["governance"]["recurrence_of"] == fixed.work_item_id
    r = tm.recurrence_metric(tm.load_packs(tmp_path), [])
    assert r["regressed"] == 1 and "recurrence_of" in r["examples"][0]["evidence"]


# ── API, page, pipeline tail ─────────────────────────────────────────────────

def test_api_serves_report_and_history(tmp_path: Path, memdb, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from auditor.audit_api import app

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    client = TestClient(app)
    assert client.get("/audit/trust.json").status_code == 404
    assert client.get("/audit/trust.json?history=1").json() == {"history": []}
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text("mirrors: []\n")
    tm.refresh(tmp_path, mirrors_path=mirrors)
    body = client.get("/audit/trust.json").json()
    assert set(body) >= {"false_resolve", "reopen", "recurrence", "scan_persistence", "agent_prs", "flow", "headline"}
    assert body["agent_prs"] is None  # no PR list cached: unknown, not zero
    assert len(client.get("/audit/trust.json?history=1").json()["history"]) == 1


def test_refresh_endpoint_requires_auth(tmp_path: Path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from auditor.audit_api import app

    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "secret")
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    assert TestClient(app).post("/audit/trust/refresh").status_code in (401, 403)


def test_refresh_quietly_respects_toggle_and_swallows_errors(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_TRUST_METRICS", "0")
    assert "skipped" in tm.refresh_quietly(tmp_path)
    monkeypatch.setenv("AI_AUDIT_TRUST_METRICS", "1")
    monkeypatch.setattr(tm, "refresh", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert tm.refresh_quietly(tmp_path) == {"error": "boom"}


def test_evidence_window_counts_only_recent_resolutions() -> None:
    bar = "validate_patch passed (repo=x, tool={}, evidence={})"
    old = [pack(c, status="resolved", history=[("resolved", -24 * 30, bar.format("lint_only", "waiver"))]) for c in "ab"]
    new = [pack("c", status="resolved", history=[("resolved", 0, bar.format("pytest", "repro"))])]
    m = tm.false_resolve_metric(tm.resolution_events(old + new), now=T0 + timedelta(hours=1))
    assert m["rate_since_bar"] == pytest.approx(2 / 3, abs=1e-4)
    w = m["window"]
    assert (w["days"], w["resolutions"], w["lint_only"], w["waived"], w["rate"]) == (tm.GATE_WINDOW_DAYS, 1, 0, 0, 0.0)


def test_rel_path_keeps_dotfiles_and_dot_dirs():
    assert tm.rel_path("argus-x", ".github/workflows/ci.yml") == ".github/workflows/ci.yml"
    assert tm.rel_path("argus-x", ".env") == ".env"
    assert tm.rel_path("argus-x", "././src/a.py") == "src/a.py"
    assert tm.rel_path("argus-x", "/home/smk/argus-x/.github/ci.yml") == ".github/ci.yml"


# ── scanner rule ids, closures that aren't GC's, builds that lost their inputs ──

SEMGREP = "python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected"


def test_another_hit_of_a_scanner_rule_is_not_the_resolved_one_coming_back() -> None:
    """A scanner's title is its rule id: the same for every hit, and sharing words with other rules."""
    fixed = [("resolved", 2, PYTEST)]
    packs = [
        pack("far", title=SEMGREP, line=58, status="resolved", history=fixed),
        pack("near", title=SEMGREP, path="/m/x/b.py", line=58, status="resolved", history=fixed),
        pack("other-rule", title="yaml.github-actions.security.github-actions-mutable-action-tag", path="/m/x/ci.yml",
             line=29, status="resolved", history=fixed),
    ]
    later = scan("r2", 30, [
        ("app.py", SEMGREP, 300),                                                          # another call site
        ("b.py", SEMGREP, 61),                                                             # the same one, moved 3 lines
        ("ci.yml", "yaml.github-actions.security.workflow-run-target-code-checkout", 31),  # a different rule nearby
    ])
    outcomes: dict[str, str] = {}
    m = tm.recurrence_metric(packs, [later], outcomes=outcomes)
    assert outcomes == {"far": "held", "near": "regressed", "other-rule": "held"}
    assert (m["observed"], m["regressed"]) == (3, 1)


def test_a_recurrence_link_between_rule_ids_is_rechecked_and_a_model_link_is_not() -> None:
    fixed = [("resolved", 2, PYTEST)]
    packs = [
        pack("s", title="hardcoded_sql_expressions", line=51, status="resolved", history=fixed),
        pack("s2", title="hardcoded_sql_expressions", line=400, detected=30, run="r2", recurrence_of="s"),
        pack("m", title="Token compared with ==", path="/m/x/m.py", line=5, status="resolved", history=fixed),
        pack("m2", title="Completely different words", path="/m/x/m.py", line=400, detected=30, run="r2",
             recurrence_of="m"),
    ]
    outcomes: dict[str, str] = {}
    tm.recurrence_metric(packs, [scan("r2", 30)], outcomes=outcomes)
    assert outcomes == {"s": "held", "m": "regressed"}


def test_emit_does_not_link_another_hit_of_a_scanner_rule(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")

    def hit(path: str, line: int, run: str) -> list:
        f = Finding(id=f"bandit:B608:/m/x/{path}:{line}", type="security", severity="MEDIUM", repo="x",
                    file_path=f"/m/x/{path}", line=line, title="hardcoded_sql_expressions", description="d",
                    evidence="e", recommendation="r", source="bandit")
        return emit_packs_from_findings([f], output_dir=tmp_path, kind="nightly", run_id=run)

    fixed = {}
    for path in ("q.py", "r.py"):
        [first] = hit(path, 51, "run-1")
        update_pack_status(tmp_path, first.work_item_id, "resolved", PYTEST,
                           via_validate_patch=auditor.agent_pack.ValidatedPass("r", pack_id=first.work_item_id))
        fixed[path] = first.work_item_id
    [elsewhere] = hit("q.py", 400, "run-2")  # another query in the file
    [moved] = hit("r.py", 54, "run-2")       # the resolved one, three lines down
    assert not elsewhere.governance.get("recurrence_of")
    assert moved.governance.get("recurrence_of") == fixed["r.py"]


def test_gc_precision_counts_only_gcs_own_closures() -> None:
    """A bulk close to ``obsolete`` by a person reopens on the next report like a GC close, and isn't one."""
    bulk = "Closed in bulk (2026-12-06): importer-only diff_audit finding."
    packs = [
        pack("gc-held", status="obsolete", history=[("obsolete", 1, "gc (code_changed): gone")]),
        pack("gc-back", history=[("obsolete", 1, "gc (not_rescanned): quiet"), ("open", 2, "reported again")]),
        pack("bulk-back", history=[("obsolete", 1, bulk), ("open", 2, "reported again after pack GC closed it (gc)")]),
        pack("bulk-held", status="obsolete", history=[("obsolete", 1, bulk)]),
        # closed by hand, reported again, then closed by GC for real: GC's closure is the one judged
        pack("both", status="obsolete", history=[("obsolete", 1, bulk), ("open", 2, ""), ("obsolete", 3, "gc (file_gone): x")]),
    ]
    g = tm.gc_metric(packs)
    assert (g["closed"], g["reopened"], g["rate"]) == (3, 1, 0.3333)
    assert set(g["by_rule"]) == {"code_changed", "not_rescanned", "file_gone"}
    assert g["not_gc"] == {"closed": 3, "reopened": 2}


def _one_scan(memdb) -> None:
    now = datetime.now(UTC) - timedelta(hours=1)  # before anything the test resolves
    with memdb() as s:
        s.add(AuditRun(run_id="repo-1", pipeline="repo-audit", status="success", started_at=now,
                       metadata_json={"scanned_repos": ["x"]}))
        s.add(FindingRecord(run_id="repo-1", repo="x", file_path="/m/x/a.py", line=1,
                            finding_type="bug", severity="HIGH", title="t", source="llm", created_at=now))


@pytest.mark.parametrize("trace", ["pack", "history"])
@pytest.mark.parametrize("last", [None, "{half a rep", '{"inputs": {"scans": 0}}'])
def test_a_refresh_without_scans_writes_nothing_on_an_install_that_has_scanned(
        tmp_path: Path, memdb, monkeypatch, trace: str, last: str | None) -> None:
    """With no last report (moved aside, lost or unreadable) nothing compared the count, and a findings DB that read
    empty became the new report. What earlier scans left behind says that it isn't a new install."""
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    mirrors, report, history = (tmp_path / n for n in ("mirrors.yaml", tm.REPORT_NAME, tm.HISTORY_NAME))
    mirrors.write_text("mirrors: []\n")
    if trace == "pack":
        emit_packs_from_findings([Finding(id="llm:1", type="bug", severity="HIGH", repo="x", file_path="/m/x/a.py",
                                          line=1, title="Bug", description="d", evidence="e", recommendation="r",
                                          source="llm")], output_dir=tmp_path, kind="nightly", run_id="run-1")
    else:
        history.write_text(json.dumps({"at": at(0), "scan_persistence": 0.9}) + "\n")
    if last is not None:
        report.write_text(last)
    rows = history.read_bytes() if history.exists() else None
    with pytest.raises(tm.LostInputs, match="returned no scans, and .* not a new install"):
        tm.refresh(tmp_path, mirrors_path=mirrors)
    assert (report.read_text() if report.exists() else None) == last
    assert (history.read_bytes() if history.exists() else None) == rows
    _one_scan(memdb)
    tm.refresh(tmp_path, mirrors_path=mirrors)  # works by itself once the DB is read again
    assert tm.load_report(tmp_path)["inputs"]["scans"] == 1


def test_a_new_install_gets_its_report_before_and_after_a_first_scan_that_found_nothing(tmp_path: Path, memdb) -> None:
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text("mirrors: []\n")
    tm.refresh(tmp_path, mirrors_path=mirrors)
    with memdb() as s:
        s.add(AuditRun(run_id="repo-1", pipeline="repo-audit", status="success", started_at=datetime.now(UTC),
                       metadata_json={"scanned_repos": ["x"]}))
    for _ in range(2):
        assert tm.refresh(tmp_path, mirrors_path=mirrors)["inputs"]["scans"] == 0
    (tmp_path / tm.REPORT_NAME).unlink()  # its history rows measured no scans: still no sign of one
    tm.refresh(tmp_path, mirrors_path=mirrors)
    assert len(tm.load_history(tmp_path)) == 4


def test_refresh_refuses_a_build_that_lost_its_scans(tmp_path: Path, memdb, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text("mirrors: []\n")
    emit_packs_from_findings([Finding(id="llm:1", type="bug", severity="HIGH", repo="x", file_path="/m/x/a.py", line=1,
                                      title="Bug", description="d", evidence="e", recommendation="r", source="llm")],
                             output_dir=tmp_path, kind="nightly", run_id="run-1")
    good = {"generated_at": at(0), "inputs": {"scans": 32}, "marker": "last good"}
    (tmp_path / tm.REPORT_NAME).write_text(json.dumps(good))
    with pytest.raises(tm.LostInputs, match="no scans"):
        tm.refresh(tmp_path, mirrors_path=mirrors)  # memdb holds no runs: the DB a refresh reads mid-migration
    assert json.loads((tmp_path / tm.REPORT_NAME).read_text()) == good
    assert not (tmp_path / tm.HISTORY_NAME).exists()
    assert "refused" in tm.refresh_quietly(tmp_path, mirrors_path=mirrors, refresh_github=False)["error"]


def test_lost_inputs_detects_a_missing_mirror_even_when_another_remains() -> None:
    last = {"pack_commits": {"commits": 5, "commits_by_mirror": {"main": 3, "other": 2}}}
    report = {"pack_commits": {"commits": 3, "commits_by_mirror": {"main": 3}}}
    assert tm.lost_inputs(last, report) == [
        "mirror other no longer showed a pack commit (the last report read 2)"]


def _dev_with_a_pack_commit(path: Path) -> None:
    path.mkdir()
    for a in (("init", "-q", "-b", "dev"), ("commit", "-q", "--allow-empty", "-m", "fix: x\n\nPack: pack-x-0123456789")):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=path, check=True, capture_output=True)


def _mirrors_yaml(path: Path, *names: str) -> Path:
    path.write_text(json.dumps({"mirrors": [{"name": n, "path": str(path.parent / n)} for n in names]}))
    return path


def test_a_mirror_taken_out_of_the_config_no_longer_refuses_the_refresh(tmp_path: Path, memdb) -> None:
    out = tmp_path / "out"
    out.mkdir()
    for name in ("kept", "gone"):
        _dev_with_a_pack_commit(tmp_path / name)
    config = _mirrors_yaml(tmp_path / "mirrors.yaml", "kept", "gone")
    assert tm.refresh(out, mirrors_path=config)["pack_commits"]["commits_by_mirror"] == {"kept": 1, "gone": 1}

    (tmp_path / "gone").rename(tmp_path / "renamed")
    with pytest.raises(tm.LostInputs, match="mirror gone"):  # still configured: a mount that is missing
        tm.refresh(out, mirrors_path=config)
    for broken in ("mirrors: [", "mirrors: []", json.dumps({"mirrors": [{"name": "kept", "path": str(tmp_path / "kept")},
                                                                       {"path": str(tmp_path / "gone")}]})):
        config.write_text(broken)  # a config that doesn't say what the set is removes nothing
        with pytest.raises(tm.LostInputs, match="mirror gone"):
            tm.refresh(out, mirrors_path=config)
    config.unlink()
    with pytest.raises(tm.LostInputs, match="mirror gone"):
        tm.refresh(out, mirrors_path=config)

    _mirrors_yaml(config, "kept", "renamed")
    assert tm.refresh(out, mirrors_path=config)["pack_commits"]["commits_by_mirror"] == {"kept": 1, "renamed": 1}
    _dev_with_a_pack_commit(tmp_path / "new")
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--amend", "--allow-empty",
                    "-m", "no trailer"], cwd=tmp_path / "new", check=True, capture_output=True)
    _mirrors_yaml(config, "new")  # every mirror that had pack commits is gone from the set
    assert tm.refresh(out, mirrors_path=config)["pack_commits"]["commits_by_mirror"] == {"new": 0}


@pytest.mark.parametrize("fault", ["no ref", "git fails", "timeout"])
def test_a_mirror_git_cannot_read_refuses_the_refresh(tmp_path: Path, memdb, monkeypatch, fault) -> None:
    out = tmp_path / "out"
    out.mkdir()
    for name in ("a", "b"):
        _dev_with_a_pack_commit(tmp_path / name)
    config = _mirrors_yaml(tmp_path / "mirrors.yaml", "a", "b")
    tm.refresh(out, mirrors_path=config)
    good = (out / tm.REPORT_NAME).read_bytes()
    real, step = subprocess.run, "rev-parse" if fault == "no ref" else "log"

    def run(cmd, **kw):
        if str(kw.get("cwd")) == str(tmp_path / "b") and step in cmd:
            if fault == "timeout":
                raise subprocess.TimeoutExpired(cmd, 60)
            return subprocess.CompletedProcess(cmd, 128, "", "fatal")
        return real(cmd, **kw)

    monkeypatch.setattr(tm.subprocess, "run", run)
    with pytest.raises(tm.LostInputs, match="mirror b"):
        tm.refresh(out, mirrors_path=config)
    assert (out / tm.REPORT_NAME).read_bytes() == good


def test_a_timeout_on_dev_does_not_read_the_checked_out_branch_instead(tmp_path: Path, monkeypatch) -> None:
    _dev_with_a_pack_commit(tmp_path / "x")
    real = subprocess.run

    def run(cmd, **kw):
        if "origin/dev" in cmd:
            raise subprocess.TimeoutExpired(cmd, 60)
        return real(cmd, **kw)

    assert tm.MirrorCommits(tmp_path / "x").ref == "HEAD"  # no origin/dev: HEAD is its dev
    monkeypatch.setattr(tm.subprocess, "run", run)
    assert tm.MirrorCommits(tmp_path / "x").commits("2000-01-01") is None


def test_refresh_refuses_a_build_that_lost_most_of_its_scans(tmp_path: Path, memdb, monkeypatch) -> None:
    """A findings DB that still returns some scans, but under half the last report, is not a measurement.

    Nightly refresh (POST /audit/trust/refresh and ``ai-audit trust recompute``) used to write that build:
    ``lost_inputs`` refused only a read of zero, so a truncated or wrong DB produced the same false regressions.
    """
    last = {"inputs": {"scans": 32}}
    assert tm.lost_inputs(last, {"inputs": {"scans": 16}}) == []  # exactly half still counts
    assert tm.lost_inputs(last, {"inputs": {"scans": 31}}) == []
    assert tm.lost_inputs(last, {"inputs": {"scans": 40}}) == []
    assert tm.lost_inputs(None, {"inputs": {"scans": 1}}) == []
    [dropped] = tm.lost_inputs(last, {"inputs": {"scans": 15}})
    assert "15" in dropped and "32" in dropped and "under half" in dropped
    assert tm.lost_inputs(last, {"inputs": {"scans": 0}}) == [
        "the findings DB returned no scans (the last report read 32)"]
    [one_of_three] = tm.lost_inputs({"inputs": {"scans": 3}}, {"inputs": {"scans": 1}})
    assert "1" in one_of_three and "3" in one_of_three
    assert tm.lost_inputs({"inputs": {"scans": 2}}, {"inputs": {"scans": 1}}) == []
    [unreadable] = tm.lost_inputs({"inputs": {"scans": 32}}, {"inputs": {"scans": "abc"}})
    assert "abc" in unreadable and "32" in unreadable and "under half" in unreadable

    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text("mirrors: []\n")
    now = datetime.now(UTC)
    with memdb() as s:
        s.add(AuditRun(run_id="repo-1", pipeline="repo-audit", status="success", started_at=now,
                       metadata_json={"scanned_repos": ["x"]}))
        s.add(FindingRecord(run_id="repo-1", repo="x", file_path="/m/x/a.py", line=1,
                            finding_type="bug", severity="HIGH", title="t", source="llm", created_at=now))
    good = {"generated_at": at(0), "inputs": {"scans": 32}, "marker": "last good"}
    (tmp_path / tm.REPORT_NAME).write_text(json.dumps(good))
    # one stored scan against the last report's 32: a partial read, not the zero the old guard caught
    with pytest.raises(tm.LostInputs, match=r"1 scan, down from 32") as raised:
        tm.refresh(tmp_path, mirrors_path=mirrors)
    assert "under half" in str(raised.value)
    assert json.loads((tmp_path / tm.REPORT_NAME).read_text()) == good
    assert not (tmp_path / tm.HISTORY_NAME).exists()
    quiet = tm.refresh_quietly(tmp_path, mirrors_path=mirrors, refresh_github=False)
    assert "refused" in quiet["error"] and "1 scan, down from 32" in quiet["error"]


def test_a_refused_scan_drop_names_the_way_out_and_the_way_out_works(tmp_path: Path, memdb, monkeypatch) -> None:
    """A real drop is refused at every refresh, so the refusal says what a person does, and that step is followed
    here: the whole refresh works, the history keeps every row, and the next refresh compares with the new count."""
    from auditor import server_tag

    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text("mirrors: []\n")
    now = datetime.now(UTC)
    with memdb() as s:
        s.add(AuditRun(run_id="repo-1", pipeline="repo-audit", status="success", started_at=now,
                       metadata_json={"scanned_repos": ["x"]}))
        s.add(FindingRecord(run_id="repo-1", repo="x", file_path="/m/x/a.py", line=1,
                            finding_type="bug", severity="HIGH", title="t", source="llm", created_at=now))
    report, history = tmp_path / tm.REPORT_NAME, tmp_path / tm.HISTORY_NAME
    report.write_text(json.dumps({"generated_at": at(0), "inputs": {"scans": 33}}))
    history.write_text(json.dumps({"at": at(0)}) + "\n")
    rows = history.read_bytes()
    error = tm.refresh_quietly(tmp_path, mirrors_path=mirrors, refresh_github=False)["error"]
    assert "at least 17 scans" in error and "a person has confirmed" in error
    assert error.endswith("run the command again")  # the caller's copy isn't cut short of the step
    assert "If its trust_metrics step fails, move the file back. If only another step fails, don't" in error
    report.rename(tmp_path / "trust.json.aside")
    assert history.read_bytes() == rows
    assert server_tag.harm_events("x", tmp_path, None, lambda sha: "") is None  # no report: a tag is refused
    tm.refresh(tmp_path, mirrors_path=mirrors)
    assert json.loads(report.read_text())["inputs"]["scans"] == 1
    assert history.read_bytes().startswith(rows) and len(history.read_text().splitlines()) == 2
    tm.refresh(tmp_path, mirrors_path=mirrors)  # no longer refused


def test_the_way_out_is_offered_only_for_a_drop_a_person_could_confirm(monkeypatch) -> None:
    last = {"inputs": {"scans": 32}, "pack_commits": {"commits": 5}}
    mirrors_read = {"pack_commits": {"commits": 5}}
    assert "a person has confirmed" in tm.scan_drop_way_out(last, {"inputs": {"scans": 15}} | mirrors_read)
    # no scans at all, or the mirrors' history lost too: not a measurement, and with no last report nothing would check
    for lost in ({"inputs": {"scans": 0}} | mirrors_read, {"inputs": {"scans": 15}}):
        way = tm.scan_drop_way_out(last, lost)
        assert "at least 16 scans" in way and "person" not in way
    monkeypatch.setattr("auditor.profile.active", lambda: SimpleNamespace(name="p", dir=Path("/a b/p")))
    way = tm.scan_drop_way_out(last, {"inputs": {"scans": 15}} | mirrors_read)
    assert "`ai-audit --profile '/a b/p' trust recompute`" in way  # else it recomputes the suite's reports
    assert tm.scan_drop_way_out(last, {"inputs": {"scans": 32}}) == ""  # only the mirrors were lost


def test_history_leaves_out_rows_measured_without_scans(tmp_path: Path) -> None:
    rows = [{"at": at(0), "recurrence_rate": 0.03, "recurrence_observed": 3656, "scan_persistence": 0.91},
            {"at": at(1), "recurrence_rate": 0.95, "recurrence_observed": 698, "scan_persistence": None},
            {"at": at(2), "recurrence_rate": None, "recurrence_observed": 0, "scan_persistence": None},  # a new install
            {"at": at(3), "recurrence_rate": 0.04, "recurrence_observed": 151}]                          # before the key
    (tmp_path / tm.HISTORY_NAME).write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert [r["at"] for r in tm.load_history(tmp_path)] == [at(0), at(2), at(3)]
    assert len((tmp_path / tm.HISTORY_NAME).read_text().splitlines()) == 4  # the file itself is never rewritten


def test_a_pack_closed_as_obsolete_by_hand_does_not_reopen_in_gcs_name(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    f = Finding(id="llm:u:1", type="bug", severity="HIGH", repo="x", file_path="/m/x/app.py", line=10,
                title="Missing timeout on HTTP call", description="d", evidence="e", recommendation="r", source="llm")
    [p] = emit_packs_from_findings([f], output_dir=tmp_path, kind="nightly", run_id="run-1")
    update_pack_status(tmp_path, p.work_item_id, "obsolete", "Closed in bulk: importer-only diff_audit finding.")
    emit_packs_from_findings([f], output_dir=tmp_path, kind="nightly", run_id="run-2")
    data = load_pack(tmp_path, p.work_item_id)
    assert data["status"] == "open" and "pack GC" not in data["status_note"].replace("not by pack GC", "")
    g = tm.gc_metric(tm.load_packs(tmp_path))
    assert (g["closed"], g["reopened"], g["not_gc"]) == (0, 0, {"closed": 1, "reopened": 1})


def test_an_earlier_wontfix_duplicate_does_not_dismiss_a_later_rereport() -> None:
    """A wontfix that predates the resolution shares the title and is not the re-report."""
    fixed = [("resolved", 10, PYTEST)]
    packs = [
        pack("fixed", title="Timeout missing on outbound call", status="resolved", history=fixed),
        pack("dup", title="Timeout missing on outbound call", detected=1, run="r0", status="wontfix",
             history=[("wontfix", 1, "duplicate")], duplicate_of="fixed"),
    ]
    later = scan("r3", 20, [("app.py", "Timeout missing on outbound call", 10)])
    m = tm.recurrence_metric(packs, [later])
    assert (m["regressed"], m["disputed"], m["disputed_rereports"]) == (1, 0, 0)


def test_what_came_back_on_a_pack_dated_by_its_run_is_counted_apart() -> None:
    """A later pack whose run has no scan (a diff review, a hunt) is dated by when it ran, not by the code it read:
    it still counts, and the report says how much of what came back rests on such a date."""
    fixed = [("resolved", 2, PYTEST)]
    packs = [
        pack("a", title="Timeout missing on outbound call", status="resolved", history=fixed),
        pack("a2", title="Timeout missing on outbound call here", detected=30, run="review-1"),  # no scan of that run
        pack("b", title="Upload read into memory with no cap", path="/m/x/b.py", status="resolved", history=fixed),
        pack("b2", title="Upload read into memory with no size cap", path="/m/x/b.py", detected=99, run="r2"),
        pack("c", title="Token compared with ==", path="/m/x/c.py", status="resolved", history=fixed),
    ]
    m = tm.recurrence_metric(packs, [scan("r2", 30), scan("r3", 50)])
    assert (m["observed"], m["regressed"], m["run_dated"], m["regressed_run_dated"]) == (3, 2, 1, 1)
    assert m["rate"] == round(2 / 3, 4)  # in no rate: the run-dated return still counts


def test_a_merge_review_is_dated_by_the_commit_it_read() -> None:
    """By the commit the audit log names; before that log, by dev's tip when the run started."""
    start = int(T0.timestamp())
    h = tm.DevHistory(arrival={"old": T0 - timedelta(hours=5), "side": T0 - timedelta(hours=1),
                               "tip": T0 - timedelta(hours=1), "next": T0 + timedelta(hours=1)},
                      arrived_via={"old": "old", "side": "tip", "tip": "tip", "next": "next"})
    packs = [pack("logged", kind="diff_audit", detected=3, run=f"merge-x-{start}-0a1b2c3d"),
             pack("before-the-log", kind="diff_audit", detected=3, run=f"merge-x-{start}"),
             pack("older-than-dev", kind="diff_audit", detected=3, run=f"merge-x-{start - 86400}"),
             pack("by-hand", kind="diff_audit", detected=3, run="diff-x-20261201"),
             pack("scan", detected=3, run="nightly-1"),
             pack("no-mirror", kind="diff_audit", detected=3, run=f"merge-y-{start}", repo="y"),
             pack("not-synced", kind="diff_audit", detected=3, run=f"merge-x-{start}-4e5f6a7b")]
    got = tm.review_read_times(packs, {"x": h}, [
        {"run_id": f"merge-x-{start}-0a1b2c3d", "repo": "x", "after": "old"},
        {"run_id": f"merge-x-{start}-4e5f6a7b", "repo": "x", "after": "newer-than-the-mirror"}])
    assert got == {"logged": T0 - timedelta(hours=5), "before-the-log": T0 - timedelta(hours=1),
                   "older-than-dev": None, "by-hand": None}
    # "no-mirror" and "not-synced" are not answered for: the mirror can't say, and its tip is older than the code read


def _fixed_then_reviewed() -> list[tm.PackView]:
    return [pack("a", title="Timeout missing on outbound call", status="resolved", history=[("resolved", 10, PYTEST)]),
            pack("a2", title="Timeout missing on outbound call here", kind="diff_audit", detected=12, run="merge-x-1")]


def test_a_rereport_that_read_the_code_before_the_fix_is_not_a_return() -> None:
    """The review finished two hours after the fix; what decides is whether the code it read had the fix."""
    later = [scan("s2", 20)]
    before = tm.recurrence_metric(_fixed_then_reviewed(), later, read_at={"a2": T0 + timedelta(hours=9)})
    assert (before["observed"], before["regressed"], before["undated"], before["run_dated"]) == (1, 0, 0, 0)
    after = tm.recurrence_metric(_fixed_then_reviewed(), later, read_at={"a2": T0 + timedelta(hours=11)})
    assert (after["observed"], after["regressed"], after["undated"], after["run_dated"]) == (1, 1, 0, 0)


def test_an_undatable_rereport_is_reported_and_in_no_rate() -> None:
    packs = [*_fixed_then_reviewed(),
             pack("b", title="Token compared with ==", path="/m/x/b.py", status="resolved", history=[("resolved", 10, PYTEST)]),
             pack("b2", title="Secret equality check", path="/m/x/b.py", kind="diff_audit", detected=12, run="merge-x-1",
                  recurrence_of="b")]
    m = tm.recurrence_metric(packs, [scan("s2", 20)], read_at={"a2": None, "b2": None})
    assert (m["observed"], m["regressed"], m["undated"], m["rate"]) == (2, 0, 2, 0.0)
    # a mirror that couldn't be read answers for no pack: the returns stay in, dated by their run
    m = tm.recurrence_metric(packs, [scan("s2", 20)], read_at={})
    assert (m["regressed"], m["undated"], m["run_dated"]) == (2, 0, 2)


def test_an_undatable_rereport_closed_wontfix_still_disputes_the_later_scan() -> None:
    title = "Timeout missing on outbound call"
    packs = [pack("a", title=title, status="resolved", history=[("resolved", 10, PYTEST)]),
             pack("a2", title=title, kind="diff_audit", detected=12, run="diff-x-1", status="wontfix",
                  history=[("wontfix", 13, "false positive")])]
    m = tm.recurrence_metric(packs, [scan("s2", 20, [("app.py", title, 10)])], read_at={"a2": None})
    assert (m["observed"], m["regressed"], m["disputed"]) == (1, 0, 1)


def test_every_fix_in_the_recent_rate_has_had_the_same_week_to_fail() -> None:
    day, now = 24, T0 + timedelta(days=40)

    def fixed(name: str, on: float, back: float | None) -> list[tm.PackView]:
        path, title = f"/m/x/{name}.py", "Timeout missing on outbound call"
        out = [pack(name, title=title, path=path, status="resolved", history=[("resolved", on * day, PYTEST)])]
        if back is not None:
            out.append(pack(f"{name}2", title=title, path=path, detected=back * day, run="r9", recurrence_of=name))
        return out

    packs = [*fixed("held", 30, None), *fixed("failed", 30, 32), *fixed("failed-late", 27, 38),
             *fixed("too-new", 36, 37), *fixed("older", 15, 16)]
    m = tm.recurrence_metric(packs, [scan("s", 39 * day)], now=now)
    assert (m["observed"], m["regressed"]) == (5, 4)
    assert m["recent"] == {"days": 14, "settle_days": 7, "observed": 3, "regressed": 1, "rate": 0.3333}
    assert m["recent_30"] == {"days": 30, "settle_days": 7, "observed": 4, "regressed": 2, "rate": 0.5}


def test_marking_a_pack_resolved_again_does_not_hide_a_return() -> None:
    """The fix at hour 10 came back at 20; a second "resolved" at 30 is not a second fix. Reopened in between, it is."""
    title = "Timeout missing on outbound call"

    def back(*history) -> int:
        packs = [pack("a", title=title, status="resolved", history=list(history)),
                 pack("a2", title=title, detected=20, run="r9", recurrence_of="a")]
        return tm.recurrence_metric(packs, [scan("s", 40)])["regressed"]

    assert back(("resolved", 10, PYTEST), ("resolved", 30, PYTEST)) == 1
    assert back(("resolved", 10, PYTEST), ("open", 22, "came back"), ("resolved", 30, PYTEST)) == 0


def test_marking_an_untraced_pack_resolved_again_does_not_move_its_landing() -> None:
    """No commit names the pack, so its landing is the first change to its file after the fix, not after the re-mark."""
    title = "Timeout missing on outbound call"
    packs = [pack("a", title=title, status="resolved", history=[("resolved", 10, PYTEST), ("resolved", 30, "by hand")]),
             pack("a2", title=title, detected=20, run="r9", recurrence_of="a")]
    for later_change in ([], [(T0 + timedelta(hours=40), {"app.py"})]):
        changes = {"x": [(T0 + timedelta(hours=12), {"app.py"}), *later_change]}
        assert tm.fix_landings(packs, changes) == {"a": T0 + timedelta(hours=12)}
        got = tm.dev_landings(packs, {"x": tm.DevHistory()}, changes=changes)
        m = tm.recurrence_metric(packs, [scan("s", 50)], got.landed, untraced=got.untraced)
        assert (m["regressed"], m["unlanded"]) == (1, 0)


def test_a_fix_that_came_back_within_its_week_fails_whatever_better_evidence_follows() -> None:
    title, now = "Timeout missing on outbound call", T0 + timedelta(days=20)
    fix = pack("a", title=title, status="resolved", history=[("resolved", 240, PYTEST)])
    early = pack("early", title=f"{title} here", detected=240 + 72, run="r8")
    linked = pack("linked", title="Requests can hang", detected=240 + 220, run="r9", recurrence_of="a")
    dismissed = pack("early", title=f"{title} here", detected=240 + 72, run="r8", status="wontfix",
                     history=[("wontfix", 320, "false positive")])

    def recent(*later: tm.PackView) -> tuple[int, int]:
        m = tm.recurrence_metric([fix, *later], [scan("s", 479)], now=now)
        return m["recent"]["regressed"], m["recent"]["observed"]

    assert recent(early) == recent(early, linked) == (1, 1)
    back: dict = {}
    tm.recurrence_metric([fix, early, linked], [scan("s", 479, [("app.py", f"{title} here", 10)])], came_back=back, now=now)
    assert (back["a"]["later"], back["a"]["first_later"]) == ("linked", "early")
    assert recent(linked) == recent(dismissed, linked) == (0, 1)  # back after the week; a dismissed report shows nothing


def test_a_rereport_closed_wontfix_is_a_dispute_not_a_regression() -> None:
    """The scanner said it came back and whoever closed the re-report said it didn't: a disagreement."""
    fixed = [("resolved", 2, PYTEST)]
    closed = [("wontfix", 40, "already fixed on dev by 4d7cfb66")]
    packs = [
        pack("linked", title="Token compared with ==", status="resolved", history=fixed),
        pack("linked2", title="Secret compared using equality", detected=30, run="r2", status="wontfix",
             history=closed, recurrence_of="linked"),
        pack("by-title", title="Upload read into memory with no cap", path="/m/x/b.py", status="resolved", history=fixed),
        pack("by-title2", title="Upload read into memory with no size cap", path="/m/x/b.py", detected=30, run="r2",
             status="wontfix", history=closed),
        pack("open", title="Timeout missing on outbound call", path="/m/x/c.py", status="resolved", history=fixed),
        pack("open2", title="Timeout missing on outbound call here", path="/m/x/c.py", detected=30, run="r2"),
    ]
    # the nightly reports the wontfix pack's finding again: the same evidence, still dismissed
    later = scan("r3", 50, [("b.py", "Upload read into memory with no size cap", 10)])
    outcomes: dict[str, str] = {}
    m = tm.recurrence_metric(packs, [later], outcomes=outcomes)
    assert outcomes == {"linked": "disputed", "by-title": "disputed", "open": "regressed"}
    assert (m["observed"], m["regressed"], m["disputed"], m["disputed_rereports"]) == (3, 1, 2, 2)


def test_came_back_names_the_later_pack_that_matched() -> None:
    a = pack("a", title="Client-controlled base URL enables SSRF", status="resolved", history=[("resolved", 5, PYTEST)])
    b = pack("b", title="Pickle loaded unsafely", status="resolved", history=[("resolved", 5, PYTEST)])
    new = pack("n", title="Client-controlled base URL enables SSRF", detected=8, run="r9")
    linked = pack("m", title="Totally reworded", detected=8, run="r9", recurrence_of="b")
    back: dict = {}
    tm.recurrence_metric([a, b, new, linked], [scan("s2", 8, [])], came_back=back)
    assert {k: (v["source"], v["later"]) for k, v in back.items()} == {"a": ("pack", "n"), "b": ("link", "m")}


# ── landings by ancestry: stranded heads, PRs into other branches, reverts ──

def _repo_at(tmp_path: Path):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}

    def git(*a: str, hours: float = 0) -> str:
        stamp = at(hours)
        return subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True, text=True,
                              env={**env, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}).stdout.strip()

    def commit(msg: str, hours: float) -> str:
        (tmp_path / "app.py").write_text(msg)
        git("add", ".", hours=hours)
        git("commit", "-qm", msg, hours=hours)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "dev")
    commit("base", 0)
    return git, commit


def test_a_fix_lands_when_dev_first_holds_a_commit_that_names_it(tmp_path: Path) -> None:
    git, commit = _repo_at(tmp_path)
    git("checkout", "-qb", "fix/a")
    commit("fix a\n\nPack: pack-x-aaaaaaaaaa", 6)  # committed at 6, merged at 8: it landed at 8
    git("checkout", "-q", "dev")
    git("merge", "-q", "--no-ff", "-m", "Merge fix/a", "fix/a", hours=8)
    git("checkout", "-qb", "stranded")
    commit("fix b\n\nPack: pack-x-bbbbbbbbbb", 7)  # a branch that never merges into dev
    git("checkout", "-qb", "review-fix")
    pr_into_branch = commit("fix c (a PR merged into a feature branch)", 7)
    git("checkout", "-q", "dev")
    commit("unrelated change to the same file", 9)  # the old rule took this as d's landing
    git("checkout", "-qb", "fix/e")
    e = commit("fix e\n\nPack: pack-x-eeeeeeeeee", 10)
    git("checkout", "-q", "dev")
    merge_e = (git("merge", "-q", "--no-ff", "-m", "Merge fix/e", "fix/e", hours=11), git("rev-parse", "HEAD"))[1]
    commit(f"suite-rules: release as in v1\n\nReverts {merge_e[:7]} for this release.", 12)

    h = tm.dev_history(tmp_path)
    assert h is not None and h.arrival[e] == T0 + timedelta(hours=11)

    def resolved(pid: str) -> tm.PackView:
        return pack(pid, path="/m/x/app.py", status="resolved", history=[("resolved", 5, PYTEST)])

    packs = [resolved(f"pack-x-{c * 10}") for c in "abcde"]
    prs = [{"merged_at": at(7), "merge_sha": pr_into_branch, "commit_shas": [pr_into_branch],
            "pack_ids": ["pack-x-cccccccccc"]}]
    got = tm.dev_landings(packs, {"x": h}, prs, since=T0)
    assert got.landed == {"pack-x-aaaaaaaaaa": T0 + timedelta(hours=8), "pack-x-bbbbbbbbbb": None,
                          "pack-x-cccccccccc": None, "pack-x-eeeeeeeeee": T0 + timedelta(hours=11)}
    assert got.untraced == {"pack-x-dddddddddd"}  # nothing names it: its unrelated file change is no landing
    assert got.reverted == {"pack-x-eeeeeeeeee": T0 + timedelta(hours=12)}
    assert h.arrived_via[e] == merge_e and h.arrived_via[merge_e] == merge_e
    # with the file changes, the untraced pack is estimated by its file's next change, and stays untraced
    est = tm.dev_landings(packs, {"x": h}, prs, since=T0, changes={"x": tm.MirrorCommits(tmp_path).path_changes(at(0))})
    assert est.landed["pack-x-dddddddddd"] is not None and est.untraced == {"pack-x-dddddddddd"}


def test_a_merge_revert_does_not_take_unrelated_commits_stamped_the_same_second(tmp_path: Path) -> None:
    git, commit = _repo_at(tmp_path)
    git("checkout", "-qb", "feature")
    (tmp_path / "a.py").write_text("a")
    git("add", "a.py", hours=6)
    git("commit", "-qm", "fix a\n\nPack: pack-x-aaaaaaaaaa", hours=6)
    git("checkout", "-q", "dev")
    (tmp_path / "b.py").write_text("b")  # a different file, so the merge is clean
    git("add", "b.py", hours=8)
    git("commit", "-qm", "fix b\n\nPack: pack-x-bbbbbbbbbb", hours=8)  # same committer second as the merge
    merge = (git("merge", "-q", "--no-ff", "-m", "Merge feature", "feature", hours=8), git("rev-parse", "HEAD"))[1]
    commit(f"Revert \"Merge feature\"\n\nThis reverts commit {merge}.", 9)

    h = tm.dev_history(tmp_path)
    assert h is not None
    packs = [pack(f"pack-x-{c * 10}", path="/m/x/app.py", status="resolved", history=[("resolved", 5, PYTEST)])
             for c in "ab"]
    got = tm.dev_landings(packs, {"x": h}, since=T0)
    assert got.reverted == {"pack-x-aaaaaaaaaa": T0 + timedelta(hours=9)}
    assert h.arrived_via[merge] == merge


def test_reverting_a_nested_merge_does_not_take_the_outer_merge(tmp_path: Path) -> None:
    git, commit = _repo_at(tmp_path)
    git("checkout", "-qb", "feature-a")
    (tmp_path / "a.py").write_text("a")
    git("add", "a.py", hours=2)
    git("commit", "-qm", "fix a\n\nPack: pack-x-aaaaaaaaaa", hours=2)
    git("checkout", "-qb", "feature-b", "dev")
    (tmp_path / "b.py").write_text("b")
    git("add", "b.py", hours=3)
    git("commit", "-qm", "fix b\n\nPack: pack-x-bbbbbbbbbb", hours=3)
    git("checkout", "-q", "feature-a")
    nested = (git("merge", "-q", "--no-ff", "-m", "Merge feature-b", "feature-b", hours=4),
              git("rev-parse", "HEAD"))[1]
    git("checkout", "-q", "dev")
    outer = (git("merge", "-q", "--no-ff", "-m", "Merge feature-a", "feature-a", hours=8),
             git("rev-parse", "HEAD"))[1]
    commit(f"Revert \"Merge feature-b\"\n\nThis reverts commit {nested}.", 9)

    h = tm.dev_history(tmp_path)
    assert h is not None and h.arrived_via[nested] == outer
    packs = [pack(f"pack-x-{c * 10}", path="/m/x/app.py", status="resolved", history=[("resolved", 1, PYTEST)])
             for c in "ab"]
    got = tm.dev_landings(packs, {"x": h}, since=T0)
    assert got.reverted == {"pack-x-bbbbbbbbbb": T0 + timedelta(hours=9)}


def test_a_return_after_the_fix_was_reverted_is_reverted_not_regressed() -> None:
    issue = ("app.py", "Missing timeout on HTTP call", 10)
    p = pack("a", title="Missing timeout on HTTP call", status="resolved", history=[("resolved", 5, PYTEST)])
    landed, reverted = {"a": T0 + timedelta(hours=8)}, {"a": T0 + timedelta(hours=10)}
    r = tm.recurrence_metric([p], [scan("s3", 12, [issue])], landed, reverted=reverted)
    assert (r["observed"], r["regressed"], r["reverted"], r["rate"]) == (1, 0, 1, 0.0)
    r = tm.recurrence_metric([p], [scan("s3", 9, [issue])], landed, reverted=reverted)  # back before the revert
    assert (r["regressed"], r["reverted"]) == (1, 0)
    r = tm.recurrence_metric([p], [scan("s3", 12, [issue])], {}, untraced={"a"})
    assert (r["observed"], r["regressed"], r["untraced"]) == (0, 0, 1)
    # an estimated landing counts in rate, not in rate_traced
    r = tm.recurrence_metric([p], [scan("s3", 12, [issue])], landed, untraced={"a"})
    assert (r["observed"], r["regressed"], r["estimated"], r["rate"], r["rate_traced"]) == (1, 1, 1, 1.0, None)


def test_a_dropped_connection_is_retried_then_raised() -> None:
    tries = []

    def gql(_q: str, _v: dict) -> dict:
        tries.append(1)
        if len(tries) < 3:
            raise ConnectionResetError("remote end closed")
        return {"search": {"nodes": []}}

    assert tm._search_page(gql, "q", None, sleep=lambda _s: None) == {"nodes": []} and len(tries) == 3
    tries.clear()
    with pytest.raises(OSError):
        tm._search_page(lambda *_a: (_ for _ in ()).throw(OSError("down")), "q", None, sleep=lambda _s: None)


def test_unit_metric_keeps_the_latest_event_by_time_not_input_order() -> None:
    """pack-ai-code-auditor-f4e864306a: last_event overwrote in list order, so a stale resolution could
    mark a pack proven, or unproven, against its newest event. That list feeds ``unproven`` and the
    prior pack count."""
    proven = "validate_patch passed (repo=a, tool=pytest, evidence=repro)"
    waiver = "validate_patch passed (repo=a, tool=pytest, evidence=waiver)"

    def view(pid: str, history: list[dict]) -> tm.PackView:
        return tm.PackView(id=pid, kind="finding", repo="a", path="x.py", line=1, title=pid, status="resolved",
                           detected_at=None, run_id="r", severity="LOW", finding_class="ssrf", history=history)

    def resolutions(note_new: str, note_old: str) -> list[dict]:
        # History is not time order: the older resolution is last, as a store may also emit.
        return [{"status": "resolved", "note": note_new, "at": "2026-12-01T00:00:00+00:00"},
                {"status": "open", "note": "reopened", "at": "2026-11-15T00:00:00+00:00"},
                {"status": "resolved", "note": note_old, "at": "2026-11-01T00:00:00+00:00"}]

    newest_proven = view("p-proven", resolutions(proven, waiver))
    newest_waiver = view("p-waiver", resolutions(waiver, proven))
    packs = [newest_proven, newest_waiver]
    # Producer order (history) and a newest-first store order. Both leave the stale event last.
    from_history = tm.resolution_events(packs)
    by_pack: dict[str, list[dict]] = {}
    for e in from_history:
        by_pack.setdefault(e["pack_id"], []).append(e)
    store_order = [e for evs in by_pack.values()
                   for e in sorted(evs, key=lambda e: str(e.get("at") or ""), reverse=True)]
    row = {"url": "u", "repo": "a", "number": 1, "merged_at": "2026-11-02T00:00:00+00:00", "observed": True,
           "agent": "cursor", "attribution": "verified", "verified_packs": ["p-proven", "p-waiver"]}
    for events in (from_history, store_order):
        got = tm.unit_metric(packs, events, {}, [row])["cursor/LOW"]["prs"][0]
        assert got["unproven"] == ["p-waiver"], events

    lint = "validate_patch passed (repo=a, tool=lint_only, evidence=test_only)"
    packs = [newest_proven, view("p-lint", resolutions(lint, proven)), newest_waiver]
    scoped = {**row, "mature": True, "verified_packs": [p.id for p in packs]}
    [scope] = tm.scope_metric(packs, tm.resolution_events(packs), {}, [scoped]).values()
    assert (scope["packs"], scope["unproven"], scope["no_tests"]) == (3, 1, 1)  # the waiver; the lint-only run

    def prior_packs(one: tm.PackView, events: list[dict]) -> int:
        prior_row = {"url": "u2", "repo": "a", "number": 2, "merged_at": "2026-11-03T00:00:00+00:00",
                     "observed": True, "attribution": "before_record", "pack_ids": [one.id],
                     "claimed_agents": ["cursor"]}
        return tm.unit_metric([one], events, {}, [prior_row])["cursor/LOW"]["prior"]["packs"]

    assert prior_packs(newest_proven, [e for e in store_order if e["pack_id"] == "p-proven"]) == 1
    assert prior_packs(newest_waiver, [e for e in store_order if e["pack_id"] == "p-waiver"]) == 0


def test_pack_commit_metric_uses_earliest_fix_regardless_of_order() -> None:
    """pack-ai-code-auditor-0fa1f82da2: git log yields newest-first, so first fix must pick the earliest timestamp."""
    now = T0 + timedelta(days=30)
    newer = {"sha": "b" * 40, "date": (now - timedelta(days=2)).isoformat(),
             "message": "follow-up\n\nPack: pack-x-1111111111"}
    older = {"sha": "a" * 40, "date": (now - timedelta(days=20)).isoformat(),
             "message": "initial fix\n\nPack: pack-x-1111111111"}
    res = tm.pack_commit_metric({"r": [newer, older]}, lambda _r, _c: [], now=now, window_days=14)
    assert res["packs"] == 1 and res["mature"] == 1
    cross = tm.pack_commit_metric({"r2": [newer], "r1": [older]}, lambda _r, _c: [], now=now, window_days=14)
    assert cross["packs"] == 1 and cross["mature"] == 1


def test_a_reverted_revert_does_not_count_its_pack_as_reverted() -> None:
    """The fix is older than the commits read, so only the revert that repeats its trailer names the pack."""
    now = T0 + timedelta(days=30)

    def commit(sha: str, days: int, message: str) -> dict:
        return {"sha": sha * 40, "date": (now - timedelta(days=days)).isoformat(), "message": message}

    pack = "pack-x-1111111111"
    revert = commit("b", 5, f'Revert "fix"\n\nThis reverts commit {"a" * 40}.\n\nPack: {pack}')
    back = commit("c", 4, f'Revert "Revert \\"fix\\""\n\nThis reverts commit {"b" * 40}.')
    fix = commit("a", 6, f"fix\n\nPack: {pack}")
    assert tm.pack_commit_metric({"r": [back, revert, fix]}, lambda _r, _c: [], now=now)["reverted_packs"] == []
    [got] = tm.pack_commit_metric({"r": [revert, fix]}, lambda _r, _c: [], now=now)["reverted_packs"]
    assert (got["pack"], got["revert"]) == (pack, "b" * 40)  # a plain revert still counts
