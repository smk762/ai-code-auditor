"""scripts/check_commit_utc.py: a PR's own commits are dated in UTC, on throwaway git repos."""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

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


@pytest.mark.parametrize("brk", ["\r", "\x0c", "\x1c", "\x85", "\u2028", "\u2029"])
def test_a_subject_with_a_line_break_of_any_kind_is_one_commit(repo: Path, brk: str,
                                                               capsys: pytest.CaptureFixture[str]) -> None:
    """The subject is the PR author's text. It must not stop the check, and must not be printed as a second line."""
    subject = f"docs: first{brk}::error::second ##[error]third"
    git(repo, "commit", "-q", "--allow-empty", "-m", subject)
    assert run(repo) == 0
    git(repo, "commit", "-q", "--allow-empty", "-m", subject, author="+0800")
    assert run(repo) == 1
    lines = capsys.readouterr().err.split("\n")
    assert len(lines) == 4 and "\r" not in lines[1]  # header, the one commit, the advice, the final newline
    assert lines[1].endswith("author date +0800: docs: first?::error::second ## [error]third")
    assert lines[1].isprintable()


def test_a_ref_that_does_not_resolve_is_an_error_not_a_pass(repo: Path) -> None:
    assert utc.main(["--repo", str(repo), "--base", "nope", "--head", "feat"]) == 2
    assert utc.main(["--repo", str(repo), "--base", "dev", "--head=--all"]) == 2


WORKFLOW = ROOT / ".github" / "workflows" / "commit-utc.yml"


def test_the_workflow_checks_every_pr_into_dev_on_its_full_history() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "pull_request:" in text and "if: github.base_ref == 'dev'" in text
    assert "fetch-depth: 0" in text  # a shallow clone has no base..head to walk
    assert "scripts/check_commit_utc.py --base 'HEAD^1' --head 'HEAD^2'" in text
    assert "continue-on-error" not in text  # that would also pass a check that could not run


def run_step(repo: Path, tmp_path: Path, script: str = "") -> tuple[int, str, str]:
    """Run the workflow's own step in *repo* as Actions does (``bash -eo pipefail``): exit code, output, summary.
    *script* stands in for the check script, to give the step an answer the real one doesn't give today."""
    job = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["commit-utc"]
    assert job["name"] == "Commits in UTC (advisory)"
    step = job["steps"][-1]
    (repo / "scripts").mkdir(exist_ok=True)
    if script:
        (repo / "scripts" / "check_commit_utc.py").write_text(script, encoding="utf-8")
    else:
        shutil.copy(ROOT / "scripts" / "check_commit_utc.py", repo / "scripts")
    summary = tmp_path / "summary.md"
    summary.write_text("")
    env = {"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin:/usr/local/bin", "GITHUB_STEP_SUMMARY": str(summary),
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    done = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]], cwd=repo, env=env,
                          capture_output=True, text=True, check=False)
    return done.returncode, done.stdout + done.stderr, summary.read_text()


def test_a_miss_listed_in_a_form_the_step_does_not_parse_is_still_advisory(tmp_path: Path) -> None:
    """The step picks the miss lines out with a pattern. A listing it matches nothing in (another indent, a longer
    sha) is still a miss, not a check that could not run: the summary is written and the PR is not failed."""
    repo = tmp_path / "repo"
    repo.mkdir()
    listing = "1 commit not dated in UTC:\n\tABCDEF0123456789 committer +0800: a subject"
    code, out, summary = run_step(repo, tmp_path, f"import sys\nprint({listing!r}, file=sys.stderr)\nsys.exit(1)\n")
    assert code == 0, out
    assert "::warning" not in out and "ABCDEF0123456789 committer +0800" in summary
    assert "nothing here blocks the merge" in summary


