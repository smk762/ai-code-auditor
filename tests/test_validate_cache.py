import fcntl
import os
import time
from pathlib import Path

from auditor import validate_cache

DAY = 86400


def _entry(cache: Path, name: str, *, used_days_ago: float, size: int = 1000, now: float) -> Path:
    e = cache / name
    (e / "lib").mkdir(parents=True)
    (e / "lib" / "blob").write_bytes(b"x" * size)
    (e / ".ready").write_text("k")
    t = now - used_days_ago * DAY
    os.utime(e / ".ready", (t, t))
    (cache / f".{name}.lock").touch()
    (cache / f".{name}.txt").write_text("reqs")
    return e


def test_old_entries_go_and_recent_ones_stay(tmp_path: Path) -> None:
    now = time.time()
    old = _entry(tmp_path, "old-1", used_days_ago=10, now=now)
    new = _entry(tmp_path, "new-1", used_days_ago=1, now=now)
    r = validate_cache.evict(tmp_path, now=now, force=True, age_days=7, limit_bytes=10 ** 9)
    assert r["removed"] == ["old-1"] and not old.exists() and new.exists()
    assert not (tmp_path / ".old-1.txt").exists()
    assert (tmp_path / ".old-1.lock").exists()  # never unlinked: a waiter may hold it open


def test_over_the_size_cap_least_recently_used_go_first(tmp_path: Path) -> None:
    now = time.time()
    for name, days in (("a", 3), ("b", 2), ("c", 1)):
        _entry(tmp_path, name, used_days_ago=days, size=1000, now=now)
    r = validate_cache.evict(tmp_path, now=now, force=True, age_days=30, limit_bytes=2500)
    assert r["removed"] == ["a"] and r["kept_bytes"] <= 2500


def test_an_entry_in_use_or_used_this_hour_is_never_removed(tmp_path: Path) -> None:
    now = time.time()
    _entry(tmp_path, "hot", used_days_ago=0.01, now=now)  # used 15 minutes ago
    locked = _entry(tmp_path, "locked", used_days_ago=30, now=now)
    with open(tmp_path / ".locked.lock", "a") as fh:  # another request is building or using it
        fcntl.flock(fh, fcntl.LOCK_EX)
        r = validate_cache.evict(tmp_path, now=now, force=True, age_days=1, limit_bytes=0)
    assert r["removed"] == [] and locked.exists() and (tmp_path / "hot").exists()


def test_runs_at_most_once_an_hour(tmp_path: Path) -> None:
    now = time.time()
    _entry(tmp_path, "old", used_days_ago=30, now=now)
    (tmp_path / validate_cache.STAMP).touch()
    assert validate_cache.evict(tmp_path, now=now, age_days=7)["removed"] == []
    assert validate_cache.evict(tmp_path, now=now + 3700, age_days=7)["removed"] == ["old"]


def test_an_interrupted_removal_never_leaves_a_ready_entry(tmp_path: Path, monkeypatch) -> None:
    """The removal runs on a daemon thread, which dies with its process: whatever it leaves behind
    must read as an unfinished build (rebuilt on next use), never as a ready env with packages gone."""
    now = time.time()
    e = _entry(tmp_path, "repo-old", used_days_ago=30, now=now)

    def killed_part_way(path, ignore_errors=False):
        (Path(path) / "lib" / "blob").unlink()  # some of the env is gone, then the thread dies

    monkeypatch.setattr(validate_cache.shutil, "rmtree", killed_part_way)
    r = validate_cache.evict(tmp_path, now=now, force=True, age_days=7, limit_bytes=10 ** 9)

    assert r["removed"] == []  # not counted as removed: the entry is still there
    assert e.exists() and not (e / ".ready").exists()


def test_an_entry_reused_after_the_listing_is_never_removed(tmp_path: Path, monkeypatch) -> None:
    """Eviction lists entries with their last use, then walks gigabytes before it removes any. A
    validate_patch that reuses an entry in between stamps it and runs its tests from it without the
    lock. Removing it on the stale listing pulled the interpreter out from under a running test
    (2026-12-01: a run failed and the next call rebuilt the env). The last use is read again under
    the lock, just before removal."""
    now = time.time()
    stale = _entry(tmp_path, "reused", used_days_ago=30, now=now)
    real_size = validate_cache._size

    def size_then_reuse(path: Path) -> int:
        n = real_size(path)
        if path == stale:
            validate_cache.touch(stale)  # a request picks it up while the evictor is still measuring
        return n

    monkeypatch.setattr(validate_cache, "_size", size_then_reuse)
    r = validate_cache.evict(tmp_path, now=now, force=True, age_days=7, limit_bytes=0)
    assert r["removed"] == [] and (stale / ".ready").exists()


