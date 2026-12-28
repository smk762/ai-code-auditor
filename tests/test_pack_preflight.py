"""The pack loop's pre-flight (auditor/pack_preflight.py): a pick whose finding can't hold on dev any more is skipped
without a session; anything the mirror can't prove runs as before."""
from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import yaml

from auditor import pack_feedback, pack_loop, pack_preflight
from auditor.trust_metrics import PRS_CACHE_NAME

SEEN = "2026-12-02T00:00:00+00:00"
OLD = ["def handler(req):", "    key = req.headers['x-api-key']", "    return forward(req, key)", ""]
SNIPPET = "\n".join(f"{i:>4}| {t}" for i, t in enumerate(OLD, start=10))


def _git(cwd: Path, *args: str, at: str = "2026-12-01T00:00:00+00:00") -> None:
    env = {**os.environ, "GIT_AUTHOR_DATE": at, "GIT_COMMITTER_DATE": at, "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


def _mirror(tmp_path: Path, *, after: dict[str, str | None], at: str = "2026-12-03T00:00:00+00:00") -> Path:
    """A repo with app.py holding the cited code before the finding was seen, then *after* (path -> new text, or
    None to delete it) committed at *at*."""
    m = tmp_path / "mirror" / "r"
    m.mkdir(parents=True)
    _git(m, "init", "-q", "-b", "dev")
    (m / "app.py").write_text("\n".join(OLD) + "\n")
    _git(m, "add", "-A")
    _git(m, "commit", "-q", "-m", "first")
    for path, text in after.items():
        if text is None:
            (m / path).unlink()
        else:
            (m / path).write_text(text)
    _git(m, "add", "-A")
    _git(m, "commit", "-q", "--allow-empty", "-m", "later", at=at)
    return m


def _pack(out: Path, pid: str, *, status: str = "open", path: str = "app.py", kind: str = "nightly",
          seen: str = SEEN) -> None:
    d = out / "agent_packs"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{pid}.yaml").write_text(yaml.safe_dump({
        "work_item_id": pid, "kind": kind, "status": status, "repo": {"name": "r"},
        "narrative": {"title": "client key forwarded"},
        "location": {"file_path": f"/home/x/mirrors/r/{path}", "line": 11, "code_snippet": SNIPPET},
        "provenance": {"detected_at": seen}}))


def _check(out: Path, mirror: Path, pid: str, status: str = "open") -> str:
    return pack_preflight.Preflight(out, mirror_dirs={"r": mirror})(pid, status)


def test_cited_code_gone_since_the_finding_is_skipped(tmp_path):
    out = tmp_path / "out"
    m = _mirror(tmp_path, after={"app.py": "def handler(req):\n    return forward(req, KEY)\n"})
    _pack(out, "p")
    assert _check(out, m, "p").startswith("code_gone: the cited lines around L11 of app.py")


def test_file_deleted_since_the_finding_is_skipped(tmp_path):
    out = tmp_path / "out"
    m = _mirror(tmp_path, after={"app.py": None, "other.py": "x = 1\n"})
    _pack(out, "p")
    assert _check(out, m, "p").startswith("file_gone: app.py")


def test_what_the_mirror_cant_prove_runs(tmp_path):
    out = tmp_path / "out"
    moved = "import os\n\n\n" + "\n".join(OLD) + "\n"
    m = _mirror(tmp_path, after={"app.py": moved})
    _pack(out, "moved")
    assert _check(out, m, "moved") == ""  # the cited lines moved, still there

    gone = _mirror(tmp_path / "b", after={"app.py": "def handler(req):\n    return None\n"})
    _pack(out, "unverified", status="unverified")  # a fix in hand may be what changed it
    _pack(out, "changed-before", seen="2026-12-04T00:00:00+00:00")  # the finding was seen on the new code
    _pack(out, "ask", kind="ask")  # filed by a person: only a deleted file counts
    _pack(out, "elsewhere", path="new.py")  # a file the mirror never had: it lags dev, not a deletion
    _pack(out, "fixed-by-pr")  # a merged PR names it: the session proves the fix
    (out / PRS_CACHE_NAME).write_text(json.dumps({"prs": [{"pack_ids": ["fixed-by-pr"], "merge_sha": "abc",
                                                           "merged_at": "2026-12-03T00:00:00Z"}]}))
    for pid, status in [("unverified", "unverified"), ("changed-before", "open"), ("ask", "open"),
                        ("elsewhere", "open"), ("fixed-by-pr", "open")]:
        assert _check(out, gone, pid, status) == "", pid
    assert pack_preflight.Preflight(out, mirror_dirs={})("fixed-by-pr", "open") == ""  # no mirror
    assert pack_preflight.Preflight(out, mirror_dirs={"r": gone})("no-such-pack", "open") == ""


