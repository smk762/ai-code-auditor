"""scripts/pr_review_pilot.py: the parts that decide what counts as a catch (no model, no network)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import pr_review_pilot as pilot


def test_a_pack_pr_is_not_a_feature_pr():
    assert pilot.is_feature_pr("Fix the thing\n\nCloses #1")
    assert pilot.is_feature_pr(None)
    assert not pilot.is_feature_pr("Fix\n\nPack: pack-ai-code-auditor-abc\nAgent: claude")
    assert not pilot.is_feature_pr("## Audit packs\n- pack-x")
    # A prose mention of "Audit packs" is not a section and still counts as a feature PR;
    # only an ATX heading line classifies the PR as produced by an audit pack.
    assert pilot.is_feature_pr("Change how Audit packs are selected\n\nCloses #1")
    assert not pilot.is_feature_pr("### Audit packs\nPack: pack-ai-code-auditor-abc")


def test_added_lines_are_numbered_in_the_new_file():
    diff = ("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -3,0 +4,2 @@\n+x\n+y\n"
            "@@ -10 +12 @@\n-old\n+new\n"
            "diff --git a/gone.py b/gone.py\n--- a/gone.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-a\n-b\n")
    assert pilot.added_lines(diff) == {"a.py": {4, 5, 12}}


def test_a_pure_deletion_hunk_adds_no_line():
    diff = "--- a/a.py\n+++ b/a.py\n@@ -5,2 +4,0 @@\n-a\n-b\n"
    assert pilot.added_lines(diff) == {"a.py": set()}


def test_an_added_line_starting_with_plus_plus_is_not_a_file_header():
    # git diff writes an added line as "+" plus its text, so content that starts
    # with "++ " is a "+++ " line. That must not drop later hunks (no "b/") or
    # credit them to a bogus path ("++ b/..."), including when the previous body
    # line looks like a "--- " header.
    dropped = ("--- a/a.py\n+++ b/a.py\n@@ -0,0 +1,1 @@\n+++ not a header\n"
               "@@ -3,0 +4,1 @@\n+kept\n")
    assert pilot.added_lines(dropped) == {"a.py": {1, 4}}
    stolen = ("--- a/a.py\n+++ b/a.py\n@@ -0,0 +1,1 @@\n+++ b/evil.py\n"
              "@@ -3,0 +4,1 @@\n+kept\n")
    assert pilot.added_lines(stolen) == {"a.py": {1, 4}}
    paired = ("--- a/a.py\n+++ b/a.py\n@@ -1,1 +1,1 @@\n--- a/old.py\n"
              "+++ b/evil.py\n@@ -8,0 +8,1 @@\n+kept\n"
              "--- a/b.py\n+++ b/b.py\n@@ -0,0 +1,1 @@\n+ok\n")
    assert pilot.added_lines(paired) == {"a.py": {1, 8}, "b.py": {1}}
    stray = ("--- a/a.py\n+++ b/a.py\n@@ -0,0 +1,1 @@\n+only\n"
             "+++ b/evil.py\n@@ -3,0 +4,1 @@\n+kept\n")
    assert pilot.added_lines(stray) == {"a.py": {1, 4}}


def test_quoted_diff_paths_keep_their_added_lines():
    # git C-quotes names with non-ASCII bytes (core.quotePath). The header is
    # +++ "b/caf\303\251.py", which used to miss the "+++ b/" prefix and drop every hunk.
    diff = '--- "a/caf\\303\\251.py"\n+++ "b/caf\\303\\251.py"\n@@ -0,0 +1,1 @@\n+kept\n'
    assert pilot.added_lines(diff) == {"café.py": {1}}


def test_git_unquote_control_escapes():
    assert pilot._git_unquote('"\\a\\b\\f\\v.py"') == "\x07\x08\x0c\x0b.py"
    assert pilot._git_unquote('"n\\n.py"') == "n\n.py"


def test_pack_paths_are_made_repo_relative():
    assert pilot.rel_path("/home/x/mirrors/ai-code-auditor/auditor/a.py", "/home/x/mirrors/ai-code-auditor") == "auditor/a.py"
    assert pilot.rel_path("/tmp/export-1/ai-code-auditor/auditor/a.py") == "auditor/a.py"


def test_the_oracle_takes_only_added_lines_inside_the_window():
    pr = {"mergedAt": "2026-12-01T00:00:00Z"}
    added = {"a.py": {10}}
    packs = [
        {"file": "a.py", "line": 10, "detected_at": "2026-12-01T01:00:00+00:00"},  # hit
        {"file": "a.py", "line": 11, "detected_at": "2026-12-01T01:00:00+00:00"},  # not an added line
        {"file": "a.py", "line": 10, "detected_at": "2026-11-30T23:00:00+00:00"},  # before the merge
        {"file": "a.py", "line": 10, "detected_at": "2026-12-04T00:00:00+00:00"},  # after the window
    ]
    assert pilot.oracle_for(pr, added, packs, 48) == [packs[0]]


def test_choose_takes_half_seeded_and_fills_from_the_rest():
    prs = [{"number": i, "oracle": [1] if i < 3 else []} for i in range(10)]
    got = pilot.choose(prs, 8, seed=1)
    assert len(got) == 8 and sum(bool(p["oracle"]) for p in got) == 3
    assert got == pilot.choose(prs, 8, seed=1)


def test_findings_come_from_the_last_json_array():
    text = "x\n```json\n[{\"file\": \"a\"}]\n```\nthen\n```json\n[{\"file\": \"b\", \"line\": 3}, 5]\n```"
    assert pilot.parse_findings(text) == [{"file": "b", "line": 3}]
    assert pilot.parse_findings("no block") is None
    assert pilot.parse_findings("```json\n[]\n```") == []


def test_a_match_is_same_file_within_the_tolerance():
    o = {"file": "auditor/a.py", "line": 100}
    assert pilot.matches({"file": "./auditor/a.py", "line": 104}, o)
    assert not pilot.matches({"file": "auditor/a.py", "line": 106}, o)
    assert not pilot.matches({"file": "auditor/b.py", "line": 100}, o)
    assert not pilot.matches({"file": "auditor/a.py", "line": "n/a"}, o)


def test_an_infinite_line_is_not_a_match():
    # json.loads accepts Infinity, so a session's finding can carry float("inf"). int() raises
    # OverflowError for it, which used to escape matches() and crash the matching pass.
    findings = pilot.parse_findings('```json\n[{"file": "auditor/a.py", "line": Infinity}]\n```')
    assert findings == [{"file": "auditor/a.py", "line": float("inf")}]
    assert not pilot.matches(findings[0], {"file": "auditor/a.py", "line": 100})
    assert pilot.assign_catches(findings, [{"file": "auditor/a.py", "line": 100}]) == [False]


def test_a_missing_line_does_not_match_an_oracle_near_the_file_start():
    oracle = {"file": "a.py", "line": 2}
    assert not pilot.matches({"file": "a.py"}, oracle)
    assert not pilot.matches({"file": "a.py", "line": None}, oracle)


def test_a_dot_prefixed_path_matches_its_oracle_entry():
    # lstrip("./") strips every leading '.' and '/', so ".github/..." became "github/..." and never matched.
    o = {"file": ".github/workflows/ci.yml", "line": 10}
    assert pilot.matches({"file": ".github/workflows/ci.yml", "line": 10}, o)
    assert pilot.matches({"file": "./.github/workflows/ci.yml", "line": 10}, o)
    dotfile = {"file": ".env.example", "line": 3}
    assert pilot.matches({"file": ".env.example", "line": 3}, dotfile)


def test_a_wontfix_pack_is_not_in_the_oracle():
    pr = {"mergedAt": "2026-12-01T00:00:00Z"}
    hit = {"file": "a.py", "line": 10, "detected_at": "2026-12-01T01:00:00+00:00"}
    assert pilot.oracle_for(pr, {"a.py": {10}}, [{**hit, "status": "wontfix"}], 48) == []
    assert pilot.oracle_for(pr, {"a.py": {10}}, [{**hit, "status": "obsolete"}], 48) == [{**hit, "status": "obsolete"}]


def test_a_static_scanner_pack_is_not_in_the_oracle():
    pr = {"mergedAt": "2026-12-01T00:00:00Z"}
    hit = {"file": "a.py", "line": 10, "detected_at": "2026-12-01T01:00:00+00:00", "status": "open"}
    assert pilot.oracle_for(pr, {"a.py": {10}}, [{**hit, "source": "semgrep"}], 48) == []
    assert pilot.oracle_for(pr, {"a.py": {10}}, [{**hit, "source": "llm"}], 48) == [{**hit, "source": "llm"}]


def _git(cwd: Path, *args: str) -> str:
    import subprocess
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def test_run_reviews_squash_merged_prs_and_skips_those_without_a_head(tmp_path, monkeypatch, capsys):
    import argparse
    import json

    from auditor import pack_loop

    mirror = tmp_path / "mirror"
    mirror.mkdir()
    _git(mirror, "init", "-q", "-b", "dev")
    (mirror / "a").write_text("1\n")
    _git(mirror, "add", "a")
    _git(mirror, "commit", "-q", "-m", "base")
    _git(mirror, "checkout", "-q", "-b", "feat")
    (mirror / "a").write_text("2\n")
    _git(mirror, "commit", "-q", "-am", "feat")
    head = _git(mirror, "rev-parse", "HEAD")
    _git(mirror, "checkout", "-q", "dev")
    _git(mirror, "merge", "-q", "--squash", "feat")
    _git(mirror, "commit", "-q", "-m", "squash")
    squash = _git(mirror, "rev-parse", "HEAD")
    out = tmp_path / "out"
    out.mkdir()
    pr = {"title": "t", "mergedAt": "2026-12-01T00:00:00Z", "merge": squash, "additions": 1, "oracle": []}
    plan = [{**pr, "number": 1}, {**pr, "number": 2, "head": head}]
    (out / "plan.json").write_text(json.dumps({"prs": plan}))
    reviewed = []
    monkeypatch.setattr(pack_loop, "run_session",
                        lambda binary, prompt, cwd, **kw: reviewed.append(_git(cwd, "rev-parse", "HEAD")) or {})
    monkeypatch.setattr(pack_loop, "session_tokens", lambda res: 0)
    args = argparse.Namespace(out=str(out), level="high", limit=0, model="m", billing="plan", cap=1.0,
                              dry_run=False, mirror=str(mirror), binary="claude", timeout_s=1)
    # A squash merge has one parent: PR 1 (no head recorded) is skipped, not fatal; PR 2 reviews its head.
    assert pilot.cmd_run(args) == 0
    assert reviewed == [head]
    text = capsys.readouterr().out
    assert "not in the mirror" not in text
    assert "in the clone" in text
    rows = [json.loads(line) for line in (out / "results-high.jsonl").read_text().splitlines()]
    skipped = [row for row in rows if row["number"] == 1]
    assert len(skipped) == 1 and skipped[0]["skipped"] is True
    assert "mirror" not in skipped[0]["reason"] and "clone" in skipped[0]["reason"]


def test_run_gives_each_review_a_tree_without_the_last_ones_files(tmp_path, monkeypatch):
    import argparse
    import json

    from auditor import pack_loop

    mirror = tmp_path / "mirror"
    mirror.mkdir()
    _git(mirror, "init", "-q", "-b", "dev")
    (mirror / ".gitignore").write_text("*.log\n")
    _git(mirror, "add", ".gitignore")
    _git(mirror, "commit", "-q", "-m", "base")
    head = _git(mirror, "rev-parse", "HEAD")
    out = tmp_path / "out"
    out.mkdir()
    pr = {"title": "t", "mergedAt": "2026-12-01T00:00:00Z", "merge": head, "head": head, "additions": 1, "oracle": []}
    (out / "plan.json").write_text(json.dumps({"prs": [{**pr, "number": 1}, {**pr, "number": 2}]}))
    seen = []

    def review(binary, prompt, cwd, **kw):
        seen.append(sorted(p.name for p in Path(cwd).iterdir() if p.name != ".git"))
        (Path(cwd) / "notes.md").write_text("findings\n")
        (Path(cwd) / "run.log").write_text("output\n")
        return {}

    monkeypatch.setattr(pack_loop, "run_session", review)
    monkeypatch.setattr(pack_loop, "session_tokens", lambda res: 0)
    args = argparse.Namespace(out=str(out), level="high", limit=0, model="m", billing="plan", cap=1.0,
                              dry_run=False, mirror=str(mirror), binary="claude", timeout_s=1)
    assert pilot.cmd_run(args) == 0
    assert seen == [[".gitignore"], [".gitignore"]]


def test_run_fetches_a_recorded_head_the_clone_lacks_and_records_skips(tmp_path, monkeypatch, capsys):
    """A squash-merged head is not in the mirror clone. Fetch ``refs/pull/<n>/head`` when it is that head;
    a pull ref that is missing or points elsewhere is a recorded skip, not a review of the wrong commit."""
    import argparse
    import json
    import subprocess

    from auditor import pack_loop

    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "dev")
    (work / "a").write_text("1\n")
    _git(work, "add", "a")
    _git(work, "commit", "-q", "-m", "base")
    base = _git(work, "rev-parse", "HEAD")
    _git(work, "checkout", "-q", "-b", "feat")
    (work / "a").write_text("2\n")
    _git(work, "commit", "-q", "-am", "feat")
    head = _git(work, "rev-parse", "HEAD")
    remote = tmp_path / "remote.git"
    _git(work, "clone", "-q", "--bare", str(work), str(remote))
    _git(remote, "update-ref", "refs/pull/2/head", head)
    _git(remote, "update-ref", "refs/pull/3/head", base)
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    _git(mirror, "init", "-q", "-b", "dev")
    (mirror / "a").write_text("1\n")
    _git(mirror, "add", "a")
    _git(mirror, "commit", "-q", "-m", "base")
    (mirror / "a").write_text("2\n")
    _git(mirror, "commit", "-q", "-am", "squash")
    squash = _git(mirror, "rev-parse", "HEAD")
    assert subprocess.run(["git", "cat-file", "-e", head], cwd=mirror, capture_output=True).returncode != 0
    out = tmp_path / "out"
    out.mkdir()
    pr = {"title": "t", "mergedAt": "2026-12-01T00:00:00Z", "merge": squash, "additions": 1, "oracle": []}
    missing = "a" * 40
    other = "b" * 40
    plan = [{**pr, "number": 1, "head": missing}, {**pr, "number": 2, "head": head},
            {**pr, "number": 3, "head": other}]
    (out / "plan.json").write_text(json.dumps({"prs": plan}))
    reviewed = []
    monkeypatch.setattr(pilot, "_clone_origin_url", lambda: str(remote))
    monkeypatch.setattr(pack_loop, "run_session",
                        lambda binary, prompt, cwd, **kw: reviewed.append(_git(cwd, "rev-parse", "HEAD")) or {})
    monkeypatch.setattr(pack_loop, "session_tokens", lambda res: 0)
    args = argparse.Namespace(out=str(out), level="high", limit=0, model="m", billing="plan", cap=1.0,
                              dry_run=False, mirror=str(mirror), binary="claude", timeout_s=1)
    assert pilot.cmd_run(args) == 0
    assert reviewed == [head]
    text = capsys.readouterr().out
    assert "not in the mirror" not in text
    rows = {row["number"]: row for row in
            (json.loads(line) for line in (out / "results-high.jsonl").read_text().splitlines())}
    assert rows[1]["skipped"] is True and "could not be fetched" in rows[1]["reason"]
    assert "clone" in rows[1]["reason"] and "mirror" not in rows[1]["reason"]
    assert rows[2].get("skipped") is not True and rows[2]["findings"] is None
    assert rows[3]["skipped"] is True and "does not match" in rows[3]["reason"]
    assert "mirror" not in rows[3]["reason"] and base not in reviewed


def test_score_counts_a_recorded_skip_apart_from_errors(tmp_path, capsys):
    import argparse
    import json

    out = tmp_path / "out"
    out.mkdir()
    (out / "plan.json").write_text(json.dumps({"prs": [{"number": 1, "oracle": []}, {"number": 2, "oracle": []}]}))
    rows = [
        {"number": 1, "skipped": True, "reason": "recorded head is not in the clone", "is_error": False,
         "findings": None, "cost_usd": None},
        {"number": 2, "is_error": False, "findings": [], "cost_usd": 0.1},
    ]
    (out / "results-high.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    args = argparse.Namespace(out=str(out), level="high", min_severity="MEDIUM")
    assert pilot.cmd_score(args) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["skipped"] == 1 and summary["skipped_prs"] == [1]
    assert summary["reviewed"] == 1 and summary["errors"] == 0


def test_score_prefers_success_over_later_error_or_skip(tmp_path, capsys):
    import argparse
    import json

    out = tmp_path / "out"
    out.mkdir()
    (out / "plan.json").write_text(json.dumps({"prs": [{"number": 1, "oracle": []}]}))
    rows = [
        {"number": 1, "is_error": False, "findings": [], "cost_usd": 0.1},
        {"number": 1, "is_error": True, "findings": None, "cost_usd": None},
        {"number": 1, "skipped": True, "is_error": False, "findings": None, "cost_usd": None},
    ]
    (out / "results-high.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))

    args = argparse.Namespace(out=str(out), level="high", min_severity="MEDIUM")
    assert pilot.cmd_score(args) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["reviewed"] == 1
    assert summary["errors"] == 0
    assert summary["skipped"] == 0


def test_score_reports_a_row_for_a_pr_the_plan_lacks_instead_of_crashing(tmp_path, capsys):
    """pack-ai-code-auditor-41fe5cd2e1: stale results are reported, not scored."""
    import json

    out = tmp_path / "out"
    out.mkdir()
    (out / "plan.json").write_text(json.dumps({"prs": [{"number": 1, "oracle": []}]}))
    rows = [
        {"number": 1, "is_error": False, "findings": [], "cost_usd": 0.1},
        {"number": 9, "is_error": False, "findings": [{"file": "a.py", "line": 3, "severity": "HIGH",
                                                       "summary": "stale"}], "cost_usd": 0.2},
    ]
    (out / "results-high.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    assert pilot.main(["--out", str(out), "score", "--level", "high", "--min-severity", "MEDIUM"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["reviewed"] == 1
    assert summary["not_in_plan"] == [9]
    assert summary["findings_per_pr"] == 0.0


def test_load_diff_packs_reads_a_pack_however_its_yaml_is_written(tmp_path: Path) -> None:
    """pack-ai-code-auditor-02293457bf: CRLF line endings, a quoted name or the name on the last line are the same
    pack to the parsed YAML, so the raw-text skip must not drop them; another repo's pack still drops."""
    body = ("kind: diff_audit\nlocation:\n  file_path: a.py\n  line: 3\n"
            f"repo:\n  path: /m\n  name: {pilot.REPO}\n")
    (tmp_path / "pack-crlf.yaml").write_bytes(body.replace("\n", "\r\n").encode())
    (tmp_path / "pack-quoted.yaml").write_text(body.replace(f"name: {pilot.REPO}", f'name: "{pilot.REPO}"'))
    (tmp_path / "pack-eof.yaml").write_text(body.rstrip("\n"))
    (tmp_path / "pack-other.yaml").write_text(body.replace(f"name: {pilot.REPO}", "name: another-repo"))
    got = sorted(p["id"] for p in pilot.load_diff_packs(tmp_path))
    assert got == ["pack-crlf", "pack-eof", "pack-quoted"]