def _stale_venv(cache: Path, now: float) -> Path:
    e = _entry(cache, "proj-1", used_days_ago=2, now=now)
    (e / "bin").mkdir()
    (e / "bin" / "python").symlink_to("/usr/bin/python3")  # as a venv's is: never resolved
    return e


def test_every_test_process_restamps_the_env_it_runs_from(tmp_path: Path, monkeypatch) -> None:
    """A run stamps its env once when it gets it, then may run tests from it for over an hour
    (patched, base, flake rerun, repro). Each process restamps it, so eviction never reads it idle."""
    import subprocess

    from auditor import evidence, validate_node, validator

    now = time.time()
    cache = tmp_path / "cache"
    venv = _stale_venv(cache, now)
    root = tmp_path / "proj"
    root.mkdir()
    seen: list[float] = []

    def fake_run(cmd, **kw):
        seen.append(time.time() - (venv / ".ready").stat().st_mtime)
        return subprocess.CompletedProcess(cmd, 0, "1 passed", "")

    for mod in (validator, evidence):
        monkeypatch.setattr(mod, "proc_run", fake_run)
    validator._run_project_tests(root, venv / "bin" / "python", 30)
    os.utime(venv / ".ready", (now - 2 * DAY, now - 2 * DAY))
    evidence._pytest_run(root, venv / "bin" / "python", ["tests/test_x.py"], 30)
    assert len(seen) == 2 and all(age < 60 for age in seen)

    modules_entry = _entry(cache, "web-1", used_days_ago=2, now=now)
    (modules_entry / "node_modules").mkdir()
    (root / "node_modules").symlink_to(modules_entry / "node_modules", target_is_directory=True)
    validate_node._run(["true"], root, 30)
    assert time.time() - (modules_entry / ".ready").stat().st_mtime < 60
    r = validate_cache.evict(cache, now=time.time(), force=True, age_days=1, limit_bytes=10 ** 9)
    assert r["removed"] == []


def test_a_stamp_that_fails_is_logged_not_silent(tmp_path: Path, monkeypatch, caplog) -> None:
    e = _entry(tmp_path, "proj-1", used_days_ago=2, now=time.time())

    def refuse(*a, **k):
        raise PermissionError("not the owner")

    monkeypatch.setattr(validate_cache.os, "utime", refuse)
    with caplog.at_level("WARNING"):
        validate_cache.touch(e)
    assert "may read it as idle" in caplog.text
    caplog.clear()
    monkeypatch.undo()
    validate_cache.touch(tmp_path / "not-an-entry")  # missing .ready: nothing to protect, nothing logged
    assert caplog.text == ""


def test_a_relative_node_modules_link_stamps_the_entry_it_names(tmp_path: Path, monkeypatch) -> None:
    now = time.time()
    cache = tmp_path / "cache"
    entry = _entry(cache, "web-1", used_days_ago=2, now=now)
    (entry / "node_modules").mkdir()
    root = tmp_path / "proj"
    root.mkdir()
    (root / "node_modules").symlink_to(os.path.relpath(entry / "node_modules", root), target_is_directory=True)
    elsewhere = tmp_path / "a" / "b"
    elsewhere.mkdir(parents=True)
    monkeypatch.chdir(elsewhere)  # a relative target must not be read against the cwd
    validate_cache.touch_linked(root)
    assert time.time() - (entry / ".ready").stat().st_mtime < 60


def test_an_env_eviction_already_took_never_starts_a_test_process(tmp_path: Path, monkeypatch) -> None:
    """#291: eviction unlinks .ready first, then rmtree. A run holding that env's python must not start
    pytest in it: a dev run failing on half-deleted site-packages would read as fails-on-dev."""
    import subprocess

    from auditor import evidence, validate_node, validator

    now = time.time()
    cache = tmp_path / "cache"
    venv = _stale_venv(cache, now)
    (venv / ".ready").unlink()  # eviction's first step; the lock file stays
    root = tmp_path / "proj"
    root.mkdir()
    started: list[list[str]] = []

    def fake_run(cmd, **kw):
        started.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "1 passed", "")

    for mod in (validator, evidence):
        monkeypatch.setattr(mod, "proc_run", fake_run)
    outcome, res = validator._run_project_tests(root, venv / "bin" / "python", 30)
    assert outcome == "env_gap" and not res.passed and validate_cache.ENV_GONE in res.errors
    outcomes, tail, _ = evidence._pytest_run(root, venv / "bin" / "python", ["tests/test_x.py"], 30)
    assert outcomes == {} and tail == validate_cache.ENV_GONE

    entry = _entry(cache, "web-1", used_days_ago=2, now=now)
    (entry / "node_modules").mkdir()
    (root / "node_modules").symlink_to(entry / "node_modules", target_is_directory=True)
    (entry / ".ready").unlink()
    r = validate_node._run(["true"], root, 30)
    assert not r.passed and validate_node._env_gap_is_the_cause(root, "test", r.raw_output)  # skipped, not failed
    assert started == []


