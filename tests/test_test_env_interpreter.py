"""#136: the test-env report must describe the interpreter validate_patch runs on."""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from auditor import test_env_readiness as ter


def test_validator_python_comes_from_the_dockerfile_or_the_env(monkeypatch) -> None:
    monkeypatch.delenv("AI_AUDIT_VALIDATOR_PYTHON", raising=False)
    text = (ter.REPO_ROOT / "Dockerfile").read_text()
    want = text.split("ARG PYTHON_VERSION=", 1)[1].split()[0]
    assert ter.validator_python() == want
    # pack-ai-code-auditor-312acbaae1: the digest picks the image, so the tag beside it must name the ARG's
    # version; a ${PYTHON_VERSION} tag would follow an ARG edit while the digest kept the old interpreter
    [tag] = re.findall(r"^FROM python:([^\s@]+)-slim@sha256:[0-9a-f]{64}\b", text, re.M)
    assert tag == want, f"FROM python:{tag} but ARG PYTHON_VERSION={want}: change the tag, digest and ARG together"
    assert "ENV AI_AUDIT_VALIDATOR_PYTHON=${PYTHON_VERSION}" in text  # the image knows it too
    monkeypatch.setenv("AI_AUDIT_VALIDATOR_PYTHON", "3.12.4")
    assert ter.validator_python() == "3.12"


