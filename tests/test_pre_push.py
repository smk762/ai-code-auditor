"""The pre-push hook (scripts/pre_push.py): CI's quick static checks, before the push."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import pre_push

HEAD, OTHER, ZERO = "a" * 40, "b" * 40, "0" * 40


def _done(code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, out, err)


def test_every_ruff_check_of_the_lint_workflow_runs_and_every_listed_test_exists() -> None:
    lint = (pre_push.ROOT / ".github/workflows/lint.yml").read_text(encoding="utf-8")
    found = pre_push.ruff_commands(pre_push.ROOT)
    assert len(found) == lint.count("ruff check") >= 5
    assert all(args[:2] == ["check", "."] and "--select" in args for args in found)
    assert [t for t in pre_push.STATIC_TESTS if not (pre_push.ROOT / t).is_file()] == []


@pytest.mark.parametrize("lines, checked", [
    ([f"refs/heads/x {HEAD} refs/heads/x {OTHER}"], True),
    ([f"refs/heads/y {OTHER} refs/heads/y {ZERO}", f"HEAD {HEAD} refs/heads/x {ZERO}"], True),
    ([f"refs/heads/y {OTHER} refs/heads/y {ZERO}"], False),  # a branch that isn't checked out here
    ([f"(delete) {ZERO} refs/heads/x {HEAD}"], False),
    ([], False),
])
def test_only_a_push_of_the_checked_out_commit_is_checked(lines: list[str], checked: bool) -> None:
    assert pre_push.pushes_head(lines, HEAD) is checked


def test_a_failure_stops_the_push_and_a_check_that_cant_run_does_not(monkeypatch, capsys) -> None:
    def run(answer):
        def fake(cmd, **kw):
            if isinstance(answer, Exception):
                raise answer
            return answer
        return pre_push.check(pre_push.ROOT, run=fake)

    assert run(_done()) == []
    failed = run(_done(1, "x.py:1: F401"))
    assert len(failed) == len(pre_push.commands(pre_push.ROOT)) and "F401" in failed[0][1]
    for cannot in (_done(2), _done(1, err="No module named ruff"), OSError("gone"), subprocess.TimeoutExpired("x", 1)):
        assert run(cannot) == []
        assert "CI will" in capsys.readouterr().err
    monkeypatch.setattr(pre_push, "check", lambda root: [("ruff", "x.py:1: F401")])
    assert pre_push.main(["--check"]) == 1 and "not pushed" in capsys.readouterr().err


def test_the_checks_never_see_gits_own_variables(monkeypatch) -> None:
    """Git sets GIT_DIR for a hook: a test's own temporary repository would then be this one."""
    monkeypatch.setenv("GIT_DIR", "/real/.git")
    monkeypatch.setenv("GIT_WORK_TREE", "/real")
    seen: list[dict[str, str]] = []
    pre_push.check(pre_push.ROOT, run=lambda cmd, **kw: seen.append(kw["env"]) or _done())
    assert seen and not any(k.startswith("GIT_") for env in seen for k in env) and "PATH" in seen[0]


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    return subprocess.run(["git", *who, *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=60, check=False)


def test_the_installed_hook_guards_every_worktree_and_replaces_no_other_hook(tmp_path: Path) -> None:
    repo, linked = tmp_path / "repo", tmp_path / "linked"
    subprocess.run(["git", "init", "-q", "--bare", str(tmp_path / "origin.git")], check=True, timeout=60)
    subprocess.run(["git", "init", "-q", "-b", "dev", str(repo)], check=True, timeout=60)
    _git(repo, "remote", "add", "origin", str(tmp_path / "origin.git"))
    _git(repo, "commit", "-q", "--allow-empty", "-m", "an old branch, from before the script")
    hook = Path(pre_push.install(repo, python=sys.executable))
    assert hook == repo / ".git" / "hooks" / "pre-push" and pre_push.install(repo) == str(hook)  # again: no error
    assert _git(repo, "push", "-q", "origin", "dev").returncode == 0  # nothing to run there yet

    script = repo / "scripts" / "pre_push.py"
    script.parent.mkdir()
    script.write_text("import sys\nsys.exit('refused by the check')\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "the script")
    assert _git(repo, "worktree", "add", "-q", "-b", "fix", str(linked)).returncode == 0
    refused = _git(linked, "push", "-q", "origin", "fix")
    assert refused.returncode != 0 and "refused by the check" in refused.stderr

    hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="isn't ours"):
        pre_push.install(repo)
