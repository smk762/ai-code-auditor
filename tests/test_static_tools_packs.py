from __future__ import annotations

import subprocess

import pytest

from auditor import static_tools


@pytest.mark.parametrize("level,expected", [
    ("CRITICAL", "CRITICAL"), ("HIGH", "HIGH"), ("MEDIUM", "MEDIUM"), ("LOW", "LOW"),
    ("ERROR", "HIGH"), ("WARNING", "MEDIUM"), ("INFO", "LOW"), ("SOMETHING-NEW", "MEDIUM"),
])
def test_semgrep_severity_levels_are_not_downgraded(level: str, expected: str) -> None:
    assert static_tools._semgrep_to_severity(level) == expected


@pytest.mark.parametrize("runner", ["_run_bandit", "_run_semgrep"])
def test_static_tools_run_with_a_timeout_and_skip_when_it_expires(
    runner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict = {}

    def fake_run(cmd, **kw):
        seen.update(kw)
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout") or 0)

    monkeypatch.setattr(static_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(static_tools.subprocess, "run", fake_run)
    assert getattr(static_tools, runner)("r", ["/x"]) == []
    assert seen.get("timeout") and seen["timeout"] > 0


def _fake_tool(monkeypatch: pytest.MonkeyPatch, payload: dict) -> None:
    import json

    monkeypatch.setattr(static_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(static_tools.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, json.dumps(payload), ""))


def test_bandit_ids_stay_distinct_when_several_tests_hit_one_line(monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor.finding_class import static_rule_id

    hit = {"filename": "a.py", "line_number": 3, "issue_severity": "HIGH"}
    _fake_tool(monkeypatch, {"results": [{**hit, "test_id": "B602"}, {**hit, "test_id": "B607"},
                                         {**hit, "test_id": "B607"}]})
    ids = [f.id for f in static_tools._run_bandit("r", ["a.py"])]
    assert ids == ["bandit:B602:a.py:3", "bandit:B607:a.py:3", "bandit:B607:a.py:3:2"]
    assert static_rule_id(ids[0], "bandit") == "B602"


def test_suffixed_ids_are_registered_so_renames_cannot_collide(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``:2`` rename must be recorded. Bandit ids are ``bandit:<rule>:<path>:<line>``, so a path that
    already contains the suffix (``a.py:3`` at line 2) is a later finding whose id is exactly the rename.
    [X, X, X:2] used to come back as X, X:2, X:2."""
    hit = {"test_id": "B101", "issue_severity": "LOW"}
    monkeypatch.setattr(static_tools, "_run_semgrep", lambda *a, **k: [])

    def bandit_ids(results: list[dict]) -> list[str]:
        _fake_tool(monkeypatch, {"results": results})
        found = static_tools.run_static_checks_on_files("r", ["a.py"])
        return [f.id for f in found if f.source == "bandit"]

    ids = bandit_ids([
        {**hit, "filename": "a.py", "line_number": 3},
        {**hit, "filename": "a.py", "line_number": 3},
        {**hit, "filename": "a.py:3", "line_number": 2},
    ])
    assert ids == ["bandit:B101:a.py:3", "bandit:B101:a.py:3:2", "bandit:B101:a.py:3:2:2"]
    assert len(ids) == len(set(ids))

    # The suffix can already belong to an earlier finding, so the rename has to skip it.
    ids = bandit_ids([
        {**hit, "filename": "a.py", "line_number": 3},
        {**hit, "filename": "a.py:3", "line_number": 2},
        {**hit, "filename": "a.py", "line_number": 3},
    ])
    assert ids == ["bandit:B101:a.py:3", "bandit:B101:a.py:3:2", "bandit:B101:a.py:3:3"]
    assert len(ids) == len(set(ids))


def test_semgrep_ids_stay_distinct_when_several_rules_hit_one_line(monkeypatch: pytest.MonkeyPatch) -> None:
    hit = {"path": "a.py", "start": {"line": 9}, "extra": {"severity": "ERROR"}}
    _fake_tool(monkeypatch, {"results": [{**hit, "check_id": "py.rule-a"}, {**hit, "check_id": "py.rule-b"}]})
    ids = [f.id for f in static_tools._run_semgrep("r", ["a.py"])]
    assert ids == ["semgrep:py.rule-a:a.py:9", "semgrep:py.rule-b:a.py:9"]


def test_a_checkout_under_a_tests_directory_keeps_its_bandit_findings(monkeypatch: pytest.MonkeyPatch) -> None:
    """pack-ai-code-auditor-0ba7dfecfb: bandit names files by absolute path, and a ``tests`` directory above the
    checkout made every file in it a test file, so the scan reported nothing."""
    from auditor import suite_rules, workaround

    root = "/srv/tests/repo"
    hit = {"test_id": "B105", "line_number": 3, "issue_severity": "LOW"}
    _fake_tool(monkeypatch, {"results": [{**hit, "filename": f"{root}/app/settings.py"},
                                         {**hit, "filename": f"{root}/tests/test_app.py"}]})
    monkeypatch.setattr(static_tools, "_run_semgrep", lambda *a, **k: [])
    monkeypatch.setattr(suite_rules, "scan", lambda *a, **k: [])
    monkeypatch.setattr(workaround, "scan", lambda *a, **k: [])
    monkeypatch.setattr(static_tools, "drop_vendored", lambda findings, _root: findings)
    found = static_tools.run_static_checks("repo", root)
    assert [f.file_path for f in found] == [f"{root}/app/settings.py"]
    files = static_tools.run_static_checks_on_files("repo", [f"{root}/app/settings.py"], root=root)
    assert [f.file_path for f in files] == [f"{root}/app/settings.py"]


def test_tool_path_rejects_paths_and_traversal_segments(tmp_path) -> None:
    exe = tmp_path / "tool_bin"
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    assert static_tools.tool_path(str(exe)) is None
    assert static_tools.tool_path("../tool_bin") is None


def test_recorded_rule_fallback_on_malformed_finding_id() -> None:
    assert static_tools.recorded_rule("semgrep", "semgrep:rule", "my.rule.id") == "my.rule.id"
    assert static_tools.recorded_rule("bandit", "bandit:B602", "B602") == ""
    assert static_tools.recorded_rule("semgrep", "semgrep:rule:a.py", "my.rule.id") == "rule"

