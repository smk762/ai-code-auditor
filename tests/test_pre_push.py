"""The pre-push hook (scripts/pre_push.py): CI's quick static checks, before the push."""
from __future__ import annotations

import io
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


def test_the_lint_workflow_shellcheck_runs_on_every_tracked_script() -> None:
    lint = (pre_push.ROOT / ".github/workflows/lint.yml").read_text(encoding="utf-8")
    assert pre_push.lint_runs_shellcheck(pre_push.ROOT)
    assert "git ls-files -z -- '*.sh'" in lint
    scripts = pre_push.tracked_shell_scripts(pre_push.ROOT)
    assert scripts and all(s.endswith(".sh") for s in scripts)
    named = [cmd for name, cmd in pre_push.commands(pre_push.ROOT) if name == "shellcheck"]
    assert named == [["shellcheck", "--", *scripts]]


@pytest.mark.parametrize("lines, shas", [
    ([f"refs/heads/x {HEAD} refs/heads/x {OTHER}"], [HEAD]),
    ([f"refs/heads/y {OTHER} refs/heads/y {ZERO}", f"HEAD {HEAD} refs/heads/x {ZERO}",
      f"HEAD {HEAD} refs/heads/z {ZERO}"], [OTHER, HEAD]),  # each commit once
    ([f"(delete) {ZERO} refs/heads/x {HEAD}"], []),
    ([f"refs/tags/v1 {HEAD} refs/tags/v1 {ZERO}"], []),
    ([], []),
])
def test_every_pushed_commit_is_checked_once(lines: list[str], shas: list[str]) -> None:
    assert pre_push.pushed(lines) == shas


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
    monkeypatch.setattr(pre_push, "check_commit", lambda root, sha: [("ruff", "x.py:1: F401")])
    assert pre_push.main(["--check"]) == 1 and "not pushed" in capsys.readouterr().err

    def broken(root, sha):
        raise FileNotFoundError("lint.yml")
    monkeypatch.setattr(pre_push, "check_commit", broken)
    assert pre_push.main(["--check"]) == 0 and "CI will" in capsys.readouterr().err


@pytest.mark.parametrize("fails, breaks", [(HEAD, OTHER), (OTHER, HEAD)])  # the failure comes first, then last
def test_a_commit_that_cant_be_checked_hides_no_other_commits_failure(monkeypatch, capsys, fails: str, breaks: str) -> None:
    def check_commit(root, sha):
        if sha == breaks:
            raise subprocess.CalledProcessError(128, "git clone")
        assert sha == fails
        return [("ruff", "x.py:1: F401")]
    monkeypatch.setattr(pre_push, "check_commit", check_commit)
    lines = [f"refs/heads/{n} {sha} refs/heads/{n} {ZERO}" for n, sha in (("x", HEAD), ("y", OTHER))]
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(lines)))
    assert pre_push.main([]) == 1
    err = capsys.readouterr().err
    assert "F401" in err and "not pushed" in err and "couldn't set the checks up" in err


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


def test_the_commit_is_checked_as_a_fresh_checkout_has_it(tmp_path: Path, monkeypatch) -> None:
    """An ignored virtualenv holds import cycles and an untracked scratch file unused imports: CI sees neither."""
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "dev", str(repo)], check=True, timeout=60)
    (repo / ".gitignore").write_text("venv/\n", encoding="utf-8")
    (repo / "a.py").write_text("committed\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "one")
    first = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "commit", "-q", "--allow-empty", "-m", "two")
    (repo / "venv").mkdir()
    (repo / "venv" / "cyclic.py").write_text("", encoding="utf-8")
    (repo / "scratch.py").write_text("", encoding="utf-8")
    (repo / "a.py").write_text("edited since\n", encoding="utf-8")
    seen: list[tuple[set[str], str, str]] = []

    def look(tree: Path) -> list[tuple[str, str]]:
        files = {p.name for p in tree.rglob("*") if p.is_file() and ".git" not in p.relative_to(tree).parts}
        seen.append((files, (tree / "a.py").read_text(encoding="utf-8"), _git(tree, "rev-parse", "HEAD").stdout.strip()))
        return []
    monkeypatch.setattr(pre_push, "check", look)
    assert pre_push.check_commit(repo, first) == []
    assert seen == [({".gitignore", "a.py"}, "committed\n", first)]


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

    theirs = '#!/bin/sh\ngit lfs pre-push "$@"\npython scripts/pre_push.py\n'  # it calls us, and is still somebody else's
    hook.write_text(theirs, encoding="utf-8")
    with pytest.raises(SystemExit, match="isn't ours"):
        pre_push.install(repo)
    assert hook.read_text(encoding="utf-8") == theirs
    _git(repo, "config", "core.hooksPath", "elsewhere")
    with pytest.raises(SystemExit, match="core.hooksPath"):
        pre_push.install(repo)


def test_a_python_path_with_shell_syntax_is_echoed_as_text_and_never_run(tmp_path: Path) -> None:
    """The hook's own message names the interpreter it could not find: a path holding $( or a backquote shows up as
    written and runs nothing."""
    repo, marker = tmp_path / "repo", tmp_path / "ran"
    subprocess.run(["git", "init", "-q", "-b", "dev", str(repo)], check=True, timeout=60)
    script = repo / "scripts" / "pre_push.py"
    script.parent.mkdir()
    script.write_text("", encoding="utf-8")
    evil = f"{tmp_path}/$(touch {marker})/py"  # not executable, so the hook takes its message branch
    hook = tmp_path / "hook.sh"
    hook.write_text(pre_push.hook_text(evil), encoding="utf-8")
    done = subprocess.run(["sh", str(hook)], cwd=repo, capture_output=True, text=True, timeout=60, check=False)
    assert not marker.exists()
    assert f"pre-push: no {evil}; not checked" in done.stderr


def test_a_ruff_step_written_as_a_yaml_list_item_is_mirrored(tmp_path: Path) -> None:
    """A step as ``- run: ruff check .`` is a ruff check the lint workflow runs, so the hook must run it too."""
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "lint.yml").write_text(
        "jobs:\n  ruff:\n    steps:\n      - name: a\n        run: ruff check . --select E9\n"
        "      - run: ruff check . --select F401\n",
        encoding="utf-8",
    )
    assert pre_push.ruff_commands(tmp_path) == [["check", ".", "--select", "E9"], ["check", ".", "--select", "F401"]]
