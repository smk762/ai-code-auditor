"""atomic_write_text is durable, not only atomic (pack a22b3ee7f4)."""
from __future__ import annotations

import builtins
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


def _failing_dir_fsync(monkeypatch, fail_first: int = 10**9) -> dict[str, int]:
    """Make cortex's ``fsync_dir`` raise as 0.23 does on a sick disk, for its first *fail_first* calls."""
    import errno

    import argus_cortex.fs as cortex_fs

    calls = {"n": 0}
    real = cortex_fs.fsync_dir

    def flaky(directory):
        calls["n"] += 1
        if calls["n"] <= fail_first:
            raise OSError(errno.EIO, "Input/output error")
        real(directory)

    monkeypatch.setattr(cortex_fs, "fsync_dir", flaky)
    return calls


def test_a_directory_fsync_that_failed_is_retried_on_the_next_append(tmp_path: Path, monkeypatch, caplog) -> None:
    """The creating call can fsync the bytes and then fail the directory fsync. The row is in the file, so the
    call returns (a raise would read as "not appended" and a retry would write it twice, #1473) with a warning,
    and a later append makes the name durable instead of skipping the directory because the file exists."""
    calls = _failing_dir_fsync(monkeypatch, fail_first=1)
    log = tmp_path / "h.jsonl"
    with caplog.at_level("WARNING", logger="auditor.fsutil"):
        fsutil.append_line(log, '{"a": 1}')
    assert log.read_text() == '{"a": 1}\n'
    assert any("could not be fsynced" in r.getMessage() for r in caplog.records)
    fsutil.append_line(log, '{"b": 2}')
    assert calls["n"] == 2
    assert log.read_text() == '{"a": 1}\n{"b": 2}\n'
    fsutil.append_line(log, '{"c": 3}')
    assert calls["n"] == 2  # the directory is synced now


def test_a_replace_whose_directory_fsync_fails_is_not_reported_as_unwritten(tmp_path: Path, monkeypatch, caplog) -> None:
    """The rename has happened, so readers already see the new text: raising would tell the caller nothing was
    written (#1473). A failure before the rename still raises and leaves the old file."""
    target = tmp_path / "report.json"
    target.write_text("old")
    calls = _failing_dir_fsync(monkeypatch)
    with caplog.at_level("WARNING", logger="auditor.fsutil"):
        fsutil.atomic_write_text(target, "new")
    assert target.read_text() == "new"
    assert calls["n"] == 1
    assert any("could not be fsynced" in r.getMessage() for r in caplog.records)
    assert [p.name for p in tmp_path.iterdir()] == ["report.json"]

    def no_replace(_src, _dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", no_replace)
    try:
        fsutil.atomic_write_text(target, "newer")
    except OSError:
        pass
    else:
        raise AssertionError("a failed replace must raise")
    assert target.read_text() == "new"


def test_a_saved_merge_state_whose_directory_fsync_fails_is_saved(tmp_path: Path, monkeypatch) -> None:
    """``update_state`` must not raise for a change that is on disk: its caller would treat a recorded merge
    as not recorded (#1473)."""
    from auditor import merge_state

    path = tmp_path / "merge_poll.json"
    merge_state.save_state(path, {"repos": {}, "pending": {}, "audited": {}})
    calls = _failing_dir_fsync(monkeypatch)
    assert merge_state.update_state(path, lambda st: st["pending"].setdefault("a", {"sha": "1"})) == {"sha": "1"}
    assert calls["n"] == 1
    assert merge_state.load_state(path, strict=True)["pending"] == {"a": {"sha": "1"}}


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


def test_the_umask_is_read_directly_when_proc_has_no_umask_line(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-7ffd2b317c: without a ``Umask:`` line in /proc/self/status (kernels before 4.7,
    non-Linux), the mode came from a hardcoded 0o644, so a host running under umask 077 published its reports,
    packs and wiki pages world-readable. The umask is now read from the process itself."""
    real_open = builtins.open

    def no_proc_status(file, *args, **kwargs):
        if str(file) == "/proc/self/status":
            raise FileNotFoundError(2, "No such file or directory", file)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", no_proc_status)
    old = os.umask(0o077)
    try:
        fsutil.atomic_write_text(tmp_path / "private.json", "{}")
        assert os.umask(0o077) == 0o077  # reading it left the process umask alone
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "private.json").stat().st_mode) == 0o600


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
