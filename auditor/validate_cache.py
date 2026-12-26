"""Eviction for validate_patch's cached test environments (Python venvs, npm node_modules).

Each entry is ``<cache_dir>/repo-<hash>/`` (:data:`ENV_PREFIX`) with a ``.ready`` marker once built, a lock file
``<cache_dir>/.<entry>.lock`` held while it is built or used (never deleted, see :func:`_remove`),
and sometimes ``.<entry>.txt``. ``.<entry>.building`` is there while a Python env is built, and stays when
that build doesn't finish: the env is then not ready whatever it holds (:func:`is_ready`).
``.ready``'s mtime is the entry's last use: ``touch`` on every reuse, and ``touch_venv`` /
``touch_linked`` again before each test process a run starts from it, so a run that keeps an env
busy longer than an hour still reads as using it. After a build,
``evict`` removes entries unused for ``max_age_days``, then the least recently used until the
cache is under ``max_bytes``. It never removes an entry used in the last hour or one whose lock
another process holds, rechecking the last use under that lock (a run reuses an entry, then tests from it
without the lock), and it runs at most once an hour per cache. An entry loses its ``.ready``
before anything else is deleted, so an interrupted removal is never reused as a built env.

The download cache the builds share (``<cache_dir>/.pip-cache-cpu``) is no entry and has its own limit,
``validate.pip_cache_max_gb``: the same pass deletes its oldest files until it is under it
(:func:`trim_downloads`). Only an install step that runs no build code writes or reads it (the CPU torch step);
every other install has a pip cache of its own, removed with its build's scratch directory."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import logging
import os
import secrets
import shutil
import stat
import time
from pathlib import Path

from argus_cortex.fs import PathRefused, safe_join

logger = logging.getLogger(__name__)

MIN_IDLE_S = 3600
# Every entry's name starts with this, whatever directory asked for it: its hash holds all that tells two envs apart, and
# a readiness check (``tree/``) and a validation (``repo/``) of one commit then share one env.
ENV_PREFIX = "repo"
STAMP = ".last-eviction"


def max_age_days() -> float:
    """``validate.cache_max_age_days`` in config/limits.yaml."""
    from auditor import limits  # lazily: auditor.structure's child imports this module with no packages

    return limits.number("validate.cache_max_age_days")


def max_bytes() -> int:
    """``validate.cache_max_gb`` in config/limits.yaml, in bytes."""
    from auditor import limits

    return int(limits.number("validate.cache_max_gb") * 1024 ** 3)


def pip_cache_max_bytes() -> int:
    """``validate.pip_cache_max_gb`` in config/limits.yaml, in bytes."""
    from auditor import limits

    return int(limits.number("validate.pip_cache_max_gb") * 1024 ** 3)


# In the venv cache dir, for validator.ensure_test_venv's CPU torch step alone. Not ".pip-cache", which every
# install wrote before: nothing left there is read again.
PIP_CACHE = ".pip-cache-cpu"
ENV_GONE = "the cached test env was evicted while this run was using it, so its tests did not run; validate again"


_roots: set[Path] = set()


def register_root(cache_dir: Path) -> None:
    """Record *cache_dir* as a cache this process installs ``node_modules`` into (``ensure_node_modules`` calls
    it), so :func:`is_cache_modules` can tell its entries from a look-alike directory."""
    _roots.add(Path(cache_dir).resolve())


def is_cache_modules(path: Path) -> bool:
    """Whether *path* is the ``node_modules`` of a finished ``validate_node.ensure_node_modules`` cache entry (its
    ``.ready`` marker written, its lock file beside it): the only ``node_modules`` link a confined run
    may read through (``netns.fs_paths``).

    The entry must sit directly in a cache this process installed into (:func:`register_root`), and *path* must be
    that directory itself, not a link to one. The markers alone prove nothing: a patch can commit
    ``x/node_modules``, ``x/.ready`` and ``.x.lock`` to its own tree."""
    path = Path(path)
    try:
        real = path.resolve(strict=True)
    except OSError:
        return False
    entry = real.parent
    try:
        ready = safe_join(entry, ".ready", label="ready marker")
        lock = safe_join(entry.parent, f".{entry.name}.lock", label="cache lock")
    except PathRefused:
        return False
    return (real.name == "node_modules" and not path.is_symlink() and real.is_dir() and entry.parent in _roots
            and ready.is_file() and lock.is_file())


# A Python env's install runs build code that can write the whole env, and what follows runs outside the sandbox. So
# nothing below follows a link in an env, and whether a build finished is recorded beside the env, not only in it.

def _building(entry: Path) -> Path:
    return entry.with_name(f".{entry.name}.building")


def begin_build(entry: Path) -> None:
    """Record, where the build itself can't write, that *entry* is being built. Only :func:`mark_ready` ends it: a build
    that fails or is killed leaves the record, and what is left of its env is never taken for a finished one."""
    _building(entry).touch()


def mark_ready(entry: Path, text: str) -> None:
    """Write *entry*'s ``.ready`` as a new file, in place of whatever is at that path, and end :func:`begin_build`.
    Raises ``OSError`` when it can't; the env is then not ready."""
    ready = entry / ".ready"
    ready.unlink(missing_ok=True)
    tmp = entry / f".ready.tmp-{secrets.token_hex(8)}"
    # Created here or not at all, written through its descriptor, and moved into place only once complete.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, ready)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    _building(entry).unlink(missing_ok=True)


