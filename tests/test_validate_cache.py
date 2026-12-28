import fcntl
import os
import time
from pathlib import Path

import pytest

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
    assert seen and not any(seen)  # a run arriving mid-removal gets ENV_GONE rather than a half-deleted env


def test_a_stamp_that_lands_after_eviction_took_the_marker_refuses_the_env(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-6a52e5e6bc: eviction takes ``.ready`` out of the entry (renames it) before its
    ``rmtree``, so a stamp that succeeds while that happens says nothing: the entry is being emptied. touch()
    must refuse the env then, or the run starts a test process inside one that is being deleted (#291)."""
    now = time.time()
    e = _entry(tmp_path, "raced", used_days_ago=30, now=now)
    (e / "bin").mkdir()
    (e / "bin" / "python").symlink_to("/usr/bin/python3")
    real_utime = validate_cache.os.utime
    taken: list[bool] = []

    def utime_then_evict(path, *a, **kw):  # the stamp succeeds, then eviction's rename lands on that marker
        real_utime(path, *a, **kw)
        if not taken:
            taken.append(True)
            marker = Path(path)
            marker.with_name(".ready.evicting-0").write_bytes(marker.read_bytes())
            marker.unlink()

    monkeypatch.setattr(validate_cache.os, "utime", utime_then_evict)
    assert validate_cache.touch(e) is False
    assert validate_cache.touch_venv(e / "bin" / "python") is False  # so a run's tests don't run from it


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


# ── pip's download cache (#1295) ────────────────────────────────────────────────────────────────────────────

def _download(cache: Path, name: str, *, hours_ago: float, size: int = 1000, now: float) -> Path:
    f = cache / "http-v2" / name[0] / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"x" * size)
    t = now - hours_ago * 3600
    os.utime(f, (t, t))
    return f


def test_the_oldest_downloads_go_until_the_cache_is_under_its_limit(tmp_path: Path) -> None:
    now = time.time() + 5                                # the files' status times are this test's start
    old, mid, new = (_download(tmp_path, n, hours_ago=h, now=now) for n, h in (("a", 72), ("b", 48), ("c", 24)))
    assert validate_cache.trim_downloads(tmp_path, limit_bytes=3000, now=now + 2 * 3600) == 0   # under it: untouched
    assert validate_cache.trim_downloads(tmp_path, limit_bytes=1500, now=now + 2 * 3600) == 2000
    assert not old.exists() and not mid.exists() and new.exists()
    assert old.parent.is_dir()                           # directories stay: pip may be writing into one


def test_a_download_written_this_hour_stays_whatever_the_limit(tmp_path: Path) -> None:
    now = time.time() + 5
    fresh = _download(tmp_path, "fresh", hours_ago=0.2, now=now)   # an install that is running wrote it
    assert validate_cache.trim_downloads(tmp_path, limit_bytes=0, now=now) == 0 and fresh.exists()


def test_a_file_dated_in_the_future_or_the_past_is_aged_by_when_it_was_really_written(tmp_path: Path) -> None:
    """Build code runs with this cache writable. A time it sets can't keep its file past the limit: the status
    time, which it can't set, is the other bound."""
    now = time.time() + 5
    planted = _download(tmp_path, "planted", hours_ago=-10 * 24, now=now)   # mtime ten days ahead
    assert validate_cache.trim_downloads(tmp_path, limit_bytes=0, now=now) == 0           # written this hour
    assert validate_cache.trim_downloads(tmp_path, limit_bytes=0, now=now + 2 * 3600) == 1000 and not planted.exists()


def test_trimming_follows_no_link_out_of_the_cache(tmp_path: Path) -> None:
    now = time.time() + 5
    outside = tmp_path / "outside"
    outside.mkdir()
    kept = outside / "keep.bin"
    kept.write_bytes(b"x" * 5000)
    os.utime(kept, (now - 90 * DAY, now - 90 * DAY))
    cache = tmp_path / "cache"
    _download(cache, "a", hours_ago=72, now=now)
    (cache / "dirlink").symlink_to(outside, target_is_directory=True)
    (cache / "filelink").symlink_to(kept)
    validate_cache.trim_downloads(cache, limit_bytes=0, now=now + 2 * 3600)
    assert kept.read_bytes() == b"x" * 5000 and not (cache / "filelink").is_symlink()   # the link went, not its target
    link = tmp_path / "linked-cache"
    link.symlink_to(outside, target_is_directory=True)
    assert validate_cache.trim_downloads(link, limit_bytes=0, now=now + 2 * 3600) == 0 and kept.exists()


def test_a_directory_swapped_for_a_link_mid_trim_deletes_nothing_outside(tmp_path: Path, monkeypatch) -> None:
    """Build code runs with this cache writable while the trim, which is not confined, works through its list. A
    directory it lists and then finds replaced by a link is not entered: the file of the same name beyond the link
    stays."""
    now = time.time() + 5
    outside = tmp_path / "outside"
    (outside / "v").mkdir(parents=True)
    kept = outside / "v" / "victim"
    kept.write_bytes(b"x" * 5000)
    cache = tmp_path / "cache"
    first = _download(cache, "a", hours_ago=72, now=now)
    _download(cache, "victim", hours_ago=48, now=now)      # cache/http-v2/v/victim, listed before the swap
    real_unlink = os.unlink
    swapped: list[bool] = []

    def unlink_then_swap(path, **kw) -> None:
        real_unlink(path, **kw)
        if not swapped:                                    # after the first file went: http-v2 becomes a link
            swapped.append(True)
            (cache / "http-v2").rename(cache / "moved")
            (cache / "http-v2").symlink_to(outside, target_is_directory=True)

    monkeypatch.setattr(validate_cache.os, "unlink", unlink_then_swap)
    assert validate_cache.trim_downloads(cache, limit_bytes=0, now=now + 2 * 3600) == 1000
    assert swapped and not first.exists()
    assert kept.read_bytes() == b"x" * 5000


def test_eviction_trims_pips_cache_to_its_own_limit_and_never_counts_it_as_an_entry(tmp_path: Path, set_limits) -> None:
    now = time.time() + 5
    set_limits({"validate.pip_cache_max_gb": 1500 / 1024 ** 3})
    env = _entry(tmp_path, "env-1", used_days_ago=1, size=1000, now=now)
    old = _download(tmp_path / validate_cache.PIP_CACHE, "a", hours_ago=72, now=now)
    new = _download(tmp_path / validate_cache.PIP_CACHE, "b", hours_ago=24, now=now)
    r = validate_cache.evict(tmp_path, now=now + 2 * 3600, force=True, age_days=30, limit_bytes=10 ** 9)
    assert r["downloads_freed_bytes"] == 1000 and not old.exists() and new.exists()
    assert r["removed"] == [] and env.exists() and r["kept_bytes"] == 1000 + len("k")   # the env alone
    # a node_modules cache has no pip cache: nothing to trim, nothing raised
    assert validate_cache.evict(tmp_path / "none", now=now, force=True)["removed"] == []


def test_every_evict_result_carries_the_documented_keys(tmp_path: Path) -> None:
    """The docstring promises ``downloads_freed_bytes`` always. Both early returns -- a cache_dir that is not a
    directory, and a stamp touched less than MIN_IDLE_S ago (the repeated-build case) -- used to omit it, so a
    caller reading the key raised KeyError."""
    now = time.time()
    assert validate_cache.evict(tmp_path / "none", now=now) == {
        "removed": [], "freed_bytes": 0, "kept_bytes": 0, "downloads_freed_bytes": 0}
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / validate_cache.STAMP).touch()
    throttled = validate_cache.evict(cache, now=now)
    assert throttled["downloads_freed_bytes"] == 0 and throttled["removed"] == []


