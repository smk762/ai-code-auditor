"""Regression tests for auditor/proc.py audit packs (batch 5)."""
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time

import pytest

from auditor import proc

# The child starts a daemon in its own session, which keeps the inherited stdout/stderr open
# after the child's group is killed, then sleeps past the timeout itself.
_DAEMON = ("import subprocess, sys, time; "
           "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], start_new_session=True); "
           "print('started', flush=True); time.sleep(20)")


def test_a_daemon_holding_the_pipes_cannot_outlast_the_timeout(monkeypatch) -> None:  # 276f869d95
    monkeypatch.setattr(proc, "DRAIN_TIMEOUT_S", 0.5)
    t0 = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        proc.run([sys.executable, "-c", _DAEMON], timeout=1, capture_output=True, text=True)
    assert time.monotonic() - t0 < 10


def test_a_child_the_kill_did_not_end_is_left_not_waited_for(tmp_path, monkeypatch) -> None:  # #1146
    """A kill that doesn't land (a child under another user) left ``run`` waiting on the child with no bound."""
    pidfile = tmp_path / "pid"
    code = f"import os, time; open({str(pidfile)!r}, 'w').write(str(os.getpid())); time.sleep(30)"
    monkeypatch.setattr(proc, "DRAIN_TIMEOUT_S", 0.5)
    monkeypatch.setattr(proc, "kill_group", lambda child: None)
    t0 = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            proc.run([sys.executable, "-c", code], timeout=2, capture_output=True)
        assert time.monotonic() - t0 < 10
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(pidfile.read_text()), signal.SIGKILL)