def _noted_ready(ready: Path) -> tuple[int, int] | None:
    """What a stamp of the marker *ready* lands on: the identity of the file at that path (its inode number and
    its size), or None when nothing is there. Not followed: nothing below follows a link in an env.

    Eviction renames ``.ready`` out of the entry before it ``rmtree``s it, and a rename keeps the inode and the
    size. So a stamp that finds a different one, or none, stamped a marker that is no longer the entry's, or
    stamped into a gap before there was one: the marker eviction was taking is gone, so it has the entry."""
    try:
        st = os.lstat(ready)
    except OSError:
        return None
    return (st.st_ino, st.st_size)


def is_ready(entry: Path) -> bool:
    """Whether *entry*'s last build finished: its ``.ready`` is a file of its own and no build is on record."""
    try:
        marked = stat.S_ISREG(os.lstat(entry / ".ready").st_mode)
    except OSError:
        return False
    return marked and not os.path.lexists(_building(entry))


def read_venv_config(venv: Path) -> str:
    """*venv*'s ``pyvenv.cfg``. ``OSError`` for a link, anything but a regular file, more than 64 KiB, or
    bytes that are not UTF-8."""
    fd = os.open(venv / "pyvenv.cfg", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)  # here: fdopen refuses a directory and leaves its descriptor open
        raise OSError("pyvenv.cfg is not a regular file")
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(65537)
    if len(data) > 65536:
        raise OSError("pyvenv.cfg is too large")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        # UnicodeDecodeError is a ValueError, not an OSError: callers that treat an unreadable config as
        # absent catch OSError, so a non-UTF-8 pyvenv.cfg must not escape as its own type.
        raise OSError("pyvenv.cfg is not valid UTF-8") from exc


def touch(entry: Path) -> bool:
    """Record a use of *entry* (its ``.ready`` mtime is the last-used time). False when *entry* is a cache
    entry that eviction has taken: its ``.ready`` is gone but its lock file, never deleted, is there. A run
    must not start a test process from it then, since ``rmtree`` may be emptying it (#291).

    A stamp that succeeds is no proof by itself: eviction takes the marker out of the entry (it renames it,
    so no naming it can refuse a stamp), and a stamp that lands after that leaves an env whose ``rmtree`` may
    already be running while this says it is used. So the marker stamped is the one :func:`is_ready` calls
    ready, checked before the stamp and again after it, and a stamp of a marker eviction took is refused as
    above: the run's tests don't run on a half-deleted env (#291).

    A stamp that fails otherwise is logged: eviction reads the old mtime, so an env in use looks idle."""
    ready = entry / ".ready"
    try:
        before = _noted_ready(ready)
    except OSError:
        before = None
    try:
        os.utime(ready, follow_symlinks=False)
    except FileNotFoundError:
        pass  # No .ready: an env eviction is removing (it takes .ready first), or no cache entry at all.
    except OSError as exc:
        logger.warning("could not stamp the last use of %s, so eviction may read it as idle: %s", entry, exc)
    try:
        after = _noted_ready(ready)
    except OSError:
        after = None
    if before == after and before is not None:
        return True
    # The marker went while this stamped it: eviction has the entry now, whether or not the file was there.
    try:
        locked = safe_join(entry.parent, f".{entry.name}.lock", label="cache lock").exists()
    except PathRefused:
        locked = False
    if locked:
        logger.warning("cached test env %s was evicted mid-run; its tests are not run", entry.name)
        return False
    return True


def touch_venv(python: Path) -> bool:
    """Record a use of the cached venv whose interpreter is *python* (``<entry>/bin/python``), if it is one.
    False when eviction has taken it: the caller runs nothing from it and reports :data:`ENV_GONE`.

    Called before each test process: ``ensure_test_venv`` stamps an env once, and a run's patched,
    base, flake and repro passes can go on using it for longer than the idle window."""
    return touch(Path(python).parent.parent)  # not resolved: bin/python is a symlink to the base interpreter


def touch_linked(root: Path) -> bool:
    """Record a use of the cached ``node_modules`` entry *root*'s ``node_modules`` links to, if any. False when
    eviction has taken it, as for :func:`touch_venv`."""
    link = root / "node_modules"
    try:
        if link.is_symlink():
            return touch((link.parent / os.readlink(link)).parent)  # a relative target is relative to the link
    except OSError:
        pass
    return True


