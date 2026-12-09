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


def test_added_lines_are_numbered_in_the_new_file():
    diff = ("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -3,0 +4,2 @@\n+x\n+y\n"
            "@@ -10 +12 @@\n-old\n+new\n"
            "diff --git a/gone.py b/gone.py\n--- a/gone.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-a\n-b\n")
    assert pilot.added_lines(diff) == {"a.py": {4, 5, 12}}


def test_a_pure_deletion_hunk_adds_no_line():
    assert pilot.added_lines("+++ b/a.py\n@@ -5,2 +4,0 @@\n-a\n-b\n") == {"a.py": set()}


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
