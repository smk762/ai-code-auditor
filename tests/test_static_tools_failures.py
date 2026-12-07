"""auditor.static_tools: a failed scanner run is visible to the caller, not just an empty list like a clean scan,
and a scan with one proves nothing (trust_metrics.Scan.covers)."""
from __future__ import annotations

import json
import subprocess

import pytest

from auditor import static_tools
from auditor.trust_metrics import Scan


def _tools(monkeypatch: pytest.MonkeyPatch, code: int, stdout: str, stderr: str = "") -> None:
    monkeypatch.setattr(static_tools.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(static_tools.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, code, stdout, stderr))


@pytest.mark.parametrize("runner", ["_run_semgrep", "_run_bandit"])
@pytest.mark.parametrize(("code", "stdout", "stderr", "why"), [
    (2, "", "Failed to download configuration from semgrep.dev", "exit 2"),
    (0, "<html>rate limited</html>", "", "not JSON"),
], ids=["bad_exit", "not_json"])
def test_a_failed_run_is_recorded(monkeypatch: pytest.MonkeyPatch, runner: str, code: int, stdout: str,
                                  stderr: str, why: str) -> None:
    _tools(monkeypatch, code, stdout, stderr)
    with static_tools.recording_failures() as failed:
        assert getattr(static_tools, runner)("r", ["/x"]) == []
    tool = runner.removeprefix("_run_")
    assert len(failed) == 1 and failed[0].startswith(f"{tool}: ") and why in failed[0], failed


def test_a_timeout_and_a_missing_tool_are_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(static_tools.shutil, "which", lambda name: "/usr/bin/semgrep" if name == "semgrep" else None)
    monkeypatch.setattr(static_tools, "tool_path", lambda name: "/usr/bin/semgrep" if name == "semgrep" else None)
    monkeypatch.setattr(static_tools, "_run_tool", lambda cmd: None)
    with static_tools.recording_failures() as failed:
        assert static_tools._run_semgrep("r", ["/x"]) == [] and static_tools._run_bandit("r", ["/x"]) == []
    assert [f.split(":")[0] for f in failed] == ["semgrep", "bandit"]
    assert "timed out" in failed[0] and "not installed" in failed[1]


def test_a_clean_run_records_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _tools(monkeypatch, 0, json.dumps({"results": [], "errors": []}))
    with static_tools.recording_failures() as failed:
        assert static_tools._run_semgrep("r", ["/x"]) == [] and static_tools._run_bandit("r", ["/x"]) == []
    assert failed == []


def test_failures_outside_a_recording_block_are_only_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    _tools(monkeypatch, 2, "", "boom")
    assert static_tools._run_semgrep("r", ["/x"]) == []  # no sink, no error


def test_a_scan_with_a_failed_scanner_covers_nothing() -> None:
    from datetime import UTC, datetime

    at = datetime(2026, 12, 1, tzinfo=UTC)
    assert Scan(run_id="a", repo="r", at=at, findings=[]).covers("x.py")
    assert not Scan(run_id="a", repo="r", at=at, findings=[], incomplete=True).covers("x.py")


def test_a_semgrep_rule_error_is_recorded_but_a_per_file_warning_is_not(monkeypatch: pytest.MonkeyPatch) -> None:
    """pack-ai-code-auditor-462d1acdc8: a level "error" (a rule or config error) stops rules running everywhere,
    so the run is incomplete; a file semgrep couldn't parse (level "warn") is only logged."""
    hit = {"check_id": "r1", "path": "a.py", "start": {"line": 3}, "extra": {"severity": "ERROR"}}
    _tools(monkeypatch, 1, json.dumps({"results": [hit], "errors": [
        {"level": "error", "type": "InvalidRuleSchemaError", "message": "bad rule r2"}]}))
    with static_tools.recording_failures() as failed:
        assert len(static_tools._run_semgrep("r", ["/x"])) == 1  # what came back is kept
    assert len(failed) == 1 and failed[0].startswith("semgrep: ") and "bad rule r2" in failed[0], failed

    _tools(monkeypatch, 1, json.dumps({"results": [hit], "errors": [
        {"level": "warn", "type": "Syntax error", "message": "could not parse b.py"}]}))
    with static_tools.recording_failures() as failed:
        assert len(static_tools._run_semgrep("r", ["/x"])) == 1
    assert failed == []


@pytest.mark.parametrize("odd", [{"start": None}, {"start": {"line": None}}, {"start": {}}, {"extra": None}],
                         ids=["start_null", "line_null", "no_line", "extra_null"])
def test_one_odd_semgrep_result_keeps_the_others(monkeypatch: pytest.MonkeyPatch, odd: dict) -> None:
    """pack-ai-code-auditor-73b2060f39: int(None) or None.get() on one result threw away the whole run."""
    good = {"check_id": "r1", "path": "a.py", "start": {"line": 3}, "extra": {"severity": "ERROR"}}
    bad = {"check_id": "r2", "path": "b.py", "start": {"line": 9}, "extra": {"severity": "ERROR"}, **odd}
    _tools(monkeypatch, 1, json.dumps({"results": [good, bad], "errors": []}))
    found = static_tools._run_semgrep("r", ["/x"])
    assert [f.title for f in found] == ["r1", "r2"] and found[0].line == 3


def test_a_null_bandit_line_keeps_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    issues = [{"test_id": "B105", "filename": "a.py", "line_number": None, "issue_severity": "LOW"},
              {"test_id": "B105", "filename": "b.py", "line_number": 4, "issue_severity": "LOW"}]
    _tools(monkeypatch, 1, json.dumps({"results": issues, "errors": []}))
    assert [f.line for f in static_tools._run_bandit("r", ["/x"])] == [0, 4]


def test_files_bandit_could_not_analyse_are_named_in_the_log(monkeypatch: pytest.MonkeyPatch,
                                                             caplog: pytest.LogCaptureFixture) -> None:
    """pack-ai-code-auditor-da39ccbc4f: bandit's per-file errors were dropped without a word."""
    _tools(monkeypatch, 0, json.dumps({"results": [], "errors": [
        {"filename": "/x/broken.py", "reason": "syntax error while parsing AST from file"}]}))
    with caplog.at_level("WARNING", logger="auditor.static_tools"):
        assert static_tools._run_bandit("r", ["/x"]) == []
    assert "broken.py" in caplog.text and "could not analyse 1 file" in caplog.text
