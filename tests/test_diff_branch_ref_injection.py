"""compare_branch from a request must never reach git as an option (pack-ai-code-auditor-c2e52631b9)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from auditor.diff_auditor import get_diff_from_branch


def _repo(path: Path) -> Path:
    env = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / "a.txt").write_text("one\n")
    subprocess.run(["git", "-C", str(path), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(path), *env, "commit", "-q", "-m", "init"], check=True)
    subprocess.run(["git", "-C", str(path), "branch", "base"], check=True)
    (path / "a.txt").write_text("two\n")
    subprocess.run(["git", "-C", str(path), *env, "commit", "-q", "-am", "change"], check=True)
    return path


def test_option_shaped_compare_branch_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    target = tmp_path / "written"
    with pytest.raises(RuntimeError):
        get_diff_from_branch(repo, f"--output={target}")
    assert not list(tmp_path.glob("written*")), "git treated compare_branch as --output and wrote a file"


def test_ordinary_compare_branch_still_diffs(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    assert "+two" in get_diff_from_branch(repo, "base")
