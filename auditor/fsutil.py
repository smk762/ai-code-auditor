"""Files and paths: atomic replacement (readers see the old file or the new one, never half of it), and "~" in config."""
from __future__ import annotations

import os
from pathlib import Path


def atomic_write_text(path: str | Path, text: str, encoding: str = "utf-8", *, mode: int | None = None) -> None:
    """Replace *path* with *text*, durably, through ``argus_cortex.fs.write_atomic`` (#771): the data is fsynced
    before the rename and the directory after it, so a crash leaves the old content or the new, never an empty file.

    *mode* is applied to the temp file before the rename, which cortex creates ``0o600``, so a secret is never
    readable at a wider mode. Without *mode* the file gets what a plain ``open()`` would give it (``0o666`` less the
    umask), not cortex's ``0o600``: reports, packs and wiki pages are read by other processes."""
    # Imported here: auditor.structure's parser child imports this module under `python -S`, without site-packages.
    from argus_cortex.fs import write_atomic

    write_atomic(path, text, encoding=encoding, mode=_open_mode() if mode is None else mode)


def _open_mode() -> int:
    """``0o666`` less the process umask. Linux reports the umask in ``/proc`` without changing it; ``os.umask``
    can only be read by setting it, for every thread at once."""
    try:
        with open("/proc/self/status", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("Umask:"):
                    return 0o666 & ~int(line.split()[1], 8)
    except (OSError, ValueError):
        pass
    return 0o644


def append_line(path: str | Path, line: str, encoding: str = "utf-8") -> None:
    """Append one line to a log such as a ``.jsonl`` history, durably (fsynced before it returns).

    A row an earlier crash cut short is ended first, so it spoils only itself and not the row appended now.
    The first write to a new file also fsyncs the parent directory: the file's own fsync does not make the new
    directory entry durable, so a power loss could otherwise drop that first row after this returned."""
    path = Path(path)
    created = not path.exists()
    with path.open("a+b") as fh:
        if fh.seek(0, os.SEEK_END):
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                fh.write(b"\n")  # "a" mode: every write lands at the end, whatever the read position
        fh.write(line.rstrip("\n").encode(encoding) + b"\n")
        fh.flush()
        os.fsync(fh.fileno())
        if created:
            # Imported here: this module is imported under `python -S`, without site-packages (see atomic_write_text).
            from argus_cortex.fs import fsync_dir

            fsync_dir(path.parent)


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
