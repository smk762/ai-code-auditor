"""Files and paths: atomic replacement (readers see the old file or the new one, never half of it), and "~" in config."""
from __future__ import annotations

import logging
import os
import threading
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)


def atomic_write_text(path: str | Path, text: str, encoding: str = "utf-8", *, mode: int | None = None) -> None:
    """Replace *path* with *text*, durably, through ``argus_cortex.fs.write_atomic`` (#771): the data is fsynced
    before the rename and the directory after it, so a crash leaves the old content or the new, never an empty file.
    A raise means *path* was not replaced: a directory fsync that fails after the rename is logged, not raised
    (:func:`fsync_dir_after_write`).

    *mode* is applied to the temp file before the rename, which cortex creates ``0o600``, so a secret is never
    readable at a wider mode. Without *mode* the file gets what a plain ``open()`` would give it (``0o666`` less the
    umask), not cortex's ``0o600``: reports, packs and wiki pages are read by other processes. Where the umask
    cannot be read (:func:`_open_mode`), a caller that leaves *mode* out gets the conservative ``0o600`` rather
    than a fixed ``0o644``; a secret belongs here only with an explicit *mode*, never on that fallback."""
    # Imported here: auditor.structure's parser child imports this module under `python -S`, without site-packages.
    from argus_cortex.fs import write_atomic

    write_atomic(path, text, encoding=encoding, mode=_open_mode() if mode is None else mode, dir_fsync=False)
    fsync_dir_after_write(path)


def set_aside(path: Path) -> Path:
    """Rename a damaged state file, so the next write doesn't destroy what a person could still read out of it."""
    aside = path.with_name(f"{path.name}.corrupt-{datetime.now(UTC):%Y%m%dT%H%M%SZ}")
    path.replace(aside)
    return aside


def fsync_dir_after_write(path: str | Path) -> bool:
    """Fsync the directory of *path*, a file this process has just replaced or appended to. False, with a
    warning, when that fails; it never raises.

    The write is already complete and visible, so the failure is not "nothing was written": a caller that
    rolled back, retried or reported an error on it would be wrong about the file (#1473). What is lost is
    only the promise that the name survives a power loss."""
    # Imported here: auditor.structure's parser child imports this module under `python -S`, without site-packages.
    from argus_cortex.fs import fsync_dir

    try:
        fsync_dir(Path(path).parent)
    except OSError as exc:
        logger.warning("%s is written, but its directory could not be fsynced (a power loss may undo it): %s",
                       path, exc)
        return False
    return True


_UMASK_LOCK = threading.Lock()


def _open_mode() -> int:
    """``0o666`` less the process umask. Linux reports the umask in ``/proc`` without changing it; ``os.umask``
    can only be read by setting it, and the umask is per-process, so that read runs under :data:`_UMASK_LOCK`
    and only where ``/proc`` gives no ``Umask:`` line (kernels before 4.7, non-Linux). The value set while it is
    read (``0o077``) is never wider than a real umask, so a file another thread creates in that window is not
    published wider than it should be.

    ``0o600`` if even that fails: ``0o644`` is wider than a strict umask asks for, and guessed-too-narrow is the
    recoverable mistake (the owner can chmod it up) where guessed-too-wide is not."""
    try:
        with open("/proc/self/status", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("Umask:"):
                    return 0o666 & ~int(line.split()[1], 8)
    except (OSError, ValueError):
        pass
    try:
        with _UMASK_LOCK:
            umask = os.umask(0o077)  # a round trip: the only way to read a umask
            os.umask(umask)
    except (OSError, ValueError):
        return 0o600
    return 0o666 & ~umask


# Files whose directory entry this process has fsynced. Keyed by path and identity, not by "existed
# before this call": a creating call can write and fsync the bytes and then fail before the directory
# fsync, and the next successful append must still make the name durable. The path is part of the key
# so a recycled inode at another path (a different file) is not treated as already synced.
_dir_synced: set[tuple[str, int, int]] = set()


def append_line(path: str | Path, line: str, encoding: str = "utf-8") -> None:
    """Append one line to a log such as a ``.jsonl`` history, durably (fsynced before it returns).

    A row an earlier crash cut short is ended first, so it spoils only itself and not the row appended now.
    A new file's directory entry is fsynced too: the file's own fsync does not make that entry durable, so a
    power loss could otherwise drop the row after this returned. A raise means the row was not appended: a
    directory fsync that fails is logged, not raised (:func:`fsync_dir_after_write`), and the next append
    tries it again."""
    path = Path(path)
    with path.open("a+b") as fh:
        end = fh.seek(0, os.SEEK_END)
        if end:
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                fh.write(b"\n")  # "a" mode: every write lands at the end, whatever the read position
        fh.write(line.rstrip("\n").encode(encoding) + b"\n")
        fh.flush()
        os.fsync(fh.fileno())
        st = os.fstat(fh.fileno())
        # end == 0: this open created the file, or it was still empty. Either way the name may not be durable.
        synced = (str(path), st.st_dev, st.st_ino)
        if (not end or synced not in _dir_synced) and fsync_dir_after_write(path):
            _dir_synced.add(synced)


def host_path(path: str) -> str:
    """A configured path with a leading ``~`` expanded to the host user's home.

    In Docker the repos are mounted at their host paths while ``HOME`` is ``/``, so compose passes
    the host's home as ``AI_AUDIT_HOST_HOME``. Without a usable home it raises: ``/mirrors`` would
    read as every repo being empty."""
    p = str(path or "")
    if p != "~" and not p.startswith("~/"):
        return p
    home = (os.getenv("AI_AUDIT_HOST_HOME", "").strip() or os.path.expanduser("~")).rstrip("/")
    if not home.startswith("/"):
        raise ValueError(f"can't expand {p!r}: set AI_AUDIT_HOST_HOME to the host user's home directory")
    return home + p[1:]
