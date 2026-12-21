"""auditor.stranded: a worktree whose git probe fails is kept as possibly touched, never taken for idle (and
pruned by the sweep)."""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from auditor import stranded as st


@pytest.mark.parametrize("exc", [subprocess.CalledProcessError(128, ["git"], "index.lock exists"),
                                 FileNotFoundError("git"), OSError("I/O error")],
                         ids=["git_error", "git_missing", "io_error"])
def test_a_failed_probe_counts_as_touched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
    def broken(*a, **k):
        raise exc

    monkeypatch.setattr(st, "_dirty", broken)
    wt = st.Worktree(tmp_path, "feat/x", "a" * 40)
    assert st._touched_since(wt, time.time() - 3600) is True


def test_a_merged_worktree_whose_probe_fails_is_not_pruned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*a, **k):
        raise subprocess.CalledProcessError(128, ["git"], "fatal: index file corrupt")

    monkeypatch.setattr(st, "_dirty", broken)
    wt = st.Worktree(tmp_path, "feat/x", "a" * 40)
    assert st._merged(wt, "dev", lambda path, branch: {"state": "MERGED"}) is False