def test_a_stamp_and_the_ready_check_follow_no_link(tmp_path: Path) -> None:
    now = time.time()
    e = _entry(tmp_path / "cache", "proj-1", used_days_ago=2, now=now)
    assert validate_cache.is_ready(e)
    outside = tmp_path / "outside"
    outside.write_text("kept")
    os.utime(outside, (now - DAY, now - DAY))
    (e / ".ready").unlink()
    (e / ".ready").symlink_to(outside)
    assert validate_cache.touch(e) is True
    assert abs(outside.stat().st_mtime - (now - DAY)) < 1
    assert not validate_cache.is_ready(e)


def test_an_env_a_build_is_on_record_for_is_not_ready(tmp_path: Path) -> None:
    e = _entry(tmp_path, "proj-1", used_days_ago=1, now=time.time())
    validate_cache.begin_build(e)
    assert not validate_cache.is_ready(e)
    validate_cache.mark_ready(e, "k")
    assert validate_cache.is_ready(e) and (e / ".ready").read_text() == "k"


def test_what_an_env_holds_never_keeps_it_from_eviction(tmp_path: Path) -> None:
    """A read-only or unreadable directory, something at the name its marker was moved to, or a last use in the
    future. A link to a directory outside is removed as a link: what it leads to keeps its mode."""
    now = time.time()
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    outside.chmod(0o555)
    unreadable = _entry(tmp_path, "unreadable", used_days_ago=10, now=now)
    (unreadable / "a" / "b").mkdir(parents=True)
    (unreadable / "a" / "b" / "f").write_text("x")
    (unreadable / "a" / "link").symlink_to(outside)
    (unreadable / "a" / "b").chmod(0)
    (unreadable / "a").chmod(0)
    read_only = _entry(tmp_path, "read-only", used_days_ago=10, now=now)
    (read_only / "lib").chmod(0o555)
    read_only.chmod(0o555)
    taken = _entry(tmp_path, "taken", used_days_ago=10, now=now)
    (taken / ".ready.evicting" / "x").mkdir(parents=True)
    future = _entry(tmp_path, "future", used_days_ago=-1000, now=now)
    validate_cache.begin_build(future)
    r = validate_cache.evict(tmp_path, now=now + 10 * DAY, force=True, age_days=7, limit_bytes=10 ** 9)
    assert sorted(r["removed"]) == ["future", "read-only", "taken", "unreadable"]
    assert not any(e.exists() for e in (read_only, taken, future, unreadable))
    assert outside.stat().st_mode & 0o777 == 0o555
    assert not (tmp_path / ".future.building").exists()


