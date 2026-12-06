"""netns.fs_paths: what a confined run may read. The project tree is the patch's, so nothing in it may
open up a directory the confinement keeps out (the real HOME, the auditor's checkout)."""
from __future__ import annotations

import sys

import pytest

from auditor import netns


@pytest.mark.parametrize("target", ["home/.ssh", "home/proj/node_modules", "elsewhere/secrets"])
def test_a_node_modules_link_out_of_bounds_is_not_made_readable(tmp_path, monkeypatch, target):
    home = tmp_path / "home"
    monkeypatch.setattr(netns, "_never_readable", lambda: [home.resolve()])
    (tmp_path / target).mkdir(parents=True)
    (tmp_path / "tree").mkdir()
    (tmp_path / "tree/node_modules").symlink_to(tmp_path / target, target_is_directory=True)
    ro, rw = netns.fs_paths(tmp_path / "tree", [sys.executable])
    assert str((tmp_path / target).resolve()) not in ro + rw


def cache_entry(cache_dir):
    """A finished validate_node install: ``<cache>/<entry>/node_modules``, ``.ready`` and its lock."""
    modules = cache_dir / "proj-abc/node_modules"
    modules.mkdir(parents=True)
    (modules.parent / ".ready").write_text("package-lock.json")
    (cache_dir / ".proj-abc.lock").write_text("")
    return modules


def test_the_cache_node_modules_link_stays_readable(tmp_path, monkeypatch):
    monkeypatch.setattr(netns, "_never_readable", lambda: [(tmp_path / "home").resolve()])
    cache = cache_entry(tmp_path / "cache")
    (tmp_path / "tree").mkdir()
    (tmp_path / "tree/node_modules").symlink_to(cache, target_is_directory=True)
    ro, rw = netns.fs_paths(tmp_path / "tree", [sys.executable])
    assert str(cache.resolve()) in ro and str(cache.resolve()) not in rw
