"""Files and paths: atomic replacement (readers see the old file or the new one, never half of it), and "~" in config."""
from __future__ import annotations

import os
import threading
from pathlib import Path


def atomic_write_text(path: str | Path, text: str, encoding: str = "utf-8", *, mode: int | None = None) -> None:
    """Replace *path* with *text*, durably: the data is fsynced before the rename and the
    directory after it, so a crash leaves the old content or the new, never an empty file.

    *mode* creates the temp file with those permissions before any data is written, so a secret
    is never readable at a wider mode, not even between the rename and a later chmod."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        if mode is None:
            tmp.write_text(text, encoding=encoding)
        else:
            tmp.unlink(missing_ok=True)  # O_EXCL: a leftover temp file never keeps its old mode
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            with os.fdopen(fd, "w", encoding=encoding) as fh:
                fh.write(text)
            os.chmod(tmp, mode)  # the umask may have narrowed it; a wider mode is never asked for here
        _fsync_path(tmp)
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


def append_line(path: str | Path, line: str, encoding: str = "utf-8") -> None:
    """Append one line to a log such as a ``.jsonl`` history, durably (fsynced before it returns).

    A row an earlier crash cut short is ended first, so it spoils only itself and not the row appended now."""
    path = Path(path)
    with path.open("a+b") as fh:
        if fh.seek(0, os.SEEK_END):
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                fh.write(b"\n")  # "a" mode: every write lands at the end, whatever the read position
        fh.write(line.rstrip("\n").encode(encoding) + b"\n")
        fh.flush()
        os.fsync(fh.fileno())


def _fsync_path(path: Path) -> None:
    """Flush *path*'s data to disk (fsync works on a read-only descriptor)."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(directory: Path) -> None:
    """Flush the rename's directory entry; best-effort where directories can't be opened."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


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
