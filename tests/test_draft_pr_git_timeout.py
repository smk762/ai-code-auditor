"""A hung ``git config`` while drafting a PR must not stall the conductor.

``create_draft_pr`` copies the source repo's committer via ``scratch_clone``. That ``git config``
used to be waited on with no timeout, and ``subprocess.run(..., timeout=)`` still waits with no
timeout after it kills, so a child that does not die hangs the worker anyway.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import conductor.draft_pr as dp

_WRAPPER = """\
import os, sys, time
real = os.environ["REAL_GIT"]
args = sys.argv[1:]
# Only the copy into the scratch clone: ``git config user.name <val>`` (not ``--get``).
if len(args) == 3 and args[0] == "config" and args[1] in ("user.name", "user.email"):
    pidfile = os.environ.get("HANG_PID")
    if pidfile:
        open(pidfile, "w").write(str(os.getpid()))
    # A grandchild in its own session keeps the inherited pipes open after this process dies,
    # so a drain after the kill would wait on it forever.
    if os.fork() == 0:
        os.setsid()
        gfile = os.environ.get("GRAND_PID")
        if gfile:
            open(gfile, "w").write(str(os.getpid()))
        time.sleep(120)
        os._exit(0)
    time.sleep(120)
    os._exit(0)
os.execv(real, [real, *args])
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _git(r, "config", "user.email", "t@example.com")
    _git(r, "config", "user.name", "t")
    (r / "f").write_text("x\n", encoding="utf-8")
    _git(r, "add", "f")
    _git(r, "commit", "-q", "-m", "init")
    return r


def _reap(pidfile: Path) -> None:
    try:
        pid = int(pidfile.read_text())
    except (OSError, ValueError):
        return
    if pid <= 1:  # 0 is the caller's process group; negatives are every process the user can signal
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def test_a_hung_git_config_cannot_stall_the_draft_pr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The way in is create_draft_pr: scratch_clone copies user.name, and that wait had no timeout."""
    repo = _repo(tmp_path)
    real = shutil.which("git")
    assert real
    bindir = tmp_path / "bin"
    bindir.mkdir()
    wrapper = bindir / "git"
    wrapper.write_text(f"#!{sys.executable}\n{_WRAPPER}")
    wrapper.chmod(0o755)
    hang_pid = tmp_path / "hang.pid"
    grand_pid = tmp_path / "grand.pid"
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("REAL_GIT", real)
    monkeypatch.setenv("HANG_PID", str(hang_pid))
    monkeypatch.setenv("GRAND_PID", str(grand_pid))
    # Short enough that a bounded wait returns inside the join below; ignored when the call has no timeout.
    monkeypatch.setenv("AI_AUDIT_DRAFT_GIT_TIMEOUT_S", "0.4")

    box: list[dp.DraftPrResult] = []

    def go() -> None:
        box.append(dp.create_draft_pr(repo, repo_name="r", title="Fix it", body="notes", slug="fix-it",
                                      base_branch="main"))

    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 20
        while thread.is_alive() and time.monotonic() < deadline:
            if hang_pid.exists():
                # The config child has started. A bounded kill-and-wait must finish shortly after.
                thread.join(3)
                break
            time.sleep(0.05)
        assert not thread.is_alive(), "scratch_clone hung: git config was waited on with no timeout"
        assert box and "timed out" in box[0].error
    finally:
        _reap(hang_pid)
        _reap(grand_pid)
        thread.join(2)


def test_reap_refuses_a_pid_that_would_signal_the_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    killed: list[int] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append(pid))
    for bad in ("0", "-1", "1"):
        pidfile = tmp_path / "pid"
        pidfile.write_text(bad)
        _reap(pidfile)
    assert killed == []
    pidfile = tmp_path / "pid"
    pidfile.write_text("4242")
    _reap(pidfile)
    assert killed == [4242]
