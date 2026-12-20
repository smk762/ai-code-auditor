"""A git archive child that never exits must not hang export_tree (subprocess-timeout)."""
from __future__ import annotations

import io
import subprocess
import tarfile
from pathlib import Path

from auditor import validate_base
from auditor.validate_base import BaseRef, export_tree


class _UnboundedWait(Exception):
    """``wait`` was called with no timeout while the child was still running."""


class _HungArchive:
    """Writes a complete archive, then never exits. A timed wait raises ``TimeoutExpired`` even after
    kill (SIGKILL did not reap it). An unbounded wait raises, the way a hang would stall the caller.
    ``Popen``'s context manager waits with no timeout on the way out, so that wait must find the
    child already reaped."""

    def __init__(self, args: list[str]) -> None:
        self.args = args
        self.stdout = io.BytesIO(_tar_bytes())
        self.returncode: int | None = None
        self.killed = False
        self.waits: list[float | None] = []

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        if self.returncode is not None:
            return self.returncode
        if timeout is None:
            raise _UnboundedWait("wait without a timeout")
        raise subprocess.TimeoutExpired(self.args, timeout)

    def kill(self) -> None:
        self.killed = True

    def __enter__(self) -> _HungArchive:
        return self

    def __exit__(self, *exc: object) -> bool:
        if self.stdout is not None:
            self.stdout.close()
        self.wait()  # what Popen.__exit__ does: unbounded, unless returncode is already set
        return False


def _tar_bytes() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        payload = b"A = 1\n"
        info = tarfile.TarInfo("a.py")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def test_a_hung_git_archive_is_not_waited_on_forever(tmp_path: Path, monkeypatch) -> None:
    hung = _HungArchive(["git", "archive"])

    def popen(*args: object, **kwargs: object) -> _HungArchive:
        return hung

    monkeypatch.setattr(validate_base.subprocess, "Popen", popen)
    base = BaseRef(git_dir=tmp_path / "repo.git", ref="origin/dev", sha="a" * 40)
    try:
        export_tree(base, tmp_path / "repo", tmp_path / "tree")
    except _UnboundedWait as exc:
        raise AssertionError("export_tree waited on a hung git archive with no timeout") from exc
    except RuntimeError as exc:
        assert "timed out" in str(exc)
    else:
        raise AssertionError("a git archive that never exits was treated as success")
    assert hung.killed
    assert hung.returncode is not None  # reaped, so the context manager did not wait forever
    assert all(timeout is not None for timeout in hung.waits[:-1])
    assert hung.waits[-1] is None and hung.returncode is not None  # context-manager wait, already reaped
