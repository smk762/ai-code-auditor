"""netns.fs_paths: what a confined run may read. The project tree is the patch's, so nothing in it may
open up a directory the confinement keeps out (the real HOME, the auditor's checkout)."""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from auditor import netns, validate_cache


@pytest.mark.parametrize("target", ["home/.ssh", "home/proj/node_modules", "elsewhere/secrets"])
def test_a_node_modules_link_out_of_bounds_is_not_made_readable(tmp_path, monkeypatch, target):
    home = tmp_path / "home"
    monkeypatch.setattr(netns, "_never_readable", lambda: [home.resolve()])
    (tmp_path / target).mkdir(parents=True)
    (tmp_path / "tree").mkdir()
    (tmp_path / "tree/node_modules").symlink_to(tmp_path / target, target_is_directory=True)
    ro, rw = netns.fs_paths(tmp_path / "tree", [sys.executable])
    out_of_bounds = (tmp_path / target).resolve()
    # What a grant opens is where it leads, so a link counts as its target: the target itself, or a directory that holds
    # it. The one exception is the system temp dir, granted to a run with no tripwire, which holds all of tmp_path.
    temp = Path(tempfile.gettempdir()).resolve()
    exposing = [p for p in ro + rw if out_of_bounds.is_relative_to(Path(p).resolve()) and Path(p).resolve() != temp]
    assert exposing == []


def cache_entry(cache_dir):
    """A finished validate_node install: ``<cache>/<entry>/node_modules``, ``.ready`` and its lock."""
    modules = cache_dir / "proj-abc/node_modules"
    modules.mkdir(parents=True)
    (modules.parent / ".ready").write_text("package-lock.json")
    (cache_dir / ".proj-abc.lock").write_text("")
    validate_cache.register_root(cache_dir)  # as ensure_node_modules does for the cache it installs into
    return modules


def test_the_cache_node_modules_link_stays_readable(tmp_path, monkeypatch):
    monkeypatch.setattr(netns, "_never_readable", lambda: [(tmp_path / "home").resolve()])
    cache = cache_entry(tmp_path / "cache")
    (tmp_path / "tree").mkdir()
    (tmp_path / "tree/node_modules").symlink_to(cache, target_is_directory=True)
    ro, rw = netns.fs_paths(tmp_path / "tree", [sys.executable])
    assert str(cache.resolve()) in ro and str(cache.resolve()) not in rw


@pytest.mark.parametrize("holder", ["home", "."])
def test_a_tree_that_is_or_holds_home_is_not_made_writable(tmp_path, monkeypatch, holder):
    home = tmp_path / "home"
    (home / "proj").mkdir(parents=True)
    monkeypatch.setattr(netns, "_never_readable", lambda: [home.resolve()])
    ro, rw = netns.fs_paths(tmp_path / holder, [sys.executable])
    assert str((tmp_path / holder).resolve()) not in ro + rw


def test_a_temp_dir_holding_home_is_not_made_writable(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(netns, "_never_readable", lambda: [home.resolve()])
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    (tmp_path / "tree").mkdir()
    _ro, rw = netns.fs_paths(tmp_path / "tree", [sys.executable])
    assert str((tmp_path / "tree").resolve()) in rw and str(tmp_path.resolve()) not in rw
    assert str(home.resolve()) not in rw
    assert not any(Path(entry) == home.resolve() or Path(entry) in home.resolve().parents for entry in rw)


def test_the_fs_probe_never_reads_a_plain_permission_error_as_confinement(monkeypatch) -> None:
    """The directory the probe tests with must be readable before Landlock: an EACCES it always had
    (an unreadable /root, a locked-down install dir) isn't proof Landlock confines (#a3c380c32e)."""
    import os

    here = os.path.realpath(os.path.dirname(os.path.abspath(netns.__file__)))
    real_listdir = os.listdir

    def listdir(p):
        if os.path.realpath(p) == here:
            raise PermissionError(13, "Permission denied", p)  # unreadable whatever Landlock does
        return real_listdir(p)

    class Failed(Exception):
        pass

    def fail(msg: str) -> None:
        raise Failed(msg)

    monkeypatch.setattr(netns, "_landlock", lambda ro, rw: None)  # no real Landlock: nothing is confined
    monkeypatch.setattr(netns, "_fail", fail)
    monkeypatch.setattr(netns.os, "listdir", listdir)
    with pytest.raises(Failed):
        netns._probe_fs()


def test_setup_failed_logs_the_redacted_reason_not_the_host_path(caplog) -> None:
    why = netns.setup_failed(
        netns.EXIT_SETUP_FAILED,
        "ai-audit-netns: cannot enter /home/auditor/secret-project\n",
    )
    assert "/home/auditor" not in why
    assert "secret-project" in why
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "/home/auditor" not in logged
    assert "secret-project" in logged


def test_main_rejects_separator_as_ro_value() -> None:
    netns_script = sys.modules["auditor.netns"].__file__
    res = subprocess.run([sys.executable, "-I", netns_script, "--ro", "--", "--", "echo", "hello"], capture_output=True)
    assert res.returncode != 0
    assert b"usage" in res.stderr
