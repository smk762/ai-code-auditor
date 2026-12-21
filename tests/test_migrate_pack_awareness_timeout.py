"""A gh clone that never exits must not hang the stub migration (subprocess-timeout)."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class _UnboundedWait(Exception):
    """``communicate`` or ``wait`` was called with no timeout while the child was still running."""


class _HungChild:
    """Never exits. A timed wait raises ``TimeoutExpired`` even after kill. An unbounded wait raises,
    the way a hang would stall the caller. ``Popen``'s context manager waits with no timeout on the
    way out, so that wait must find the child already reaped."""

    def __init__(self) -> None:
        self.args: list[str] = []
        self.commands: list[list[str]] = []
        self.returncode: int | None = None
        self.pid = None
        self.killed = False
        self.communicate_timeouts: list[float | None] = []
        self.wait_timeouts: list[float | None] = []
        self.stdout = None
        self.stderr = None
        self.stdin = None

    def communicate(self, input: object = None, timeout: float | None = None) -> tuple[object, object]:
        self.communicate_timeouts.append(timeout)
        if self.returncode is not None:
            return b"", b""
        if timeout is None:
            raise _UnboundedWait("communicate without a timeout")
        raise subprocess.TimeoutExpired(self.args, timeout)

    def wait(self, timeout: float | None = None) -> int:
        self.wait_timeouts.append(timeout)
        if self.returncode is not None:
            return self.returncode
        if timeout is None:
            raise _UnboundedWait("wait without a timeout")
        raise subprocess.TimeoutExpired(self.args, timeout)

    def kill(self) -> None:
        self.killed = True

    def poll(self) -> int | None:
        return self.returncode

    def __enter__(self) -> _HungChild:
        return self

    def __exit__(self, *exc: object) -> bool:
        for pipe in (self.stdout, self.stderr, self.stdin):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        self.wait()  # what Popen.__exit__ does: unbounded, unless returncode is already set
        return False


def _script():
    spec = importlib.util.spec_from_file_location(
        "migrate_stub_timeout", ROOT / "scripts" / "migrate_pack_awareness_stub.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["migrate_stub_timeout"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_a_hung_gh_clone_does_not_hang_the_migration(monkeypatch, capsys) -> None:
    """CLI ``migrate_pack_awareness_stub.py --yes`` clones with ``gh repo clone``. A gh that never
    exits must be killed and waited on with a timeout, not waited on forever."""
    import auditor.profile as profile

    m = _script()
    monkeypatch.setattr(profile, "refuse", lambda *_a, **_k: None)
    monkeypatch.setattr(m.drift, "suite_targets", lambda: [m.drift.Target("argus-x", "o/argus-x", "dev")])
    monkeypatch.setattr(m.drift, "repo_visible", lambda _s: True)
    monkeypatch.setattr(m.drift, "fetch_file", lambda *_a: None)
    monkeypatch.setattr(m, "_open_pr", lambda _s: "")
    monkeypatch.setattr(m, "flow_served", lambda _r: "")
    hung = _HungChild()

    def popen(cmd, *args, **kwargs):
        hung.args = list(cmd)
        hung.commands.append(list(cmd))
        return hung

    monkeypatch.setattr(m.subprocess, "Popen", popen)
    try:
        rc = m.main(["--repo", "argus-x", "--yes"])
    except _UnboundedWait as exc:
        raise AssertionError("the migration waited on a hung gh clone with no timeout") from exc
    except subprocess.TimeoutExpired:
        rc = 1
    else:
        assert rc == 1
        assert "timed out" in capsys.readouterr().out
    assert hung.commands and hung.commands[0][:3] == ["gh", "repo", "clone"]
    assert hung.killed
    assert hung.communicate_timeouts and all(t is not None for t in hung.communicate_timeouts)
    assert hung.wait_timeouts and all(t is not None for t in hung.wait_timeouts)
    assert hung.returncode is not None  # reaped, so a later context-manager wait cannot hang


def test_reap_does_not_killpg_after_child_already_reaped(monkeypatch) -> None:
    """If ``communicate`` raises after the child exited and was waited on (e.g. a decode error on
    ``text=True`` output), ``proc.pid`` may already be recycled; ``_reap`` must not call ``killpg``."""
    import signal

    import pytest

    m = _script()
    killpg_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(m.os, "killpg", lambda pid, sig: killpg_calls.append((pid, sig)))

    class _ExitedThenFailed:
        def __init__(self) -> None:
            self.pid = 424242
            self.returncode: int | None = None
            self.killed = False
            self.stdout = None
            self.stderr = None

        def communicate(self, timeout: float | None = None):
            self.returncode = 0
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

        def kill(self) -> None:
            self.killed = True

        def wait(self, timeout: float | None = None) -> int:
            return self.returncode if self.returncode is not None else 0

    proc = _ExitedThenFailed()
    monkeypatch.setattr(m.subprocess, "Popen", lambda *a, **kw: proc)
    with pytest.raises(UnicodeDecodeError):
        m._run_bounded(["gh", "pr", "list"], text=True)

    assert killpg_calls == []
    assert not proc.killed

    # Direct call on a reaped proc must also not call killpg.
    m._reap(proc, timeout=1.0, own_group=True)
    assert killpg_calls == []
    assert not proc.killed

    # Verify killpg IS still called for an unreaped child started in its own group/session.
    proc.returncode = None
    m._reap(proc, timeout=1.0, own_group=True)
    assert killpg_calls == [(424242, signal.SIGKILL)]
    assert proc.killed


def test_reap_only_kills_child_when_not_group_leader(monkeypatch) -> None:
    """When ``_reap`` is called for a child not started as a session/group leader, it must only
    call ``proc.kill()`` and not ``os.killpg``."""
    m = _script()
    killpg_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(m.os, "killpg", lambda pid, sig: killpg_calls.append((pid, sig)))

    class _NotLeader:
        def __init__(self) -> None:
            self.pid = 515151
            self.returncode: int | None = None
            self.killed = False

        def kill(self) -> None:
            self.killed = True

        def wait(self, timeout: float | None = None) -> int:
            self.returncode = -9
            return self.returncode

    proc = _NotLeader()
    m._reap(proc, timeout=1.0)
    assert killpg_calls == []
    assert proc.killed
    assert proc.returncode == -9
