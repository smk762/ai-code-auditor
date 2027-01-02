"""Vendored copies: code a repo carries from elsewhere, which it can't fix where it sits (#303).

The suite's shared design layer is vendored from dragonhound-site into a dozen repos, each copy pinned by sha256
in a ``.dh-shared.json`` manifest (``{"dest": "vendor/dh", "files": {"<name>": "<sha256>"}}``, ``dest`` relative to
the manifest's directory) that the consumer's CI refuses to see edited. A finding on such a copy belongs to the
source repo, which is scanned itself, so a pack on the copy is one more duplicate no agent can fix or prove
(the vendoring code often doesn't even run in the consumer). Third-party code under a ``vendor/`` or
``third_party/`` directory is the same: fixed upstream and re-vendored, never in place.

A file is vendored when:

- a manifest lists it and its bytes still hash to the pinned value. A copy that no longer matches has been
  edited, so it is the repo's own code now and is scanned like any other (the skip never hides an edit);
- or no manifest lists it and a directory on its path is named ``vendor`` or ``third_party``.

Readers are callables from a repo-relative path to the file's bytes (None when it can't be read), so the same
rule serves a checkout on disk (the scan, the diff audit) and a mirror's ``origin/dev`` (pack GC).
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from argus_cortex.fs import PathRefused, safe_join

logger = logging.getLogger(__name__)

MANIFEST_NAMES = frozenset({".dh-shared.json"})
VENDOR_DIRS = frozenset({"vendor", "third_party"})
# The source's own list, vendored beside the files it names (no ``dest``: they are in its directory).
SOURCE_MANIFEST = "manifest.json"
# One whole line of a manifest: a file's name and its sha256, nothing else on the line.
_CHECKSUM_LINE = re.compile(r'\s*"([^"\\]+)"\s*:\s*"([0-9a-f]{64})"\s*(?:,\s*)?')

Reader = Callable[[str], "bytes | None"]


@dataclass
class Vendoring:
    """What a repo's manifests pin: repo-relative path -> (sha256, manifest path)."""

    pinned: dict[str, tuple[str, str]] = field(default_factory=dict)

    def why(self, rel: str, read: Reader) -> str:
        """Why *rel* is a vendored copy, or "" when it is the repo's own code."""
        rel = str(PurePosixPath(rel))
        if rel in self.pinned:
            want, manifest = self.pinned[rel]
            data = read(rel)
            if data is not None and hashlib.sha256(data).hexdigest() == want:
                return f"a vendored copy pinned by {manifest}; fix it at its source and re-vendor"
            return ""  # edited (or unreadable): the repo's own code, scanned as usual
        if VENDOR_DIRS & set(PurePosixPath(rel).parts[:-1]):
            return "vendored third-party code (a vendor/ or third_party/ directory); fix it upstream"
        return ""


def load(manifests: Iterable[str], read: Reader) -> Vendoring:
    """Parse each manifest (repo-relative paths). One that can't be read or parsed pins nothing."""
    v = Vendoring()
    for m in manifests:
        raw = read(m)
        try:
            j = json.loads(raw) if raw is not None else None
            base = PurePosixPath(m).parent / str(j["dest"])
            files = j["files"]
            if not isinstance(files, dict):
                raise TypeError("files is not a mapping")
        except (ValueError, TypeError, KeyError) as exc:
            logger.warning("vendored: ignoring manifest %s (%s)", m, exc)
            continue
        for name, sha in files.items():
            if isinstance(sha, str):
                v.pinned[str(base / name)] = (sha.lower(), m)
    return v


def is_file_checksum(rel: str, line: int, end_column: int, read: Reader) -> bool:
    """The hit ending at *end_column* (in bytes) of line *line* of the manifest *rel* is the sha256 of the file that
    line names, proved by hashing that file.

    A secret scanner reads ``"dh-tokens.css": "<sha256>"`` as a key named "token". The hash of a file the same commit
    holds can't be a secret; anything short of that proof (another file, a value that doesn't match, a named file that
    isn't there or can't be read, a hit on the name alone: a file can be named after a key) is False, so the hit
    stands."""
    path = PurePosixPath(rel)
    if path.name not in MANIFEST_NAMES | {SOURCE_MANIFEST}:
        return False
    raw = read(rel)
    if raw is None:
        return False
    try:
        # split on \n alone, as a scanner counts lines: splitlines() also breaks on \f, \x85 and others
        m = _CHECKSUM_LINE.fullmatch(raw.decode("utf-8").split("\n")[line - 1]) if line > 0 else None
        base = path.parent
        if path.name in MANIFEST_NAMES:
            base /= str(json.loads(raw)["dest"])
    except (ValueError, TypeError, KeyError, IndexError, RecursionError):  # deep nesting: not a ValueError
        return False
    if m is None or end_column < len(m.string[:m.end(2)].encode()):
        return False
    data = read(str(base / m[1]))
    return data is not None and hashlib.sha256(data).hexdigest() == m[2]


def manifests_in(paths: Iterable[str]) -> list[str]:
    return sorted(p for p in paths if PurePosixPath(p).name in MANIFEST_NAMES)


def disk_reader(root: Path) -> Reader:
    def read(rel: str) -> bytes | None:
        try:
            return safe_join(root, rel, label="vendored path").read_bytes()
        except (OSError, PathRefused):
            return None
    return read


def for_checkout(root: Path, ignore_dirs: Iterable[str] = ()) -> Vendoring:
    """The vendoring a checkout on disk declares."""
    skip = set(ignore_dirs)
    found = [str(p.relative_to(root)) for name in MANIFEST_NAMES for p in root.rglob(name)
             if p.is_file() and not skip & set(p.relative_to(root).parts)]
    return load(sorted(found), disk_reader(root))