def test_run_retries_errored_sessions_on_resume_and_score_uses_latest_row(tmp_path, monkeypatch, capsys):
    """pack-ai-code-auditor-2e55157d0b: errored sessions are not marked done so resume retries them, while
    completed and skipped PRs stay done and score supersedes the earlier error row with the retry."""
    import argparse
    import json

    from auditor import pack_loop

    mirror = tmp_path / "mirror"
    mirror.mkdir()
    _git(mirror, "init", "-q", "-b", "dev")
    (mirror / "a").write_text("1\n")
    _git(mirror, "add", "a")
    _git(mirror, "commit", "-q", "-m", "base")
    _git(mirror, "checkout", "-q", "-b", "feat")
    (mirror / "a").write_text("2\n")
    _git(mirror, "commit", "-q", "-am", "feat")
    head = _git(mirror, "rev-parse", "HEAD")
    _git(mirror, "checkout", "-q", "dev")
    _git(mirror, "merge", "-q", "--squash", "feat")
    _git(mirror, "commit", "-q", "-m", "squash")
    squash = _git(mirror, "rev-parse", "HEAD")

    out = tmp_path / "out"
    out.mkdir()
    oracle = [{"id": "pack-1", "file": "a.py", "line": 10, "severity": "HIGH", "status": "resolved", "source": "llm"}]
    pr = {"title": "t", "mergedAt": "2026-12-01T00:00:00Z", "merge": squash, "additions": 1}
    plan = [
        {**pr, "number": 1, "head": head, "oracle": oracle},
        {**pr, "number": 2, "head": head, "oracle": []},
        {**pr, "number": 3, "oracle": []},  # squash without head -> recorded skip
    ]
    (out / "plan.json").write_text(json.dumps({"prs": plan}))

    calls = []
    responses = {
        1: [
            {"is_error": True, "total_cost_usd": 0.5, "num_turns": 1, "result": "timeout"},
            {"is_error": False, "total_cost_usd": 0.4, "num_turns": 2,
             "result": '```json\n[{"file": "a.py", "line": 10, "severity": "HIGH", "summary": "bug"}]\n```'},
        ],
        2: [
            {"is_error": False, "total_cost_usd": 0.2, "num_turns": 1, "result": "```json\n[]\n```"},
        ],
    }

    def fake_run_session(binary, prompt, cwd, **kw):
        pr_num = int(kw["note"].split(":")[1])
        calls.append(pr_num)
        return responses[pr_num].pop(0)

    monkeypatch.setattr(pack_loop, "run_session", fake_run_session)
    monkeypatch.setattr(pack_loop, "session_tokens", lambda res: 0)
    run_args = argparse.Namespace(out=str(out), level="high", limit=0, model="m", billing="plan", cap=1.0,
                                  dry_run=False, mirror=str(mirror), binary="claude", timeout_s=1)

    # First run: PR 1 errors, PR 2 succeeds, PR 3 is skipped.
    assert pilot.cmd_run(run_args) == 0
    assert calls == [1, 2]

    # Resume: only errored PR 1 is retried; PR 2 (ok) and PR 3 (skipped) are not re-run.
    calls.clear()
    assert pilot.cmd_run(run_args) == 0
    assert calls == [1]

    # Third run: all PRs are done (ok or skipped).
    calls.clear()
    assert pilot.cmd_run(run_args) == 0
    assert calls == []

    # Score sees the successful retry for PR 1 and does not count the superseded error row.
    capsys.readouterr()
    score_args = argparse.Namespace(out=str(out), level="high", min_severity="MEDIUM")
    assert pilot.cmd_score(score_args) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["reviewed"] == 2
    assert summary["errors"] == 0
    assert summary["skipped"] == 1
    assert summary["caught"] == 1


