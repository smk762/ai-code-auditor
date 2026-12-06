"""auditor.repo_resolver: a cache entry that isn't a real clone (a symlink, or a directory rmtree couldn't
remove) never gets git -C fetch / checkout -f / clean -fdx run in it."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from auditor import repo_resolver as rr
from auditor.config import RepoConfig


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    seen: list[list[str]] = []

    def clone(repo, git_env):
        _, repo_dir = rr._cache_dir(repo)
        (repo_dir / ".git").mkdir(parents=True)
        seen.append(["clone"])
        return "dev"

    monkeypatch.setattr(rr, "_clone_with_branch_fallback", clone)
    monkeypatch.setattr(rr, "_run_git", lambda args, *a, **k: seen.append(list(args)))
    monkeypatch.setattr(rr, "select_branch", lambda repo, path=None: "dev")
    return seen


def _repo(tmp_path: Path) -> RepoConfig:
    return RepoConfig(name="r", path="https://example.invalid/o/r.git", local_cache_path=str(tmp_path / "cache"))


@pytest.mark.parametrize("target_is_clone", [True, False], ids=["to_a_clone", "to_a_plain_dir"])
def test_a_symlinked_cache_entry_is_replaced_never_followed(tmp_path: Path, calls: list, target_is_clone: bool) -> None:
    other = tmp_path / "someone-elses-work"
    (other / ".git" if target_is_clone else other).mkdir(parents=True)
    (other / "wip.py").write_text("uncommitted\n")
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "r").symlink_to(other)
    out = rr._materialize_remote_repo(_repo(tmp_path))
    assert calls == [["clone"]], calls  # no git -C into the symlink's target
    assert not out.is_symlink() and (other / "wip.py").read_text() == "uncommitted\n"


def test_a_non_clone_dir_that_cant_be_removed_raises(tmp_path: Path, calls: list,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    stuck = tmp_path / "cache" / "r"
    stuck.mkdir(parents=True)
    (stuck / "busy").write_text("x")

    def rmtree(path, *a, **k):
        if k.get("ignore_errors"):
            return None
        raise PermissionError("EBUSY")

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    with pytest.raises((OSError, RuntimeError)):
        rr._materialize_remote_repo(_repo(tmp_path))
    assert calls == []
