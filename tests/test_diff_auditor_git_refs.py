"""compare_branch from a request reaches ``git diff`` in auditor/diff_auditor.py: it must never become an option."""
from __future__ import annotations

import subprocess

import pytest

from auditor import diff_auditor as da


def test_compare_branch_cannot_become_a_git_option(tmp_path):
    """``--output=<path>`` as a branch would make git write the diff to a file of the caller's choosing."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    (repo / "a.txt").write_text("a\n")
    subprocess.run(git + ["add", "a.txt"], check=True)
    subprocess.run(git + ["commit", "-qm", "a"], check=True)
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(RuntimeError):
        da.get_diff_from_branch(repo, f"--output={out / 'written.txt'}")
    assert list(out.iterdir()) == []