def test_one_malformed_pack_does_not_abort_the_load(tmp_path):
    """A half-written or hand-edited pack-*.yaml is skipped; the rest still load.

    The night auditor writes packs continuously, so a truncated file, a non-mapping document or
    ``location``, or a line that is not an int (``12-15``, a list) is realistic during a pilot run.
    """
    def write(name: str, text: str) -> None:
        (tmp_path / name).write_text(text)

    write("pack-good.yaml", """\
kind: diff_audit
work_item_id: pack-good
status: open
repo:
  name: ai-code-auditor
  path: /tmp/mirrors/ai-code-auditor
location:
  file_path: /tmp/mirrors/ai-code-auditor/auditor/a.py
  line: 12
priority:
  severity: high
provenance:
  detected_at: "2026-12-01T01:00:00+00:00"
  source: llm
""")
    write("pack-quoted.yaml", """\
kind: diff_audit
work_item_id: pack-quoted
status: open
repo:
  name: ai-code-auditor
location:
  file_path: auditor/b.py
  line: "15"
priority:
  severity: LOW
provenance:
  detected_at: "2026-12-01T02:00:00+00:00"
  source: llm
""")
    # Cheap filter matches, but the document is truncated mid-write.
    write("pack-trunc.yaml", "kind: diff_audit\nrepo: {name: ai-code-auditor, path: /tmp\n")
    write("pack-range.yaml", """\
kind: diff_audit
repo:
  name: ai-code-auditor
location:
  file_path: auditor/a.py
  line: "12-15"
""")
    write("pack-blank.yaml", """\
kind: diff_audit
repo:
  name: ai-code-auditor
location:
  file_path: auditor/a.py
  line: ""
""")
    write("pack-list.yaml", "- kind: diff_audit\n- name: ai-code-auditor\n")
    write("pack-loc.yaml", """\
kind: diff_audit
repo:
  name: ai-code-auditor
location: auditor/a.py:12
""")
    write("pack-repo.yaml", """\
kind: diff_audit
repo: ai-code-auditor
location:
  file_path: auditor/a.py
  line: 4
""")
    write("pack-lines.yaml", """\
kind: diff_audit
repo:
  name: ai-code-auditor
location:
  file_path: auditor/a.py
  line: [12, 15]
""")
    # Parsed, then filtered: another repo must not be an error and must not be loaded.
    write("pack-other.yaml", """\
kind: diff_audit
repo:
  name: other
narrative:
  description: mentions ai-code-auditor in passing
location:
  line: 3
  file_path: a.py
""")
    # Not a pack name: a truncated sibling must not be read.
    write("notes.yaml", "kind: diff_audit\nrepo: {name: ai-code-auditor\n")

    got = {p["id"]: p for p in pilot.load_diff_packs(tmp_path)}
    assert set(got) == {"pack-good", "pack-quoted"}
    assert got["pack-good"] == {
        "id": "pack-good", "file": "auditor/a.py", "line": 12, "severity": "HIGH",
        "detected_at": "2026-12-01T01:00:00+00:00", "status": "open", "source": "llm",
    }
    assert got["pack-quoted"]["line"] == 15
    assert got["pack-quoted"]["file"] == "auditor/b.py"
    assert got["pack-quoted"]["severity"] == "LOW"


