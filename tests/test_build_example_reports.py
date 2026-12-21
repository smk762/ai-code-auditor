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
