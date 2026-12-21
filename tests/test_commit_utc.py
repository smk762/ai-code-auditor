"""scripts/check_commit_utc.py: a PR's own commits are dated in UTC, on throwaway git repos."""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_commit_utc", ROOT / "scripts" / "check_commit_utc.py")
utc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(utc)

AFTER = utc.ENFORCED_FROM + 86_400
BEFORE = utc.ENFORCED_FROM - 86_400


def git(repo: Path, *args: str, author: str = "+0000", committer: str = "+0000", at: int = AFTER,
        email: str = "t@e") -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": email, "GIT_AUTHOR_DATE": f"{at} {author}", "GIT_COMMITTER_DATE": f"{at} {committer}",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "PATH": "/usr/bin:/bin:/usr/local/bin"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env).stdout


def commit(repo: Path, name: str, **dates: object) -> None:
    (repo / name).write_text(name)
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", f"add {name}", **dates)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "dev")
    commit(tmp_path, "base.txt", author="+0800", committer="+0800")  # dev's own history is never judged
    git(tmp_path, "checkout", "-q", "-b", "feat")
    return tmp_path


def run(repo: Path) -> int:
    return utc.main(["--repo", str(repo), "--base", "dev", "--head", "feat"])


def test_a_branch_committed_in_utc_passes(repo: Path) -> None:
    commit(repo, "a.txt")
    commit(repo, "b.txt", author="-0000", committer="-0000")
    assert run(repo) == 0


@pytest.mark.parametrize(("dates", "named"), [
    ({"author": "+0800", "committer": "+0800"}, "author date +0800, committer date +0800"),
    ({"author": "+0800"}, "author date +0800"),      # written elsewhere, then amended or cherry-picked in UTC
    ({"committer": "-0500"}, "committer date -0500"),  # written in UTC, then rebased or amended elsewhere
])
def test_a_commit_dated_in_another_zone_fails_and_is_named(repo: Path, dates: dict, named: str,
                                                           capsys: pytest.CaptureFixture[str]) -> None:
    commit(repo, "a.txt")
    commit(repo, "b.txt", **dates)
    assert run(repo) == 1
    err = capsys.readouterr().err
    assert "1 commit(s) not dated in UTC" in err and f"{named}: add b.txt" in err and "a.txt" not in err


def test_a_merge_made_in_another_zone_fails(repo: Path) -> None:
    """Most misses are a local `git merge origin/dev` without TZ=UTC: a merge is a commit too."""
    commit(repo, "a.txt")
    git(repo, "checkout", "-q", "dev")
    commit(repo, "c.txt")
    git(repo, "checkout", "-q", "feat")
    git(repo, "merge", "-q", "--no-ff", "-m", "Merge dev into feat", "dev", author="+0800", committer="+0800")
    assert run(repo) == 1


def test_a_commit_the_forge_made_is_left_alone(repo: Path) -> None:
    commit(repo, "a.txt", author="+0800", committer="+0800", email=utc.FORGE_COMMITTER)
    assert run(repo) == 0


def test_a_commit_from_before_the_check_is_left_alone(repo: Path) -> None:
    commit(repo, "a.txt", author="+0800", committer="+0800", at=BEFORE)
    assert run(repo) == 0
    commit(repo, "b.txt", author="+0800", committer="+0800", at=utc.ENFORCED_FROM)
    assert run(repo) == 1


def test_what_dev_already_holds_is_not_the_prs_to_answer_for(repo: Path) -> None:
    commit(repo, "a.txt")
    git(repo, "checkout", "-q", "dev")
    commit(repo, "c.txt", author="+0800", committer="+0800")
    git(repo, "checkout", "-q", "feat")
    git(repo, "merge", "-q", "--no-ff", "-m", "Merge dev into feat", "dev")
    assert run(repo) == 0


def test_a_ref_that_does_not_resolve_is_an_error_not_a_pass(repo: Path) -> None:
    assert utc.main(["--repo", str(repo), "--base", "nope", "--head", "feat"]) == 2
    assert utc.main(["--repo", str(repo), "--base", "dev", "--head=--all"]) == 2


def test_the_workflow_checks_every_pr_into_dev_on_its_full_history() -> None:
    text = (ROOT / ".github" / "workflows" / "commit-utc.yml").read_text(encoding="utf-8")
    assert "pull_request:" in text and "if: github.base_ref == 'dev'" in text
    assert "fetch-depth: 0" in text  # a shallow clone has no base..head to walk
    assert "scripts/check_commit_utc.py --base 'HEAD^1' --head 'HEAD^2'" in text
    assert "continue-on-error" not in text