def test_score_assigns_each_finding_to_at_most_one_oracle_entry(tmp_path, capsys):
    """pack-ai-code-auditor-f482b30cbc: overlapping oracle lines must not inflate recall.

    One finding within LINE_TOLERANCE of two entries is a single catch. A second PR can cover
    two entries only if the finding that overlaps both is not spent on the entry the other
    finding could take: caught is a maximum one-to-one assignment, and it stays <= total.
    """
    import argparse
    import json

    out = tmp_path / "out"
    out.mkdir()

    def entry(pack_id: str, line: int) -> dict:
        return {"id": pack_id, "file": "a.py", "line": line, "severity": "HIGH",
                "status": "resolved", "source": "llm"}

    def finding(line: int) -> dict:
        return {"file": "a.py", "line": line, "severity": "HIGH", "summary": "bug"}

    # PR 1: one finding sits on two oracle lines (10 and 12 are both within tolerance of 11).
    # PR 2: finding at 11 matches both entries; finding at 10 matches only line 10. Pairing the
    # overlapping finding with line 10 would leave line 16 unmatched, so a maximum assignment
    # is required for both entries to count.
    plan = [
        {"number": 1, "oracle": [entry("pack-a", 10), entry("pack-b", 12)]},
        {"number": 2, "oracle": [entry("pack-c", 10), entry("pack-d", 16)]},
    ]
    (out / "plan.json").write_text(json.dumps({"prs": plan}))
    rows = [
        {"number": 1, "is_error": False, "cost_usd": 0.1, "findings": [finding(11)]},
        {"number": 2, "is_error": False, "cost_usd": 0.2,
         "findings": [finding(11), finding(10)]},
    ]
    (out / "results-high.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    args = argparse.Namespace(out=str(out), level="high", min_severity="MEDIUM")
    assert pilot.cmd_score(args) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["oracle_MEDIUM+"] == 4
    assert summary["caught"] == 3
    assert summary["caught"] <= summary["oracle_MEDIUM+"]
    assert summary["recall"] == 0.75
    assert summary["recall"] <= 1.0
    assert summary["resolved_oracle"] == 4
    assert summary["caught_resolved"] == 3


def test_sh_passes_a_subprocess_timeout(monkeypatch) -> None:
    """pack-ai-code-auditor-1847877074: _sh() must pass a timeout to subprocess.run."""
    import subprocess

    seen: list[float | None] = []

    def fake_run(cmd, **kw):
        seen.append(kw.get("timeout"))
        return subprocess.CompletedProcess(cmd, 0, stdout="abc\n", stderr="")

    monkeypatch.setattr(pilot.subprocess, "run", fake_run)
    assert pilot._sh("git", "rev-parse", "HEAD") == "abc\n"
    assert seen and all(t is not None and t > 0 for t in seen)


def test_a_stalled_pull_ref_fetch_is_a_failed_fetch_not_a_crash(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-d09adfa33d: the fetch of ``refs/pull/<n>/head`` can hit its timeout. That must be
    a failed fetch with a skip reason, not a TimeoutExpired that ends the whole run."""
    import subprocess

    clone = tmp_path / "clone"
    clone.mkdir()
    _git(clone, "init", "-q", "-b", "dev")
    (clone / "a").write_text("1\n")
    _git(clone, "add", "a")
    _git(clone, "commit", "-q", "-m", "base")
    real_run = subprocess.run

    def stalled_fetch(cmd, **kw):
        if "fetch" in cmd:
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        return real_run(cmd, **kw)

    monkeypatch.setattr(pilot.subprocess, "run", stalled_fetch)
    pr = {"number": 7, "head": "a" * 40, "merge": "b" * 40}
    commit, reason = pilot.review_commit(pr, clone)
    assert commit is None
    assert "could not be fetched" in reason


def test_added_lines_strips_trailing_tab_for_paths_with_spaces(tmp_path: Path) -> None:
    """pack-ai-code-auditor-61dcea63d5: git appends a trailing TAB to ---/+++ headers for paths with spaces."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    (repo / "base.py").write_text("base\n")
    _git(repo, "add", "base.py")
    _git(repo, "commit", "-q", "-m", "base")

    spaced = repo / "dir" / "my file.py"
    spaced.parent.mkdir()
    spaced.write_text("line1\nline2\n")
    _git(repo, "add", "dir/my file.py")
    _git(repo, "commit", "-q", "-m", "add spaced path")

    diff = pilot._sh("git", "-C", str(repo), "diff", "-U0", "--no-renames", "HEAD^", "HEAD")
    added = pilot.added_lines(diff)
    assert added == {"dir/my file.py": {1, 2}}

    pr = {"mergedAt": "2026-12-01T00:00:00Z"}
    pack = {"id": "p1", "file": "dir/my file.py", "line": 2,
            "detected_at": "2026-12-01T01:00:00+00:00", "status": "open", "source": "llm"}
    assert pilot.oracle_for(pr, added, [pack], 48) == [pack]

    quoted_with_tab = '--- "a/caf\\303\\251 file.py"\t\n+++ "b/caf\\303\\251 file.py"\t\n@@ -0,0 +1,1 @@\n+kept\n'
    assert pilot.added_lines(quoted_with_tab) == {"café file.py": {1}}


