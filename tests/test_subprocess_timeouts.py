"""Every child process the auditor or the conductor waits on has a timeout, and one that runs out is never read as an
ordinary answer."""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import conductor.draft_pr as dp
from conductor import github_awareness

ROOT = Path(__file__).resolve().parents[1]
WAITS = {"run", "call", "check_call", "check_output"}


def _unbounded(source: str) -> list[int]:
    return [n.lineno for n in ast.walk(ast.parse(source))
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in WAITS
            and isinstance(n.func.value, ast.Name) and n.func.value.id == "subprocess"
            and not any(k.arg == "timeout" for k in n.keywords)]


def test_every_subprocess_wait_in_the_packages_has_a_timeout() -> None:
    files = [p for d in ("auditor", "conductor", "wiki") for p in sorted((ROOT / d).rglob("*.py"))]
    assert len(files) > 50
    found = [f"{p.relative_to(ROOT)}:{line}" for p in files for line in _unbounded(p.read_text(encoding="utf-8"))]
    assert found == [], "pass timeout= and handle subprocess.TimeoutExpired"


def test_the_check_sees_a_missing_timeout_and_accepts_a_given_one() -> None:
    assert _unbounded("import subprocess\nsubprocess.run(['x'])\nsubprocess.check_output(['x'], text=True)\n") == [2, 3]
    assert _unbounded("import subprocess\nsubprocess.run(['x'], timeout=5)\n") == []
    assert _unbounded("import subprocess\nsubprocess.run(['x'], **kw)\n") == [2]


def _stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, script: str) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    (bindir / name).write_text(f"#!/bin/sh\n{script}\n")
    (bindir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")


def test_a_base_lookup_that_times_out_never_drafts_from_another_base(tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q", "-b", "main"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
                 ["commit", "-q", "--allow-empty", "-m", "init"], ["update-ref", "refs/remotes/origin/main", "HEAD"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, timeout=30)
    log = tmp_path / "git.log"
    _stub(tmp_path, monkeypatch, "git",
          f'echo "$*" >> {log}\ncase "$*" in *refs/remotes/origin/main*) exec sleep 60;; esac\n'
          f'exec {shutil.which("git")} "$@"')
    monkeypatch.setenv("AI_AUDIT_DRAFT_GIT_TIMEOUT_S", "3")
    res = dp.create_draft_pr(repo, repo_name="r", title="Fix it", body="notes", slug="fix-it", base_branch="main")
    assert res.draft is None and "timed out" in res.error
    calls = log.read_text()
    assert "refs/remotes/origin/main" in calls
    assert "checkout --quiet" not in calls and "push" not in calls


def test_a_gh_that_gives_no_answer_is_recorded_for_its_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".git").mkdir()
    _stub(tmp_path, monkeypatch, "gh", "exec sleep 60")
    monkeypatch.setattr(github_awareness, "GH_TIMEOUT_S", 0.5)
    got = github_awareness.fetch_repo_awareness(tmp_path, repo_slug="o/r")
    assert got.items == [] and "no answer in 0.5s" in got.error
