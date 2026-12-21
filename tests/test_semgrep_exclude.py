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


def _path_glob_ok(glob: object) -> bool:
    """A path exclude glob must be a non-blank string. YAML null (``glob:`` with no value) is None, and
    ``str(None)`` is ``"None"``, which a non-empty check would accept."""
    return isinstance(glob, str) and bool(glob.strip())


def test_the_exclude_file_parses_and_every_entry_has_a_reason() -> None:
    data = _entries()
    rules, paths = data.get("rules") or [], data.get("paths") or []
    assert rules, "an empty rules list would run all of p/default"
    for entry in rules:
        assert set(entry) == {"id", "reason"}, entry
        # a full semgrep check id, as semgrep prints it in check_id and --exclude-rule matches it
        assert entry["id"].count(".") >= 2 and " " not in entry["id"], entry
    for entry in paths:
        assert set(entry) == {"glob", "reason"} and _path_glob_ok(entry["glob"]), entry
    for entry in [*rules, *paths]:
        assert isinstance(entry["reason"], str) and len(entry["reason"].strip()) >= 10, entry
        assert "\n" not in entry["reason"].strip(), f"a reason is one line: {entry}"
    ids = [e["id"] for e in rules]
    assert len(ids) == len(set(ids)), "a rule is listed twice"


def test_a_yaml_null_glob_is_not_a_path_exclude() -> None:
    """``glob:`` with no value loads as None. ``str(None).strip()`` is ``"None"``, so that cast must not be the check."""
    entry = yaml.safe_load("glob:\nreason: a null glob must not pass\n")
    assert entry["glob"] is None and str(entry["glob"]).strip()
    assert not _path_glob_ok(entry["glob"])
    assert not _path_glob_ok("") and not _path_glob_ok("   ") and not _path_glob_ok(["vendor"])
    assert _path_glob_ok("vendor/**")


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


def test_a_test_reaching_the_registry_fails_fast_instead_of_stalling(tmp_path: Path, monkeypatch) -> None:
    # In validate_patch's sandbox (no network) the real semgrep stalled ~97 s fetching p/default, three times a run,
    # and put ai-code-auditor's suite past the validator's limit (#545). conftest refuses it at once.
    import time

    from tests.conftest import semgrep_registry_config

    fake = tmp_path / "semgrep"
    fake.write_text("#!/bin/sh\nsleep 30\n")
    fake.chmod(0o755)
    monkeypatch.setattr(static_tools, "tool_path", lambda name: str(fake) if name == "semgrep" else None)
    monkeypatch.delenv("AI_AUDIT_SEMGREP_CONFIG", raising=False)
    t0 = time.monotonic()
    with pytest.raises(pytest.fail.Exception, match="local_semgrep_rules"):
        static_tools._run_semgrep("demo", [str(tmp_path)])
    assert time.monotonic() - t0 < 5
    for config, hit in (("p/default", True), ("r/python.x", True), ("auto", True), ("https://x/r.yml", True),
                        (str(tmp_path / "rules.yaml"), False)):
        assert bool(semgrep_registry_config(["/opt/semgrep/bin/semgrep", f"--config={config}", "--json"])) is hit
    assert semgrep_registry_config(["bandit", "--config=p/default"]) == ""


def test_the_registry_guard_sees_the_space_separated_and_short_config_forms() -> None:
    # Semgrep takes --config VALUE and -c VALUE as two argv elements, as well as --config=VALUE and -c=VALUE.
    # The guard in conftest must recognise each, or a registry fetch in those forms slips past it.
    from tests.conftest import semgrep_registry_config

    for cmd in (["semgrep", "--config", "p/python"], ["semgrep", "-c", "auto"], ["semgrep", "-c=p/default"],
                ["semgrep", "--json", "--config", "https://x/r.yml"]):
        assert semgrep_registry_config(cmd), cmd
    assert semgrep_registry_config(["semgrep", "--config", "/tmp/rules.yaml"]) == ""
    assert semgrep_registry_config(["semgrep", "-c", "rules/local.yaml"]) == ""
    assert semgrep_registry_config(["bandit", "-c", "p/default"]) == ""


def test_the_local_ruleset_flags_the_canary_where_semgrep_is_installed(local_semgrep_rules, tmp_path: Path) -> None:
    from auditor import watchdog

    target = tmp_path / "canary.py"
    target.write_text(watchdog.CANARY_PY, encoding="utf-8")
    if static_tools.tool_path("semgrep") is None:  # CI has no semgrep: the canary test there covers bandit alone
        assert static_tools._run_semgrep("demo", [str(target)]) == []
        return
    found = static_tools._run_semgrep("demo", [str(target)])
    assert found, "the local ruleset must flag the canary's shell=True call"
