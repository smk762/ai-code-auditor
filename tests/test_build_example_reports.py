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