def test_an_env_gone_since_the_listing_counts_as_removed(tmp_path: Path, monkeypatch) -> None:
    """A rebuild that fails removes its env while eviction is still measuring. Counted as still there, it would cost
    the next env in line its place."""
    import shutil

    now = time.time()
    gone, kept, last = (_entry(tmp_path, name, used_days_ago=days, now=now)
                        for name, days in (("gone", 5), ("kept", 4), ("last", 3)))
    validate_cache.begin_build(gone)
    size = sum(p.stat().st_size for p in kept.rglob("*") if p.is_file())
    walk = os.walk

    def walk_then_gone(path, *a, **k):   # how eviction measures an env; the last one listed is measured last
        if path == last:
            shutil.rmtree(gone)
        return walk(path, *a, **k)

    monkeypatch.setattr(validate_cache.os, "walk", walk_then_gone)
    r = validate_cache.evict(tmp_path, now=now, force=True, age_days=30, limit_bytes=2 * size)
    assert r["removed"] == ["gone"] and kept.exists() and last.exists()
    assert not (tmp_path / ".gone.building").exists()


def test_an_envs_config_is_read_only_from_a_plain_file_of_its_own(tmp_path: Path) -> None:
    from auditor import validate_base_cache, validator

    venv = tmp_path / "env"
    (venv / "lib" / "python3.12" / "site-packages" / "six-1.0.dist-info").mkdir(parents=True)
    python, cfg = venv / "bin" / "python", venv / "pyvenv.cfg"
    cfg.write_text("version = 3.12.4\n")
    assert validator.venv_python_version(python) == "3.12.4" and validate_base_cache.env_identity(python)

    def refused() -> bool:
        return validator.venv_python_version(python) == "" and validate_base_cache.env_identity(python) == ""

    (tmp_path / "outside").write_text("version = 3.12.4\n")
    cfg.unlink()
    cfg.symlink_to(tmp_path / "outside")
    assert refused()
    cfg.unlink()
    cfg.write_text("version = 3.12.4\n" + "#" * 70000)
    assert refused()
    cfg.write_bytes(b"version = 3.12.4\n\xff")
    assert refused()
    cfg.unlink()
    cfg.mkdir()
    before = len(os.listdir("/proc/self/fd"))
    assert all(refused() for _ in range(20))
    assert len(os.listdir("/proc/self/fd")) - before < 20   # each refusal closed its descriptor
    cfg.rmdir()
    os.mkfifo(cfg)   # last: a read that waits for a writer would hang here
    assert refused()


