from __future__ import annotations

import subprocess
from pathlib import Path

from auditor.config import RepoConfig
from auditor.repo_resolver import BRANCH_PREFERENCE, select_branch


def _make_local_git_repo(tmp_path: Path, branches: list[str]) -> Path:
    """Init a bare-minimum git repo with the given local branches."""
    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "test@test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "Test"], check=True, capture_output=True)
    # Need at least one commit before branches can be created.
    (tmp_path / "README.md").write_text("hi")
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-m", "init"], check=True, capture_output=True)
    # Rename the default branch to the first requested one.
    subprocess.run(["git", "-C", str(tmp_path), "branch", "-M", branches[0]], check=True, capture_output=True)
    for extra in branches[1:]:
        subprocess.run(["git", "-C", str(tmp_path), "branch", extra], check=True, capture_output=True)
    return tmp_path


def test_explicit_branch_is_returned_unchanged(tmp_path: Path) -> None:
    repo = RepoConfig(name="r", path=str(tmp_path), branch="feature/x")
    assert select_branch(repo) == "feature/x"


def test_auto_detects_dev_when_present(tmp_path: Path) -> None:
    _make_local_git_repo(tmp_path, ["dev", "main"])
    repo = RepoConfig(name="r", path=str(tmp_path))
    assert select_branch(repo, tmp_path) == "dev"


def test_falls_back_to_main_when_no_dev(tmp_path: Path) -> None:
    _make_local_git_repo(tmp_path, ["main"])
    repo = RepoConfig(name="r", path=str(tmp_path))
    assert select_branch(repo, tmp_path) == "main"


def test_falls_back_to_master_when_only_master(tmp_path: Path) -> None:
    _make_local_git_repo(tmp_path, ["master"])
    repo = RepoConfig(name="r", path=str(tmp_path))
    assert select_branch(repo, tmp_path) == "master"


def test_falls_back_to_first_preference_when_no_git_repo(tmp_path: Path) -> None:
    """Non-git directory (e.g. a bare mount) should return the first preference."""
    repo = RepoConfig(name="r", path=str(tmp_path))
    assert select_branch(repo, tmp_path) == BRANCH_PREFERENCE[0]


def test_branch_preference_order() -> None:
    assert BRANCH_PREFERENCE[0] == "dev"
    assert "main" in BRANCH_PREFERENCE
    assert "master" in BRANCH_PREFERENCE


def test_a_relative_repo_path_is_resolved_to_an_absolute_one(tmp_path, monkeypatch) -> None:
    from auditor.config import RepoConfig
    from auditor.repo_resolver import resolve_repo_path

    monkeypatch.chdir(tmp_path)
    assert resolve_repo_path(RepoConfig(name="sample", path="./sample")) == tmp_path / "sample"
