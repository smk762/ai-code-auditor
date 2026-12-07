"""config/semgrep_exclude.yaml: the semgrep rules and paths the scans leave out, each with the reason it was cut,
reach the semgrep command line as ``--exclude-rule`` / ``--exclude``."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from auditor import static_tools


def _entries() -> dict:
    data = yaml.safe_load(static_tools.SEMGREP_EXCLUDE_FILE.read_text(encoding="utf-8"))
    assert isinstance(data, dict) and set(data) <= {"rules", "paths"}, data
    return data


def test_the_exclude_file_parses_and_every_entry_has_a_reason() -> None:
    data = _entries()
    rules, paths = data.get("rules") or [], data.get("paths") or []
    assert rules, "an empty rules list would run all of p/default"
    for entry in rules:
        assert set(entry) == {"id", "reason"}, entry
        # a full semgrep check id, as semgrep prints it in check_id and --exclude-rule matches it
        assert entry["id"].count(".") >= 2 and " " not in entry["id"], entry
    for entry in paths:
        assert set(entry) == {"glob", "reason"} and str(entry["glob"]).strip(), entry
    for entry in [*rules, *paths]:
        assert isinstance(entry["reason"], str) and len(entry["reason"].strip()) >= 10, entry
        assert "\n" not in entry["reason"].strip(), f"a reason is one line: {entry}"
    ids = [e["id"] for e in rules]
    assert len(ids) == len(set(ids)), "a rule is listed twice"


def test_the_scanners_canary_rules_are_never_excluded() -> None:
    """The watchdog's canary (#364) proves semgrep runs by the rules it must flag; excluding one would fail it."""
    ids = " ".join(e["id"] for e in _entries()["rules"])
    assert "subprocess-shell-true" not in ids and "eval-detected" not in ids


def test_the_command_carries_every_excluded_rule_and_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", raising=False)
    monkeypatch.delenv("AI_AUDIT_SEMGREP_CONFIG", raising=False)
    cmd = static_tools.semgrep_command("semgrep", ["/repo"])
    assert cmd[:3] == ["semgrep", "--config=p/default", "--json"] and cmd[-1] == "/repo"
    for entry in _entries()["rules"]:
        assert f"--exclude-rule={entry['id']}" in cmd

    custom = tmp_path / "exclude.yaml"
    custom.write_text(yaml.safe_dump({
        "rules": [{"id": "a.b.c", "reason": "noise across rounds"}],
        "paths": [{"glob": "suite-rules/fixtures", "reason": "deliberate lint fixtures"}]}), encoding="utf-8")
    monkeypatch.setattr(static_tools, "SEMGREP_EXCLUDE_FILE", custom)
    assert static_tools.semgrep_command("semgrep", ["/repo"]) == [
        "semgrep", "--config=p/default", "--json", "--exclude-rule=a.b.c", "--exclude=suite-rules/fixtures", "/repo"]


def test_the_scan_runs_the_command_with_the_excludes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", raising=False)
    seen: list[list[str]] = []
    monkeypatch.setattr(static_tools, "tool_path", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(static_tools.subprocess, "run",
                        lambda cmd, **kw: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, "{}", ""))
    static_tools._run_semgrep("r", ["/x"])
    assert any(a.startswith("--exclude-rule=") for a in seen[0]) and seen[0][-1] == "/x"


def test_the_env_override_replaces_the_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", " x.y.z, p.q.r ")
    assert static_tools.semgrep_excludes()[0] == ["x.y.z", "p.q.r"]
    monkeypatch.setenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", "none")
    assert static_tools.semgrep_excludes()[0] == []
    assert not any(a.startswith("--exclude-rule") for a in static_tools.semgrep_command("semgrep", ["/x"]))


def test_a_missing_exclude_file_excludes_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", raising=False)
    assert static_tools.semgrep_excludes(tmp_path / "gone.yaml") == ([], [])
