"""This repo's own module cycles may only shrink (#154)."""
from __future__ import annotations

from pathlib import Path

from auditor import structure

KNOWN: list[set[str]] = []  # none left; it stays empty
# A whole top-level package may be out of the cycle scan only by being named here.
NOT_SCANNED: frozenset[str] = frozenset()


def _scanned(root: Path) -> dict[str, str]:
    """Every module of the repo itself: :func:`auditor.structure.in_scope` decides which, not a list of
    directories kept by hand here (a cycle through a package left off such a list was invisible)."""
    return {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
            for p in sorted(root.rglob("*.py"))
            if structure.in_scope(p.relative_to(root).as_posix())}


def _top_level_packages(root: Path) -> set[str]:
    """The root's directories that hold a module the cycle scan is meant to cover: ``tests`` is no package
    (``in_scope`` drops test files and the skip dirs), so only scanned-looking packages count."""
    return {p.name for p in root.iterdir() if p.is_dir()
            and any(structure.in_scope(f.relative_to(root).as_posix()) for f in p.rglob("*.py"))}


def test_every_top_level_package_is_scanned() -> None:
    """The cycle scan covers every package at the repo root, so a new package can't fall outside it unwatched."""
    root = Path(__file__).resolve().parents[1]
    scanned = set(_scanned(root))
    missing = sorted(pkg for pkg in _top_level_packages(root) - NOT_SCANNED
                     if not any(s.startswith(f"{pkg}/") for s in scanned))
    assert not missing, f"top-level packages with no module in the cycle scan: {missing}"


def test_no_new_module_cycle_in_this_repo() -> None:
    root = Path(__file__).resolve().parents[1]
    r = structure.scan_sources(_scanned(root))
    assert not r["unparsed"]
    new = [c["members"] for c in r["cycles"] if not any(set(c["members"]) <= k for k in KNOWN)]
    assert not new, f"new module cycle (imports inside functions count): {new}"
