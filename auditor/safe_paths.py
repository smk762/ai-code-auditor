"""Path containment (``pack-class-path-traversal``, CWE-22): the one place a tar is unpacked and a
relative path is resolved under a root.

* :func:`extract_tar` unpacks a tar under *dest* through tarfile's ``data`` filter: no absolute
  member names, no ``..`` out of *dest*, no links that lead out of it, no device files. With
  ``drop_escaping_links`` a link the filter refuses is left out (logged) instead of aborting the
  whole extraction; every other refusal still raises ``tarfile.FilterError``.
* :func:`normalize_rel` collapses ``.`` and ``..`` in a relative POSIX path and raises
  ``ValueError`` for an absolute path or one that climbs above its root.
* :func:`contained` joins a relative path to a root on disk, resolving links, and raises
  ``ValueError`` when the result is not inside the root.

``tests/test_path_traversal_guard.py`` keeps every other ``extractall`` and ``unpack_archive`` call
out of the repo (a reasoned ``# noqa: S202 <why>`` waives one), and CI runs ruff ``S202`` (an
``extractall`` without the ``data`` filter) as the static rule.
"""
from __future__ import annotations

import logging
import tarfile
from pathlib import Path, PurePosixPath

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
    is a ``tarfile.TarError``. tarfile itself raises ``KeyError`` for a link to a member the archive doesn't hold
    and ``RecursionError`` for a link to itself (a member ``.`` linking to ``.``): both become ``ExtractError``
    (found by ``tests/test_parser_properties.py``)."""
    try:
        tar.extractall(dest, filter=_member_filter(drop_escaping_links))  # noqa: S202 data_filter on every member
    except KeyError as exc:
        raise tarfile.ExtractError(f"a link to a member the archive doesn't hold: {exc}") from exc
    except RecursionError as exc:
        raise tarfile.ExtractError("a link that leads back to itself") from exc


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


def contained(root: str | Path, rel: str | Path) -> Path:
    """``root / rel`` resolved (links followed). Raises ``ValueError`` when *rel* is absolute or the
    resolved path is not *root* or inside it."""
    if Path(rel).is_absolute():
        raise ValueError(f"{rel}: an absolute path")
    base = Path(root).resolve()
    target = (base / rel).resolve()
    if not target.is_relative_to(base):
        raise ValueError(f"{rel}: outside {base}")
    return target