def test_a_report_from_another_interpreter_is_served_as_stale(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_VALIDATOR_PYTHON", "3.11")
    (tmp_path / ter.REPORT_NAME).write_text(json.dumps({"python": "3.13.5", "repos": {}}))
    assert ter.load_report(tmp_path)["stale_interpreter"] == "built on Python 3.13, but validate_patch runs on 3.11"
    (tmp_path / ter.REPORT_NAME).write_text(json.dumps({"python": "3.11.9", "repos": {}}))
    assert ter.load_report(tmp_path)["stale_interpreter"] == ""


def test_a_mismatched_interpreter_refuses_without_docker(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_VALIDATOR_PYTHON", "2.7")
    monkeypatch.setattr(ter.shutil, "which", lambda _x: None)
    monkeypatch.setattr(ter, "load_ecosystem_config", None, raising=False)
    with pytest.raises(ter.InterpreterMismatch, match="runs on 2.7"):
        ter.run(tmp_path)
    assert not (tmp_path / ter.REPORT_NAME).exists()      # no report from the wrong interpreter
    assert "runs on 2.7" in ter.run_quietly(tmp_path)["skipped"]
    monkeypatch.setattr(ter.shutil, "which", lambda _x: "/usr/bin/docker")
    monkeypatch.setenv("AI_AUDIT_TEST_ENV_IN_IMAGE", "0")
    with pytest.raises(ter.InterpreterMismatch):
        ter.run(tmp_path)


def test_a_mismatched_interpreter_runs_the_check_in_the_api_image(monkeypatch) -> None:
    out = ter.REPO_ROOT / "reports"
    monkeypatch.setenv("AI_AUDIT_VALIDATOR_PYTHON", "2.7")
    monkeypatch.setattr(ter.shutil, "which", lambda _x: "/usr/bin/docker")
    calls = []

    def fake_run(cmd, **kw):
        calls.append((cmd, kw["cwd"]))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(ter.subprocess, "run", fake_run)
    stamps = iter(range(1000))  # every run writes a fresh report (the fake writes none)
    monkeypatch.setattr(ter, "_report_stamp", lambda _p: next(stamps), raising=False)
    monkeypatch.setattr(ter, "load_report", lambda _o: {"python": "2.7.18", "repos": {}, "stale_interpreter": ""})
    rep = ter.run(out, repos=["argus-echo"], workers=2)
    [(cmd, cwd)] = calls
    assert cmd[:6] == ["docker", "compose", "run", "--rm", "--no-deps", "-T"]
    assert cmd[6] == "--name" and cmd[8] == "audit-api"
    assert cmd[9:] == ["ai-audit", "test-env", "--workers", "2", "--repo", "argus-echo"] and cwd == ter.REPO_ROOT
    assert rep["python"] == "2.7.18"
    # the image failing, or writing a report on another interpreter, is a refusal, not a result
    monkeypatch.setattr(ter, "load_report", lambda _o: {"python": "3.13.5", "repos": {}})
    with pytest.raises(ter.InterpreterMismatch, match="API image failed"):
        ter.run(out)
    with pytest.raises(ter.InterpreterMismatch, match="writes its report to"):
        ter.run(Path("/tmp/elsewhere"))


def _only(*tools: str):
    return lambda tool: f"/usr/bin/{tool}" if tool in tools else None


def test_a_host_without_node_runs_the_check_in_the_api_image(tmp_path: Path, monkeypatch) -> None:
    """A systemd unit's PATH has no nvm: run there, every npm project read ``env_failed`` ("No such file or
    directory: 'npm'") though validate_patch's image has node, and readiness scored the repos on it."""
    monkeypatch.setattr(ter, "REPO_ROOT", tmp_path)
    out = tmp_path / "reports"
    out.mkdir()
    monkeypatch.setenv("AI_AUDIT_VALIDATOR_PYTHON", ter.this_python())  # the interpreter is the validator's
    monkeypatch.setattr(ter.shutil, "which", _only("docker"))
    assert ter.not_the_validators_env() == "no node or npm on PATH here, but validate_patch runs with both"
    calls = []

    def in_image(cmd, **kw):  # the image's run writes the report
        calls.append(cmd)
        (out / ter.REPORT_NAME).write_text(json.dumps({"python": ter.this_python(), "repos": {"r": {}}}))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(ter.subprocess, "run", in_image)
    monkeypatch.setattr(ter, "check_repo", lambda *a, **k: pytest.fail("checked on the host"))
    assert ter.run(out)["repos"] == {"r": {}}
    [cmd] = calls
    assert cmd[:3] == ["docker", "compose", "run"] and cmd[8:11] == ["audit-api", "ai-audit", "test-env"]


def test_a_host_without_npm_and_without_docker_refuses(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_VALIDATOR_PYTHON", ter.this_python())
    monkeypatch.setattr(ter.shutil, "which", _only("node"))
    with pytest.raises(ter.InterpreterMismatch, match="no npm on PATH here"):
        ter.run(tmp_path)
    assert not (tmp_path / ter.REPORT_NAME).exists()  # no report calling every npm project env_failed
    assert "no npm on PATH" in ter.run_quietly(tmp_path)["skipped"]


def test_a_host_with_the_validators_python_node_and_npm_checks_here(monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_VALIDATOR_PYTHON", ter.this_python())
    monkeypatch.setattr(ter.shutil, "which", _only("node", "npm"))
    assert ter.not_the_validators_env() == ""


def test_a_partial_run_never_keeps_another_interpreters_statuses(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_VALIDATOR_PYTHON", ter.this_python())
    (tmp_path / ter.REPORT_NAME).write_text(json.dumps({"python": "1.0", "repos": {"old": {"projects": []}}}))
    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: SimpleNamespace(
        repos=[SimpleNamespace(name="r", enabled=True)], output_dir=str(tmp_path)))
    monkeypatch.setattr(ter, "check_repo", lambda *a, **k: {"projects": []})
    monkeypatch.setattr("auditor.repo_resolver.resolve_repo_path", lambda r: tmp_path)
    monkeypatch.setenv("AI_AUDIT_VALIDATOR_PYTHON", ter.this_python())
    monkeypatch.setattr(ter.shutil, "which", _only("node", "npm"))  # the validator's env, wherever this runs
    rep = ter.run(tmp_path, repos=["r"])
    assert list(rep["repos"]) == ["r"]