def test_a_check_that_fails_runs_the_session(tmp_path, monkeypatch, caplog):
    out = tmp_path / "out"
    pf = pack_preflight.Preflight(out, mirror_dirs={})
    asked: list[tuple] = []

    def boom(*args, **kwargs):
        asked.append((args, kwargs))
        raise RuntimeError("git exploded")
    monkeypatch.setattr(pf, "why_skip", boom)
    with caplog.at_level("ERROR", logger="auditor.pack_preflight"):
        assert pf("p", "open") == ""
    # the empty reason came from the injected failure, not from a check that was never asked or that skipped early
    assert asked == [(("p", "open"), {})], "why_skip was not the check that ran"
    ran = [r for r in caplog.records if r.levelname == "ERROR" and "pre-flight failed for p" in r.getMessage()]
    assert ran and "running the session" in ran[0].getMessage()  # the session it says runs is the observable effect
    assert ran[0].exc_info and str(ran[0].exc_info[1]) == "git exploded"  # the failure logged is the one injected


def test_a_pre_flight_that_raises_runs_the_session_through_the_loop(tmp_path, monkeypatch, caplog):
    """Seeded: the pre-flight itself blows up for both picks. The loop still runs their sessions, pays for them and
    logs no skip: the injected failure is why_skip's, and the session hook is what ran (pack_loop.run line 3374)."""
    out = tmp_path / "out"
    m = _mirror(tmp_path, after={"app.py": "def handler(req):\n    return forward(req, KEY)\n"})
    ids = ("p0", "p1")
    for pid in ids:
        _pack(out, pid)
    entries = [{"id": pid, "repo": "r", "kind": "nightly", "status": "open", "severity": "MEDIUM",
                "score": 1 - i / 10, "file_path": "/home/x/mirrors/r/pkg/m.py"} for i, pid in enumerate(ids)]
    (out / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": entries}))
    co = tmp_path / "co"
    (co / "pkg").mkdir(parents=True)
    (co / "pyproject.toml").write_text("")
    worked: list[str] = []

    def worker(pick, **_kw):
        worked.append(pick.id)
        return pack_loop.Outcome(pick=pick, started_at=datetime.now(UTC).isoformat(), cost_usd=1.0,
                                 status_after="resolved")

    pf = pack_preflight.Preflight(out, mirror_dirs={"r": m})
    asked: list[str] = []

    def boom(pack_id, *_a, **_kw):
        asked.append(pack_id)
        raise RuntimeError("git exploded")
    monkeypatch.setattr(pf, "why_skip", boom)
    orig = pack_loop.checkouts
    pack_loop.checkouts = lambda: {"r": co}
    try:
        with caplog.at_level("ERROR", logger="auditor.pack_preflight"):
            rep = pack_loop.run(out, api=pack_loop.Api("http://x", "t"), binary="claude", limit=2, budget_usd=100,
                                per_pack_usd=5, ci=lambda *_a, **_k: [], worker=worker, holds=pf,
                                month_left=lambda: 100.0)
    finally:
        pack_loop.checkouts = orig
    assert worked == ["p0", "p1"]  # the session hook ran for both: the failing check skipped nothing
    assert rep.preflight == [] and rep.spent == 2.0
    assert set(asked) == set(ids)
    failed = [r for r in caplog.records if r.levelname == "ERROR" and "pre-flight failed for" in r.getMessage()]
    assert failed and all("running the session" in r.getMessage() for r in failed)


def test_the_loop_skips_a_pick_that_fails_pre_flight_without_a_session(tmp_path):
    """Seeded: p1's cited code is gone from dev since the finding. It gets no session, costs nothing, isn't counted
    toward the limit or the misses, is in the run log and report with its reason, and the pack gets feedback once."""
    out = tmp_path / "out"
    m = _mirror(tmp_path, after={"app.py": "def handler(req):\n    return forward(req, KEY)\n"})
    for pid in ("p0", "p1", "p2"):
        _pack(out, pid)
    entries = [{"id": f"p{i}", "repo": "r", "kind": "nightly", "status": "open", "severity": "MEDIUM",
                "score": 1 - i / 10, "file_path": "/home/x/mirrors/r/pkg/m.py"} for i in range(3)]
    (out / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": entries}))
    co = tmp_path / "co"
    (co / "pkg").mkdir(parents=True)
    (co / "pyproject.toml").write_text("")
    worked: list[str] = []

    def worker(pick, **_kw):
        worked.append(pick.id)
        return pack_loop.Outcome(pick=pick, started_at=datetime.now(UTC).isoformat(), cost_usd=1.0,
                                 status_after="resolved")

    preflight = pack_preflight.Preflight(out, mirror_dirs={"r": m})

    def holds(pid: str, status: str) -> str:  # p0 and p2: the code holds
        return preflight(pid, status) if pid == "p1" else ""

    orig = pack_loop.checkouts
    pack_loop.checkouts = lambda: {"r": co}
    try:
        for _ in range(2):  # a second night: the skip repeats, the feedback doesn't
            worked.clear()
            rep = pack_loop.run(out, api=pack_loop.Api("http://x", "t"), binary="claude", limit=2, budget_usd=100,
                                per_pack_usd=5, ci=lambda *_a, **_k: [], worker=worker, holds=holds,
                                month_left=lambda: 100.0)
            assert worked == ["p0", "p2"] and rep.stopped == "no packs left to try"
            assert [o.pick.id for o in rep.preflight] == ["p1"] and rep.spent == 2.0
    finally:
        pack_loop.checkouts = orig
    lines = [json.loads(x) for f in sorted((out / "pack_loop").glob("*.jsonl")) for x in f.read_text().splitlines()]
    skipped = [x for x in lines if x["preflight"]]
    assert len(skipped) == 2 and all(x["pick"]["id"] == "p1" and x["cost_usd"] == 0 for x in skipped)
    assert skipped[0]["preflight"].startswith("code_gone")
    latest = json.loads((out / "pack_loop" / "LATEST.json").read_text())
    assert [o["pick"]["id"] for o in latest["preflight"]] == ["p1"]
    fb = pack_feedback.for_pack(out, "p1")
    assert len(fb) == 1 and fb[0]["category"] == "other" and "code_gone" in fb[0]["message"]
    assert yaml.safe_load((out / "agent_packs" / "p1.yaml").read_text())["status"] == "open"  # never closed here
    days = pack_loop.status(out)["days"]
    assert sum(d["preflight_skipped"] for d in days) == 2
    assert all(d["by_billing"].get("api", {}).get("attempts", 0) == 4 for d in days if d["sessions"])
    assert "Pre-flight skipped 1" in pack_loop.render(rep)


RULE = "python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query"


def _rule_pack(out: Path, pid: str, *, source: str = "semgrep", kind: str = "diff_audit", title: str = RULE,
               description: str = "", finding_id: str | None = None) -> None:
    d = out / "agent_packs"
    d.mkdir(parents=True, exist_ok=True)
    fid = f"{source}:{RULE}:/tmp/x/r/app.py:11" if finding_id is None else finding_id
    (d / f"{pid}.yaml").write_text(yaml.safe_dump({
        "work_item_id": pid, "kind": kind, "status": "open", "repo": {"name": "r"},
        "narrative": {"title": title, "description": description},
        "location": {"file_path": "/home/x/mirrors/r/app.py", "line": 11, "code_snippet": SNIPPET},
        "provenance": {"source": source, "finding_id": fid, "detected_at": SEEN}}))


def test_a_pack_from_an_excluded_semgrep_rule_is_skipped(tmp_path):
    """Seeded: a semgrep pack whose rule is now excluded is skipped, with no mirror needed, whatever its kind."""
    out = tmp_path / "out"
    _rule_pack(out, "diff")
    _rule_pack(out, "nightly", kind="nightly")
    _rule_pack(out, "old", finding_id="")  # recorded before finding ids: the semgrep title is the rule id
    pf = pack_preflight.Preflight(out, mirror_dirs={}, excluded_rules=frozenset({RULE}))
    for pid in ("diff", "nightly", "old"):
        assert pf(pid, "open").startswith(f"rule_excluded: semgrep rule {RULE}"), pid
    assert pf("diff", "unverified") == ""  # a fix in hand: never skipped
    assert pack_preflight.Preflight(out, mirror_dirs={}, excluded_rules=frozenset())("diff", "open") == ""


def test_a_rule_id_only_quoted_or_a_persons_pack_still_runs(tmp_path):
    out = tmp_path / "out"
    # an LLM finding about the exclusion, quoting the rule id in its title and prose
    _rule_pack(out, "about", source="llm", finding_id="llm:abc", title=f"Excluding {RULE} hides real SQL injection",
               description=f"config/semgrep_exclude.yaml now drops {RULE} repo-wide")
    _rule_pack(out, "other-rule", finding_id="semgrep:python.lang.security.audit.formatted-sql-query:/x/app.py:3",
               title="python.lang.security.audit.formatted-sql-query", description=f"like {RULE}")
    _rule_pack(out, "asked", kind="ask")  # filed by a person: they asked for it
    pf = pack_preflight.Preflight(out, mirror_dirs={}, excluded_rules=frozenset({RULE}))
    for pid in ("about", "other-rule", "asked"):
        assert pf(pid, "open") == "", pid


def test_an_injected_exclude_list_is_what_the_check_reads(tmp_path, monkeypatch):
    # The list is replaced with a fake RULE, so this proves the check reads semgrep_excludes through the module
    # attribute (dropped_rules -> semgrep_exclude_reasons -> semgrep_excludes); it says nothing about the real file.
    from auditor import static_tools

    monkeypatch.setattr(static_tools, "semgrep_excludes", lambda path=None: ([RULE], []))
    out = tmp_path / "out"
    _rule_pack(out, "p")
    why = pack_preflight.Preflight(out, mirror_dirs={})("p", "open")
    assert why.startswith("rule_excluded")
    pack_preflight.feed_back(out, "p", why)
    pack_preflight.feed_back(out, "p", why)
    fb = pack_feedback.for_pack(out, "p")
    assert len(fb) == 1 and fb[0]["category"] == "other" and "Only pack GC closes packs" in fb[0]["message"]
    assert yaml.safe_load((out / "agent_packs" / "p.yaml").read_text())["status"] == "open"


def test_the_real_exclude_list_is_what_the_check_reads(tmp_path, monkeypatch):
    # No patch: the rule comes from config/semgrep_exclude.yaml as the scans read it, so a change to that file
    # (or to how Preflight reads it) moves this test with it.
    from auditor import static_tools

    monkeypatch.delenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", raising=False)  # it replaces the file's rules
    rules, _ = static_tools.semgrep_excludes()
    assert rules, "config/semgrep_exclude.yaml excludes no semgrep rule, so there is nothing to check against"
    real = rules[0]
    assert f"--exclude-rule={real}" in static_tools.semgrep_command("semgrep", [])  # what the scans leave out
    out = tmp_path / "out"
    _rule_pack(out, "p", title=real, finding_id=f"semgrep:{real}:/tmp/x/r/app.py:11")
    why = pack_preflight.Preflight(out, mirror_dirs={})("p", "open")
    assert why.startswith(f"rule_excluded: semgrep rule {real} is in config/semgrep_exclude.yaml"), why
    kept = "tests.never-excluded-rule"  # made up, so excluding a real rule later can't make this the excluded one
    _rule_pack(out, "other", title=kept, finding_id=f"semgrep:{kept}:/tmp/x/r/app.py:11")
    assert pack_preflight.Preflight(out, mirror_dirs={})("other", "open") == ""


def test_a_pack_from_a_bandit_test_left_out_is_skipped(tmp_path):
    out = tmp_path / "out"
    _rule_pack(out, "b608", source="bandit", title="hardcoded_sql_expressions",
               finding_id="bandit:B608:/tmp/x/r/app.py:11")
    _rule_pack(out, "b602", source="bandit", title="subprocess_popen_with_shell_equals_true",
               finding_id="bandit:B602:/tmp/x/r/app.py:11")
    pf = pack_preflight.Preflight(out, mirror_dirs={}, excluded_rules=frozenset({"B608"}))
    assert pf("b608", "open").startswith("rule_excluded: bandit test B608 is left out")
    assert pf("b602", "open") == ""
