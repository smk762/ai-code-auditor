"""Regression tests for wiki/batch.py audit packs."""
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from wiki.batch import Result, Runner


def _crash_after_the_temp_file_is_written(monkeypatch, why: str) -> None:
    """The write fails once the temp file holds data and before the rename: the moment a crash would truncate a
    file written in place."""
    real_fsync = os.fsync

    def fsync(fd):
        if stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(why)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)


def test_store_crash_mid_write_keeps_the_previous_result(tmp_path: Path, monkeypatch) -> None:
    runner = Runner(tmp_path, client=object())
    runner._store(Result("n-1", text="first reply", cost=0.5))
    _crash_after_the_temp_file_is_written(monkeypatch, "disk full")
    with pytest.raises(OSError):
        runner._store(Result("n-1", text="second reply " * 50, cost=0.7))
    monkeypatch.undo()
    # the paid-for result is still readable, so it isn't requested (and charged) again
    assert runner._stored("n-1") == Result("n-1", text="first reply", cost=0.5)


def test_store_crash_on_a_new_result_leaves_no_truncated_file(tmp_path: Path, monkeypatch) -> None:
    runner = Runner(tmp_path, client=object())
    _crash_after_the_temp_file_is_written(monkeypatch, "killed")
    with pytest.raises(OSError):
        runner._store(Result("n-2", text="reply"))
    monkeypatch.undo()
    assert not runner._result_path("n-2").exists()
    assert list(runner.results_dir.iterdir()) == []


def test_store_round_trips(tmp_path: Path) -> None:
    runner = Runner(tmp_path, client=object())
    runner._store(Result("n-3", text="ok", stop_reason="end_turn", cost=0.1))
    assert runner._stored("n-3") == Result("n-3", text="ok", stop_reason="end_turn", cost=0.1)
    assert [p.name for p in runner.results_dir.iterdir()] == ["n-3.json"]


def test_a_custom_id_never_reads_a_result_outside_the_results_dir(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # pack-ai-code-auditor-ce6aa48dab
    from tests.test_wiki import FakeClient
    from wiki.batch import Request

    runner = Runner(tmp_path, mode="sync", client=FakeClient(reply=lambda p: "fresh"), poll_s=0)
    planted = tmp_path / "wiki" / "planted.json"
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.write_text('{"custom_id": "../planted", "text": "LEAK", "stop_reason": "end_turn"}')
    import builtins

    opened: list[Path] = []
    real_read_text = Path.read_text
    real_read_bytes = Path.read_bytes
    real_path_open = Path.open
    real_open = builtins.open

    def spy_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        opened.append(self.resolve())
        return real_read_text(self, *args, **kwargs)

    def spy_read_bytes(self: Path) -> bytes:
        opened.append(self.resolve())
        return real_read_bytes(self)

    def spy_path_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        opened.append(self.resolve())
        return real_path_open(self, *args, **kwargs)

    def spy_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(file, (str, Path)):
            opened.append(Path(file).resolve())
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy_read_text)
    monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)
    monkeypatch.setattr(Path, "open", spy_path_open)
    monkeypatch.setattr(builtins, "open", spy_open)
    with pytest.raises(ValueError):
        runner.run("t", [Request("../planted", {"model": "m", "messages": []}, 0.0, "n")])
    assert planted.resolve() not in opened, "the runner read the file its custom_id points at"
    stored = [p.read_text() for p in runner.results_dir.glob("*.json")] if runner.results_dir.exists() else []
    assert not any("LEAK" in text for text in stored)
