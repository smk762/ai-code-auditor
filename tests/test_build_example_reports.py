"""scripts/build_example_reports.py: a missing pack is an explicit error."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _mod():
    spec = importlib.util.spec_from_file_location("build_example_reports", ROOT / "scripts" / "build_example_reports.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_brief_names_the_repo_when_no_high_pack_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    # pack-ai-code-auditor-15e6ecfc11: next() without a default raised StopIteration
    m = _mod()
    monkeypatch.setattr("auditor.agent_pack.list_packs", lambda *a, **k: [])
    with pytest.raises(LookupError, match="argus-lens"):
        m.brief("argus-lens", "app.py")


def test_git_passes_a_subprocess_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pack-ai-code-auditor-1a11bbd998: git() must bound subprocess.run with a timeout."""
    import subprocess

    m = _mod()
    seen: list[float | None] = []

    def fake_run(cmd, **kw):
        seen.append(kw.get("timeout"))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    assert m.git(tmp_path, "status") == "ok\n"
    assert seen and all(t is not None and t > 0 for t in seen)


def test_validate_missing_pack_status_placeholder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pack-ai-code-auditor-fd688b769c: missing pack in API response reports '-' instead of 'open'."""
    m = _mod()

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "passed": False,
                "pack": None,
                "evidence": {},
                "failure_summary": ["some error"],
            }

    class FakeClient:
        def post(self, url, json):
            return FakeResponse()

    monkeypatch.setattr("fastapi.testclient.TestClient", lambda app: FakeClient())
    monkeypatch.setattr("auditor.agent_pack.list_packs", lambda *a, **k: [{"id": "p1", "file_path": "foo.py", "severity": "HIGH", "title": "Test Pack"}])
    monkeypatch.setattr(m, "PATCHES", [("patch1", "repo1", "foo.py", [])])
    monkeypatch.setattr(m, "make_patch", lambda *a: "")
    monkeypatch.setattr(m, "REPOS", ["repo1"])

    res_text = m.validate(tmp_path)
    assert "| - |" in res_text
    assert "| open |" not in res_text


def test_run_leaves_process_environment_and_cwd_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pack-ai-code-auditor-baef330a12: run() must not leave its env, cwd or sys.path set for the host process."""
    import os
    import sys
    import types

    m = _mod()
    ws = tmp_path / "ws"
    (ws / "reports").mkdir(parents=True)
    for name in ("nightly_repo_report", "security_report", "architecture_violations", "extraction_candidates"):
        (ws / "reports" / f"{name}.md").write_text("# t\n", encoding="utf-8")
    fake_pipelines = types.SimpleNamespace(
        nightly_repo_audit=types.SimpleNamespace(run=lambda: None),
        ecosystem_audit=types.SimpleNamespace(run=lambda: None))
    monkeypatch.setitem(sys.modules, "pipelines", fake_pipelines)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(m, "build_workspace", lambda ws: None)
    monkeypatch.setattr(m, "publish", lambda *a: None)
    monkeypatch.setattr(m, "brief", lambda *a: "")
    monkeypatch.setattr(m, "validate", lambda ws: "")
    monkeypatch.setattr(m, "OUT", tmp_path / "out")
    monkeypatch.chdir(tmp_path)
    env_before, cwd_before = dict(os.environ), os.getcwd()
    sys_path_before = list(sys.path)

    m.run(ws)

    assert dict(os.environ) == env_before
    assert os.getcwd() == cwd_before
    assert sys.path == sys_path_before


def test_scoped_process_restores_environment_when_chdir_fails(tmp_path: Path) -> None:
    """pack-ai-code-auditor-cae616a2aa: failed chdir must not leak scoped env vars."""
    import os

    m = _mod()
    env_before, cwd_before = dict(os.environ), os.getcwd()

    with pytest.raises(FileNotFoundError):
        with m.scoped_process({"AI_AUDIT_SCOPED_PROCESS_TEST": "leaked"}, tmp_path / "missing"):
            pass

    assert dict(os.environ) == env_before
    assert os.getcwd() == cwd_before