def _size(path: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def _last_used(entry: Path) -> float:
    for p in (entry / ".ready", entry):  # an entry without .ready is a failed or partial build
        try:
            st = os.lstat(p)
        except OSError:
            continue
        return min(st.st_mtime, st.st_ctime)  # a time its writer set in the future keeps nothing
    return 0.0


def scratch_dir(cache_dir: Path, entry_name: str) -> Path:
    """The scratch directory of *entry_name*'s build, which holds its HOME and temp. Its name is short whatever the
    project's is: a Unix socket's whole path must fit in 107 bytes, and Python's multiprocessing (from 3.14 for any
    process pool) puts one 32 bytes below the temp directory a package's build code is given."""
    return cache_dir / f".{hashlib.sha256(entry_name.encode()).hexdigest()[:12]}.tmp"


def _open_up(name: str | Path, dir_fd: int | None = None) -> None:
    """Give the owner every right on the directory *name*, whatever its mode; ``OSError`` for a link."""
    fd = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)  # O_PATH: needs no read right
    try:
        os.chmod(f"/proc/self/fd/{fd}", 0o700)  # fchmod refuses an O_PATH descriptor
    finally:
        os.close(fd)


def remove_scratch(scratch: Path) -> bool:
    """Delete a build's scratch directory (or, for eviction, an env). True when nothing is left there.

    It holds that build's HOME, and what build code leaves in one can be read-only (Go's module cache is) or
    unreadable, which ``rmtree`` can't empty. So what is left is made readable and writable and removed again:
    through descriptors, never a link."""
    if not os.path.lexists(scratch):
        return True
    shutil.rmtree(scratch, ignore_errors=True)
    if not os.path.lexists(scratch):
        return True
    try:
        _open_up(scratch)
        for _dir, dirs, _files, fd in os.fwalk(scratch):
            for name in dirs:  # before fwalk enters them: it skips a directory it can't read
                with contextlib.suppress(OSError):  # a link to a directory is listed here too
                    _open_up(name, dir_fd=fd)
    except OSError as exc:
        logger.warning("could not make %s writable to remove it: %s", scratch, exc)
    shutil.rmtree(scratch, ignore_errors=True)
    return not os.path.lexists(scratch)


def _remove(cache_dir: Path, entry: Path, *, idle_before: float) -> bool:
    """Delete *entry* if nobody holds its lock and it is still unused since *idle_before*. True when removed.

    The last use is read again under the lock: the listing that chose *entry* can be seconds old, and a
    validate_patch that reused it since then is running its tests from it, without the lock."""
    lock_path = cache_dir / f".{entry.name}.lock"
    try:
        with open(lock_path, "a") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return False  # being built or used right now
            if _last_used(entry) > idle_before:
                return False  # reused after the listing: a run may be using it now
            # The marker goes first. A removal that stops part way (a daemon thread killed when its CLI
            # exits, a file it can't delete) then leaves an unfinished build, which the next use
            # rebuilds, rather than a ready-marked env missing half its packages, which it would reuse.
            # It is renamed, not unlinked, and its mtime read once more: a run's touch() lands either
            # before the rename (seen here, so the entry is kept) or after it (touch() finds no
            # .ready and the run doesn't use the entry), never in a gap between check and delete.
            # Its new name is one nothing in the env can already have.
            with contextlib.suppress(FileNotFoundError):  # a failed rebuild removed it since the listing
                mode = stat.S_IMODE(entry.stat().st_mode)
                if mode & 0o700 != 0o700:
                    os.chmod(entry, mode | 0o700)  # the install left it read-only
            ready, gone = entry / ".ready", entry / f".ready.evicting-{secrets.token_hex(8)}"
            try:
                os.rename(ready, gone)
            except FileNotFoundError:
                pass  # no marker: an unfinished build, which nothing uses
            else:
                # (a time still to come is no stamp of touch()'s)
                if idle_before < os.lstat(gone).st_mtime <= time.time():
                    os.rename(gone, ready)
                    return False
            if remove_scratch(entry):
                _building(entry).unlink(missing_ok=True)
            (cache_dir / f".{entry.name}.txt").unlink(missing_ok=True)
            # The scratch directory of a build that was killed (it holds that build's pip cache and temp files,
            # and nothing else trims it). No build is running: its lock is held here.
            remove_scratch(scratch_dir(cache_dir, entry.name))
        # The lock file stays: another process may already have it open, waiting to lock it. Unlinked,
        # its lock would sit on a nameless inode while the next opener creates a fresh one and locks
        # that, so two processes would both hold "the" lock (a builder and an evictor, say).
    except OSError:
        return False
    return not entry.exists()