def merge_as_the_forge(repo: Path) -> None:
    """Leave HEAD on the PR's merge commit, as the workflow's checkout does: dev's tip, then the PR's head."""
    git(repo, "checkout", "-q", "dev")
    git(repo, "merge", "-q", "--no-ff", "-m", "Merge feat into dev", "feat", author="+0800", committer="+0800",
        email=utc.FORGE_COMMITTER)


def test_the_workflow_reports_a_miss_and_still_passes(repo: Path, tmp_path: Path) -> None:
    """A pushed commit can't be redated within the house rules, so a miss must never block the PR."""
    commit(repo, "a.txt")
    commit(repo, "b.txt", author="+0800", committer="+0800")
    commit(repo, "c.txt", committer="-0500")
    shas = {name: git(repo, "log", "-1", "--format=%H", "--", name).strip()[:12] for name in ("a.txt", "b.txt", "c.txt")}
    merge_as_the_forge(repo)
    code, out, summary = run_step(repo, tmp_path)
    assert code == 0
    warnings = [line for line in out.splitlines() if line.startswith("::warning ")]
    assert len(warnings) == 2  # one per commit, none for the commit made in UTC
    assert any(shas["b.txt"] in w and "author date +0800, committer date +0800: add b.txt" in w for w in warnings)
    assert any(shas["c.txt"] in w and "committer date -0500: add c.txt" in w for w in warnings)
    assert "Commits in UTC (advisory)" in summary and shas["b.txt"] in summary and shas["c.txt"] in summary
    assert shas["a.txt"] not in summary and "TZ=UTC git commit" in summary


def test_the_workflow_says_nothing_about_a_branch_in_utc(repo: Path, tmp_path: Path) -> None:
    commit(repo, "a.txt")
    merge_as_the_forge(repo)
    code, out, summary = run_step(repo, tmp_path)
    assert code == 0 and "::warning" not in out and summary == ""


def test_a_check_that_could_not_run_fails_the_workflow(repo: Path, tmp_path: Path) -> None:
    """Advisory is for a miss it found. Here HEAD is no merge commit, so there is no ``HEAD^2`` to walk to."""
    commit(repo, "a.txt", author="+0800", committer="+0800")
    code, out, summary = run_step(repo, tmp_path)
    assert code == 2 and "cannot resolve 'HEAD^2'" in out and summary == ""


def test_the_remedy_for_a_bad_range_is_a_rebase_over_base_not_an_amend(repo: Path) -> None:
    """`--amend` rewrites only HEAD: with several bad commits the remedy must rebase the whole range onto base."""
    commit(repo, "a.txt", author="+0800", committer="+0800")
    commit(repo, "b.txt", author="+0800", committer="+0800")
    msg = utc.check(str(repo), "dev", "feat")
    assert msg is not None and "2 commit(s) not dated in UTC" in msg
    assert "git rebase --exec 'TZ=UTC git commit --amend" in msg and "' dev`" in msg
    assert "on each" not in msg


def test_the_remedy_keeps_each_commits_author_and_moment(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Run the printed command as someone else, in another zone: it changes the zone, not who wrote what or when."""
    commit(repo, "a.txt", author="+0800", committer="+0800", at=AFTER)
    commit(repo, "b.txt", author="-0500", at=AFTER + 60)
    commit(repo, "c.txt", at=AFTER + 120)
    before = git(repo, "log", "--format=%an <%ae> %at %s", "dev..feat")
    assert run(repo) == 1
    remedy = next(part for part in capsys.readouterr().err.split("`") if part.startswith("git rebase"))
    env = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "PATH": "/usr/bin:/bin:/usr/local/bin",
           "GIT_COMMITTER_NAME": "other", "GIT_COMMITTER_EMAIL": "other@e", "GIT_AUTHOR_NAME": "other",
           "GIT_AUTHOR_EMAIL": "other@e", "TZ": "XST-8"}
    subprocess.run(["sh", "-c", remedy], cwd=repo, check=True, capture_output=True, env=env)
    assert git(repo, "log", "--format=%an <%ae> %at %s", "dev..feat") == before
    assert run(repo) == 0