def test_a_venv_that_is_no_cache_entry_still_runs(tmp_path: Path) -> None:
    """No .ready and no lock beside it: not a cache entry (a system interpreter), so nothing is refused."""
    assert validate_cache.touch_venv(tmp_path / "usr" / "bin" / "python") is True
    assert validate_cache.touch_linked(tmp_path) is True  # no node_modules link at all


def test_a_reuse_between_the_last_check_and_the_removal_keeps_the_entry(tmp_path: Path, monkeypatch) -> None:
    """The narrower window: a run's touch() lands after the evictor's re-check under the lock but before
    the marker goes. The run then tests from the env, so it must not be removed."""
    now = time.time()
    e = _entry(tmp_path, "raced", used_days_ago=30, now=now)
    real_last_used = validate_cache._last_used

    def check_then_reuse(entry: Path) -> float:
        used = real_last_used(entry)
        validate_cache.touch(entry)  # a run stamps it right after the evictor read the old time
        return used

    monkeypatch.setattr(validate_cache, "_last_used", check_then_reuse)
    assert not validate_cache._remove(tmp_path, e, idle_before=now - 3600)
    assert (e / ".ready").exists() and (e / "lib" / "blob").exists()
    assert validate_cache.touch(e)


def test_a_touch_after_the_marker_is_taken_refuses_the_env(tmp_path: Path, monkeypatch) -> None:
    now = time.time()
    e = _entry(tmp_path, "taken", used_days_ago=30, now=now)
    seen = []
    monkeypatch.setattr(validate_cache.shutil, "rmtree", lambda p, ignore_errors=False: seen.append(
        validate_cache.touch(Path(p))))
    validate_cache._remove(tmp_path, e, idle_before=now - 3600)
    assert seen == [False]  # a run arriving mid-removal gets ENV_GONE rather than a half-deleted env


def _node_entry(cache_dir):
    modules = cache_dir / "proj-abc/node_modules"
    modules.mkdir(parents=True)
    (modules.parent / ".ready").write_text("package-lock.json")
    (cache_dir / ".proj-abc.lock").write_text("")
    return modules


def test_a_look_alike_outside_the_install_cache_is_not_a_cache_entry(tmp_path):
    """pack-ai-code-auditor-201deb68c4: the markers are files a patch can commit to its own tree, and they were
    all that was checked, so a confined run could be given a directory that only looked like a cache entry."""
    from auditor import validate_cache

    assert not validate_cache.is_cache_modules(_node_entry(tmp_path / "tree/vendor"))
    assert not validate_cache.is_cache_modules(tmp_path / "tree/gone/node_modules")


def test_only_an_entry_directly_in_a_cache_this_process_installed_into_counts(tmp_path):
    from auditor import validate_cache

    forged = _node_entry(tmp_path / "tree/vendor")
    real = _node_entry(tmp_path / "cache")
    validate_cache.register_root(tmp_path / "cache")
    assert validate_cache.is_cache_modules(real) and not validate_cache.is_cache_modules(forged)
    deeper = _node_entry(tmp_path / "cache/proj-abc/node_modules/pkg")  # inside the cache, not an entry of it
    assert not validate_cache.is_cache_modules(deeper)
    link = tmp_path / "tree/node_modules"
    link.symlink_to(real)  # the link itself is not the entry; fs_paths passes its resolved target
    assert not validate_cache.is_cache_modules(link) and validate_cache.is_cache_modules(link.resolve())


def test_cache_markers_are_read_only_inside_the_entry(tmp_path: Path) -> None:
    # pack-ai-code-auditor-d4cf99f1b4
    from auditor import validate_cache

    real = _node_entry(tmp_path / "cache")
    validate_cache.register_root(tmp_path / "cache")
    assert validate_cache.is_cache_modules(real)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".ready").write_text("k")
    fake = tmp_path / "cache" / "proj-abc" / "node_modules"
    # a marker reached through a symlink out of the entry is not this entry's .ready
    (tmp_path / "cache" / "proj-abc" / ".ready").unlink()
    (tmp_path / "cache" / "proj-abc" / ".ready").symlink_to(outside / ".ready")
    assert not validate_cache.is_cache_modules(fake)