def _unlink_below(root: int, rel: str) -> bool:
    """Unlink the file at *rel* below the directory open as *root*. True when it went.

    Each directory on the way is opened from the one before it and never through a link, so the file removed is
    in the tree under *root* whatever was renamed since *rel* was listed."""
    *dirs, name = rel.split(os.sep)
    fd = os.dup(root)
    try:
        for d in dirs:
            below = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = below
        os.unlink(name, dir_fd=fd)
    except OSError:
        return False
    finally:
        os.close(fd)
    return True


def trim_downloads(cache: Path, *, limit_bytes: int, now: float | None = None) -> int:
    """Delete *cache*'s oldest files until it holds at most *limit_bytes*; returns the bytes freed.

    For pip's HTTP cache: each file is one download or its metadata, and pip fetches again what it doesn't find, so
    any file may go at any time (a pip reading one keeps its open file). Oldest written first: the file system's
    read times can't order them (on the host something reads every file each day). A file's age is the older of
    its content and status times, so build code that sets a time in the future can't keep its files. Files
    written this hour stay: an install that is running wrote them. Directories stay, and nothing is followed
    through a link, *cache* itself included.

    A confined install may write here while this runs, and this is not confined. So every directory is entered by descriptor,
    for the listing and again for each unlink: one that has become a link since it was listed is not entered, and
    its files are left."""
    now = time.time() if now is None else now
    cache = Path(cache)
    try:
        root = os.open(cache, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return 0  # no cache here, or a link where it should be
    try:
        files: list[tuple[float, int, str]] = []
        for dirpath, _dirs, names, dirfd in os.fwalk(".", dir_fd=root):
            for name in names:
                try:
                    st = os.lstat(name, dir_fd=dirfd)
                except OSError:
                    continue
                files.append((min(st.st_mtime, st.st_ctime), st.st_size, os.path.normpath(os.path.join(dirpath, name))))
        total = sum(size for _, size, _ in files)
        freed = 0
        for written, size, rel in sorted(files):
            if total - freed <= limit_bytes or now - written < MIN_IDLE_S:
                break
            if _unlink_below(root, rel):
                freed += size
    finally:
        os.close(root)
    if freed:
        logger.info("validate cache %s: removed %.1f GB of downloads, %.1f GB left", cache, freed / 1024 ** 3,
                    (total - freed) / 1024 ** 3)
    return freed


def evict(cache_dir: Path, *, now: float | None = None, force: bool = False,
          age_days: float | None = None, limit_bytes: int | None = None) -> dict:
    """Trim *cache_dir*; returns ``{"removed": [...], "freed_bytes": n, "kept_bytes": n, "downloads_freed_bytes": n}``
    (the last is what :func:`trim_downloads` took from pip's cache, which the other figures don't count)."""
    now = time.time() if now is None else now
    cache_dir = Path(cache_dir)
    stamp = cache_dir / STAMP
    out = {"removed": [], "freed_bytes": 0, "kept_bytes": 0, "downloads_freed_bytes": 0}
    if not cache_dir.is_dir():
        return out
    if not force:
        try:
            if now - stamp.stat().st_mtime < MIN_IDLE_S:
                return out
        except OSError:
            pass
    stamp.touch()
    out["downloads_freed_bytes"] = trim_downloads(cache_dir / PIP_CACHE, limit_bytes=pip_cache_max_bytes(), now=now)
    age_s = (max_age_days() if age_days is None else age_days) * 86400
    limit = max_bytes() if limit_bytes is None else limit_bytes
    entries = sorted(((_last_used(e), e) for e in cache_dir.iterdir() if e.is_dir() and not e.name.startswith(".")),
                     key=lambda x: x[0])  # least recently used first
    sizes = {e: _size(e) for _, e in entries}
    total = sum(sizes.values())
    for used, entry in entries:
        idle = now - used
        if idle < MIN_IDLE_S:
            continue
        if (idle > age_s or total > limit) and _remove(cache_dir, entry, idle_before=now - MIN_IDLE_S):
            out["removed"].append(entry.name)
            out["freed_bytes"] += sizes[entry]
            total -= sizes[entry]
    out["kept_bytes"] = total
    if out["removed"]:
        logger.info("validate cache %s: removed %d entries, freed %.1f GB, %.1f GB left", cache_dir,
                    len(out["removed"]), out["freed_bytes"] / 1024 ** 3, total / 1024 ** 3)
    return out


def evict_in_background(cache_dir: Path) -> None:
    """Run :func:`evict` off the request: walking gigabytes of envs takes seconds."""
    import threading

    def _run() -> None:
        try:
            evict(cache_dir)
        except Exception:  # eviction is housekeeping; the next build retries it
            logger.exception("validate cache eviction failed for %s", cache_dir)

    threading.Thread(target=_run, name="validate-cache-evict", daemon=True).start()