def test_mark_ready_leaves_no_partial_marker_or_temp_file_on_write_failure(tmp_path: Path, monkeypatch) -> None:
    """When writing, fsyncing, or wrapping the descriptor fails, neither .ready nor the temp file is left behind."""
    import pytest

    entry = tmp_path / "proj-1"
    entry.mkdir()
    validate_cache.begin_build(entry)
    real_fdopen = os.fdopen

    class FailingWriter:
        def __init__(self, fh):
            self._fh = fh

        def write(self, _text: str) -> int:
            self._fh.write("part")
            self._fh.flush()
            raise OSError("no space left on device")

        def flush(self) -> None:
            self._fh.flush()

        def fileno(self) -> int:
            return self._fh.fileno()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self._fh.__exit__(*exc)

    monkeypatch.setattr(validate_cache.os, "fdopen", lambda fd, *a, **k: FailingWriter(real_fdopen(fd, *a, **k)))
    with pytest.raises(OSError, match="no space left on device"):
        validate_cache.mark_ready(entry, "key-123")
    assert not os.path.lexists(entry / ".ready")
    assert list(entry.iterdir()) == []
    assert not validate_cache.is_ready(entry)
    assert (tmp_path / ".proj-1.building").exists()

    def failing_fdopen(fd, *a, **k):
        os.close(fd)
        raise OSError("fdopen failed")

    monkeypatch.setattr(validate_cache.os, "fdopen", failing_fdopen)
    with pytest.raises(OSError, match="fdopen failed"):
        validate_cache.mark_ready(entry, "key-123")
    assert not os.path.lexists(entry / ".ready")
    assert list(entry.iterdir()) == []
    assert (tmp_path / ".proj-1.building").exists()

    monkeypatch.setattr(validate_cache.os, "fdopen", real_fdopen)

    def failing_fsync(_fd: int) -> None:
        raise OSError("fsync failed")

    monkeypatch.setattr(validate_cache.os, "fsync", failing_fsync)
    with pytest.raises(OSError, match="fsync failed"):
        validate_cache.mark_ready(entry, "key-123")
    assert not os.path.lexists(entry / ".ready")
    assert list(entry.iterdir()) == []
    assert (tmp_path / ".proj-1.building").exists()

    monkeypatch.undo()
    outside = tmp_path / "outside"
    outside.write_text("kept")
    (entry / ".ready").symlink_to(outside)
    fsynced: list[int] = []
    real_fsync = os.fsync
    monkeypatch.setattr(validate_cache.os, "fsync", lambda fd: (fsynced.append(fd), real_fsync(fd)))
    validate_cache.mark_ready(entry, "key-123")
    assert fsynced
    assert outside.read_text() == "kept"
    assert (entry / ".ready").is_file() and not (entry / ".ready").is_symlink()
    assert (entry / ".ready").read_text(encoding="utf-8") == "key-123"
    assert [p.name for p in entry.iterdir()] == [".ready"]
    assert not (tmp_path / ".proj-1.building").exists()
    assert validate_cache.is_ready(entry)


def test_a_non_utf8_pyvenv_cfg_is_an_oserror(tmp_path: Path) -> None:
    """A malformed pyvenv.cfg is unreadable config, reported as OSError like a link or an oversized file.
    UnicodeDecodeError is a ValueError, so it would escape a caller that only catches OSError."""
    venv = tmp_path / "env"
    venv.mkdir()
    (venv / "pyvenv.cfg").write_bytes(b"version = 3.12.4\n\xff")
    with pytest.raises(OSError, match="not valid UTF-8"):
        validate_cache.read_venv_config(venv)
