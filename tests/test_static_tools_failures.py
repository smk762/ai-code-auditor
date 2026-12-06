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
