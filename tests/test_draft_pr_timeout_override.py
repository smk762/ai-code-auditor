"""The public draft-PR flow must keep operator timeout overrides bounded."""

from __future__ import annotations

import math
import subprocess
from pathlib import Path
from typing import Any

import pytest

import conductor.draft_pr as dp


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "file").write_text("content\n", encoding="utf-8")
    _git(repo, "add", "file")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


@pytest.mark.parametrize("override", ["inf", "nan", "0", "-5"])
def test_invalid_timeout_override_falls_back_for_public_draft_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: str
) -> None:
    """AI_AUDIT_DRAFT_GIT_TIMEOUT_S enters through create_draft_pr and all git waits stay positive."""
    repo = _repo(tmp_path)
    timeouts: list[float] = []
    real_run = subprocess.run

    def capture(args: Any, *pos: Any, **kwargs: Any) -> Any:
        if args and args[0] == "git" and "timeout" in kwargs:
            timeouts.append(kwargs["timeout"])
        return real_run(args, *pos, **kwargs)

    monkeypatch.setenv("AI_AUDIT_DRAFT_GIT_TIMEOUT_S", override)
    monkeypatch.setattr(dp.subprocess, "run", capture)
    dp.create_draft_pr(repo, repo_name="r", title="Fix it", body="notes", slug="fix-it")

    assert timeouts
    assert all(timeout > 0 for timeout in timeouts)
    assert all(math.isfinite(timeout) for timeout in timeouts)  # NaN never equals anything, so no membership test
