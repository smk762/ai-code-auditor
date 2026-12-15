"""Path containment (``pack-class-path-traversal``, CWE-22): the one place a tar is unpacked and a
relative path is resolved under a root.

* :func:`extract_tar` unpacks a tar under *dest* through tarfile's ``data`` filter: no absolute
  member names, no ``..`` out of *dest*, no links that lead out of it, no device files. With
  ``drop_escaping_links`` a link the filter refuses is left out (logged) instead of aborting the
  whole extraction; every other refusal still raises ``tarfile.FilterError``.
* :func:`normalize_rel` collapses ``.`` and ``..`` in a relative POSIX path and raises
  ``ValueError`` for an absolute path or one that climbs above its root.
* :func:`tree_file` is a file named by data (a patch, a pack) under a tree, or None: ``argus_cortex.fs.safe_join``
  (links followed, nothing absolute, empty, NUL or backslash, never the root itself) plus "is a file".

Joining a path from outside under a root goes through ``argus_cortex.fs`` (``safe_join``, ``safe_name``,
``is_within``), the suite's paved road (#771); ``tests/test_cortex_fs_oracle.py`` shows it refuses everything the
local helpers it replaced refused. :func:`extract_tar` has no cortex equivalent yet and is the one to move there.
:func:`normalize_rel` is for paths in a git tree, not on disk, so cortex (which resolves on disk) can't stand in.

``tests/test_path_traversal_guard.py`` keeps every other ``extractall`` and ``unpack_archive`` call
out of the repo (a reasoned ``# noqa: S202 <why>`` waives one), and CI runs ruff ``S202`` (an
``extractall`` without the ``data`` filter) as the static rule.
"""
from __future__ import annotations

import errno
import logging
import os
import shutil
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

from argus_cortex import fs

logger = logging.getLogger(__name__)


def _member_filter(drop_escaping_links: bool):
    def keep(member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
        if (member.issym() or member.islnk()) and member.name.endswith("/"):
            # A link named "a/" is created at "a", but some CPython releases (3.13.5, Debian trixie's) judge its
            # target from inside "a/": "a/" -> ".." passed the data filter and linked out of dest (#527).
            member = member.replace(name=member.name.rstrip("/"), deep=False)
        try:
            return tarfile.data_filter(member, path)
        except tarfile.FilterError:
            if drop_escaping_links and (member.issym() or member.islnk()):
                logger.info("extract_tar: link %s leads out of the tree; left out", member.name)
                return None
            raise
    return keep


def extract_tar(tar: tarfile.TarFile, dest: str | Path, *, drop_escaping_links: bool = False) -> None:
    """Unpack every member of *tar* under *dest* through the ``data`` filter (see the module doc). Every refusal
    is a ``tarfile.TarError`` and leaves *dest* unchanged: members are unpacked into a temporary directory and
    moved into *dest* only after every check passes. tarfile itself raises ``KeyError`` for a link to a member
    the archive doesn't hold and ``RecursionError`` for a link to itself (a member ``.`` linking to ``.``): both
    become ``ExtractError``.

    The filter is only as good as the interpreter's tarfile: CPython 3.13.5 (Debian trixie's) let a hard link to
    an escaping symlink through as a copy of that symlink. So every link left in the temporary tree is checked
    afterwards, and one that leads out is removed: left out with ``drop_escaping_links``, else an ``ExtractError``
    and *dest* is left untouched. All three were found by ``tests/test_parser_properties.py`` (#527)."""
    dest = Path(dest)
    # Same filesystem as dest, so the commit below is a rename and keeps links and hard links.
    parent = dest.parent
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as tmp:
        stage = Path(tmp) / "stage"
        try:
            try:
                tar.extractall(stage, filter=_member_filter(drop_escaping_links))  # noqa: S202 data_filter on every member
            except KeyError as exc:
                raise tarfile.ExtractError(f"a link to a member the archive doesn't hold: {exc}") from exc
            except RecursionError as exc:
                raise tarfile.ExtractError("a link that leads back to itself") from exc
        finally:
            escaped = _remove_escaping_links(stage)
        if escaped and not drop_escaping_links:
            raise tarfile.ExtractError(f"links that lead out of the tree: {', '.join(escaped[:5])}")
        _commit_extracted(stage, dest)


def _commit_extracted(stage: Path, dest: Path) -> None:
    """Move a checked tree into *dest*. A missing *dest* is that tree renamed; an existing one keeps its inode
    and receives the members (callers mkdir an empty *dest* before unpacking)."""
    if not stage.is_dir():
        dest.mkdir(parents=True, exist_ok=True)
        return
    if not dest.exists():
        _move(stage, dest)
        return
    for child in list(stage.iterdir()):
        _move(child, dest / child.name)


def _move(src: Path, dst: Path) -> None:
    """Rename *src* to *dst*; across filesystems (EXDEV, e.g. an existing *dest* that is a mount point) copy it
    with links kept as links, then remove the source. That copy needs a free *dst*: ``shutil.move`` onto an existing
    directory would put *src* inside it, at ``dst/<name>``, so an existing *dst* raises ``FileExistsError``."""
    try:
        src.rename(dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        if os.path.lexists(dst):
            raise FileExistsError(errno.EEXIST, "won't move across filesystems onto an existing path", str(dst)) from exc
        shutil.move(str(src), str(dst))


def _remove_escaping_links(dest: Path) -> list[str]:
    """Remove every symlink under *dest* that resolves outside it; their paths, relative to *dest*. A directory it
    can't list raises ``ExtractError`` rather than being passed over (the data filter gives directories default
    modes, so an archive can't make one; a change there would fail closed here)."""
    if not dest.is_dir():  # extraction failed before making it: nothing to check, and its error stands
        return []
    root = Path(os.path.realpath(dest))
    out = []

    def unreadable(exc: OSError) -> None:
        raise tarfile.ExtractError(f"can't check {exc.filename} for links out of the tree: {exc.strerror}") from exc

    for dirpath, dirnames, filenames in os.walk(dest, onerror=unreadable):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            if p.is_symlink():  # a link to a directory is listed here, never descended
                # realpath, not resolve(): it returns a looping link instead of raising (3.12)
                if not Path(os.path.realpath(p)).is_relative_to(root):
                    p.unlink()
                    out.append(str(p.relative_to(dest)))
                    logger.info("extract_tar: link %s leads out of the tree; removed", out[-1])
    return out


def normalize_rel(path: str | PurePosixPath) -> str:
    """*path* with ``.`` and ``..`` collapsed (``""`` for the root itself). Raises ``ValueError`` when
    it is absolute or a ``..`` climbs above the root."""
    p = PurePosixPath(path)
    if p.is_absolute():
        raise ValueError(f"{path}: an absolute path")
    parts: list[str] = []
    for seg in p.parts:
        if seg == ".":
            continue
        if seg == "..":
            if not parts:
                raise ValueError(f"{path}: climbs out of its root")
            parts.pop()
            continue
        parts.append(seg)
    return str(PurePosixPath(*parts)) if parts else ""


def tree_file(tree: str | Path, rel: str | Path) -> Path | None:
    """*rel* as a file under *tree*, links followed, or None. A patch's and a pack's paths are data: one that is
    absolute or leads out (``..``, a link the patch adds) is never read, linted or run."""
    try:
        path = fs.safe_join(tree, rel, label="path")
    except fs.PathRefused:
        return None
    return path if path.is_file() else None
