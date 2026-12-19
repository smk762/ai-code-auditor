"""scripts/fixer_eval_admit.py: a repo name is a single path segment."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _mod():
    spec = importlib.util.spec_from_file_location("fixer_eval_admit", ROOT / "scripts" / "fixer_eval_admit.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.mark.parametrize("repo", ["../etc", "..", ".", "a/b", "/abs", "foo/../../x"])
def test_one_refuses_a_repo_name_that_is_not_a_single_segment(tmp_path: Path, repo: str) -> None:
    # pack-ai-code-auditor-12f0588240: repo was joined under --out and --mirrors unchecked
    m = _mod()
    args = SimpleNamespace(out=tmp_path / "out", packs=tmp_path / "packs", mirrors=tmp_path / "mirrors", hours=1)
    args.out.mkdir()
    with pytest.raises(ValueError, match="repo name"):
        m.one(repo, args)
    assert not (tmp_path / "out" / "venvs").exists()
