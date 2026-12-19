"""atomic_write_text is durable, not only atomic (pack a22b3ee7f4)."""
from __future__ import annotations

import os
import stat
from pathlib import Path

from auditor import fsutil


def test_data_is_fsynced_before_the_rename_and_the_dir_after(tmp_path: Path, monkeypatch) -> None:
    events: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        events.append("fsync-dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "fsync-file")
        real_fsync(fd)

    def replace(src, dst):
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(fsutil.os, "fsync", fsync)
    monkeypatch.setattr(fsutil.os, "replace", replace)
    target = tmp_path / "state.json"
    target.write_text("old")
    fsutil.atomic_write_text(target, '{"new": true}\n')
    assert target.read_text() == '{"new": true}\n'
    assert events == ["fsync-file", "replace", "fsync-dir"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]


def test_append_line_ends_a_row_cut_short_before_appending(tmp_path: Path) -> None:
    log = tmp_path / "h.jsonl"
    fsutil.append_line(log, '{"a": 1}')  # a new file: no leading newline
    log.write_bytes(log.read_bytes() + b'{"b": ')  # a crash mid-append
    fsutil.append_line(log, '{"c": 3}\n')
    assert log.read_text().splitlines() == ['{"a": 1}', '{"b": ', '{"c": 3}']


def test_creating_a_file_fsyncs_the_parent_directory(tmp_path: Path, monkeypatch) -> None:
    """A file fsync does not persist a new directory entry. After the first append returns, a power loss can
    drop that row unless the parent directory was fsynced too."""
    events: list[str] = []
    real_fsync = os.fsync

    def fsync(fd):
        events.append("fsync-dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "fsync-file")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    log = tmp_path / "h.jsonl"
    fsutil.append_line(log, '{"a": 1}')
    assert log.read_text() == '{"a": 1}\n'
    assert events == ["fsync-file", "fsync-dir"]

    events.clear()
    fsutil.append_line(log, '{"b": 2}')
    assert log.read_text() == '{"a": 1}\n{"b": 2}\n'
    assert events == ["fsync-file"]


def test_a_directory_fsync_that_failed_is_retried_on_the_next_append(tmp_path: Path, monkeypatch) -> None:
    """The creating call can fsync the bytes and then fail before the directory fsync. The file exists, so a
    later append that skipped the directory would return while a power loss could still drop every row."""
    import argus_cortex.fs as cortex_fs

    calls = {"n": 0}
    real = cortex_fs.fsync_dir

    def flaky(directory):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk")
        real(directory)

    monkeypatch.setattr(cortex_fs, "fsync_dir", flaky)
    fsutil._dir_synced.clear()  # a reused inode from an earlier test must not skip this retry
    log = tmp_path / "h.jsonl"
    try:
        fsutil.append_line(log, '{"a": 1}')
    except OSError:
        pass
    else:
        raise AssertionError("a directory fsync failure must surface")
    fsutil.append_line(log, '{"b": 2}')
    assert calls["n"] == 2
    assert log.read_text() == '{"a": 1}\n{"b": 2}\n'


def test_a_new_file_gets_the_mode_a_plain_open_gives_it(tmp_path: Path) -> None:
    """cortex's write_atomic leaves a new file 0o600 unless told otherwise; reports, packs and wiki pages written
    through atomic_write_text are read by other processes, so they keep 0o666 less the umask (#771)."""
    old = os.umask(0o022)
    try:
        fsutil.atomic_write_text(tmp_path / "report.json", "{}")
        os.umask(0o027)
        fsutil.atomic_write_text(tmp_path / "narrow.json", "{}")
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "report.json").stat().st_mode) == 0o644
    assert stat.S_IMODE((tmp_path / "narrow.json").stat().st_mode) == 0o640


def test_an_explicit_mode_is_never_widened_while_written(tmp_path: Path, monkeypatch) -> None:
    seen: list[int] = []
    real_replace = os.replace

    def replace(src, dst):
        seen.append(stat.S_IMODE(os.stat(src).st_mode))
        real_replace(src, dst)

    monkeypatch.setattr(fsutil.os, "replace", replace)
    target = tmp_path / "token"
    fsutil.atomic_write_text(target, "secret", mode=0o600)
    assert seen == [0o600]
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert target.read_text() == "secret"
