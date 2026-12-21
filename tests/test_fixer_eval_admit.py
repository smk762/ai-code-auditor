"""scripts/fixer_eval_admit.py: a repo name is a single path segment; a timed-out removal cannot hang."""
from __future__ import annotations

import importlib.util
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _mod():
    spec = importlib.util.spec_from_file_location("fixer_eval_admit", ROOT / "scripts" / "fixer_eval_admit.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.mark.parametrize("repo", ["../etc", "..", ".", "a/b", "/abs", "foo/../../x"])
def test_one_refuses_a_repo_name_that_is_not_a_single_segment(tmp_path: Path, repo: str) -> None:
    # pack-ai-code-auditor-12f0588240: repo was joined under --out and --mirrors unchecked
    m = _mod()
    args = SimpleNamespace(out=tmp_path / "out", packs=tmp_path / "packs", mirrors=tmp_path / "mirrors", hours=1)
    args.out.mkdir()
    with pytest.raises(ValueError, match="repo name"):
        m.one(repo, args)
    assert not (tmp_path / "out" / "venvs").exists()


class _HungRm:
    """A docker client that does not exit until killed, and whose untimed wait never returns."""

    def __init__(self) -> None:
        self.pid = 1 << 30  # not a live process group: killpg must not signal this test
        self.returncode = None
        self.killed = False
        self.waits: list[float | None] = []

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        if timeout is None:
            time.sleep(5)  # the hang a missing timeout leaves in the caller
            return 0
        time.sleep(min(float(timeout), 0.05))
        if not self.killed:
            raise subprocess.TimeoutExpired(["docker", "rm"], timeout)
        self.returncode = -9
        return self.returncode

    def kill(self) -> None:
        self.killed = True

    def poll(self) -> int | None:
        return self.returncode


def test_a_hung_docker_rm_after_timeout_cannot_hang_admission(monkeypatch, tmp_path: Path) -> None:
    # pack-ai-code-auditor-5c72c3ec89: after docker run times out, docker rm was waited on with no
    # timeout, so a stuck client hung admission forever. The removal must be killed and waited on
    # again with a timeout.
    m = _mod()
    args = SimpleNamespace(out=tmp_path / "out", packs=tmp_path / "packs", mirrors=tmp_path / "mirrors", hours=1.0)
    args.out.mkdir()
    hung = _HungRm()
    run_names: list[str] = []
    rm_names: list[str] = []

    def fake_run(cmd, **kw):
        if cmd[:2] == ["docker", "run"]:
            run_names.append(cmd[cmd.index("--name") + 1])
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout") or 1)
        if cmd[:3] == ["docker", "rm", "-f"]:
            rm_names.append(cmd[3])
            if kw.get("timeout") is None:
                time.sleep(5)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        raise AssertionError(cmd)

    def fake_popen(cmd, *args, **kw):
        if cmd[:3] == ["docker", "rm", "-f"]:
            rm_names.append(cmd[3])
            return hung
        raise AssertionError(cmd)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    t0 = time.monotonic()
    got = m.one("acme", args)
    elapsed = time.monotonic() - t0
    assert got == {"repo": "acme", "error": "warm: timed out after 1.0h"}, got
    assert elapsed < 1.5, elapsed
    assert rm_names == run_names and run_names
    assert hung.killed and hung.waits and all(t is not None for t in hung.waits)


def test_remove_container_timeout_after_sigkill_returns_false_and_logs(monkeypatch, caplog: pytest.LogCaptureFixture) -> None:
    # pack-ai-code-auditor-db71125a4d: timeout after SIGKILL swallowed so failed removal looked successful
    m = _mod()

    class _UnkillableRm:
        def __init__(self) -> None:
            self.pid = 1 << 30
            self.returncode = None
            self.waits: list[float | None] = []

        def wait(self, timeout: float | None = None) -> int:
            self.waits.append(timeout)
            raise subprocess.TimeoutExpired(["docker", "rm"], timeout or 1.0)

        def kill(self) -> None:
            pass

        def poll(self) -> int | None:
            return None

    unkillable = _UnkillableRm()
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: unkillable)

    with caplog.at_level("WARNING"):
        res = m._remove_container("orphan-container", timeout=0.05)

    assert res is False
    assert len(unkillable.waits) == 2
    assert all(w is not None for w in unkillable.waits)
    assert "orphan-container" in caplog.text


def test_remove_container_success_returns_true(monkeypatch) -> None:
    m = _mod()

    class _GoodRm:
        def __init__(self) -> None:
            self.pid = 1 << 30
            self.returncode = 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def poll(self) -> int | None:
            return 0

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _GoodRm())
    assert m._remove_container("clean-container", timeout=0.05) is True

