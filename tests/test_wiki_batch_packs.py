"""Regression tests for wiki/batch.py audit packs."""
import os
import stat
from pathlib import Path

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
