"""Oracle for moving path handling onto ``argus_cortex.fs`` (#771, ``pack-class-path-traversal``).

Every local path-safety helper runs beside the cortex call that replaced it (or would) over one table of inputs:
plain, nested, absolute, parent references, links inside and out of the root, a link loop, empty, odd separators,
long names and a name that isn't UTF-8. A helper moves onto cortex only when cortex refuses everything the local
one refused. Where the two differ the difference is pinned, so a cortex release (or a Python release) that changes
one fails here instead of passing silently:

* ``STRICTER``: cortex refuses, the local helper accepted. What moving buys.
* ``GAPS``: the local helper refuses, cortex accepts. Those helpers stay (``KEEP``); each gap is a cortex issue
  or a reason the helper isn't a disk-path join at all.

Helpers already replaced are kept below as they were on ``dev`` before #771 (``LOCAL_*``), so the comparison
still means something after the local copy is gone. An input both accept names the same file both ways.
"""
from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from argus_cortex import fs

from auditor.evidence import _inside as evidence_inside
from auditor.profile import _inside as profile_inside
from auditor.safe_paths import normalize_rel
from conductor.hunter_tools import ToolError, confine
from wiki.citations import _confined
from wiki.refresh import _inside as refresh_inside

REFUSED = "refused"


# ── the replaced helpers, verbatim from dev before #771 ─────────────────────────────────────────────────────────

def LOCAL_contained(root: str | Path, rel: str | Path) -> Path:  # auditor/safe_paths.py
    if Path(rel).is_absolute():
        raise ValueError(f"{rel}: an absolute path")
    base = Path(root).resolve()
    target = (base / rel).resolve()
    if not target.is_relative_to(base):
        raise ValueError(f"{rel}: outside {base}")
    return target


def LOCAL_contained_paths(repo_path: Path, paths: list[str]) -> list[str]:  # auditor/diff_auditor.py
    root = repo_path.resolve()
    kept: list[str] = []
    for p in paths:
        pure = Path(p)
        if not p or pure.is_absolute() or ".." in pure.parts:
            continue
        try:
            inside = (root / pure).resolve().is_relative_to(root)
        except (OSError, RuntimeError):
            inside = False
        if not inside:
            continue
        kept.append(p)
    return kept


def LOCAL_cited_file(root: Path, fp: str) -> Path | None:  # auditor/pack_savings.py
    if not fp:
        return None
    try:
        base = Path(root).resolve()
        path = (base / fp).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return path if path.is_relative_to(base) else None


def LOCAL_callers_rel(root: Path, file_path: str) -> Path | None:  # auditor/callers.py, then ``root / rel``
    p = Path(file_path)
    if not p.is_absolute():
        return root / file_path if file_path else None
    for base, path in ((root, p), (root.resolve(), p.resolve())):
        if path.is_relative_to(base):
            return root / str(path.relative_to(base))
    return None


def LOCAL_citations_confined(root: Path, path: str) -> Path | None:  # wiki/citations.py _confined
    if Path(path).is_absolute() or ".." in Path(path).parts:
        return None
    f = (root / path).resolve()
    return f if f.is_file() and root.resolve() in f.parents else None


def LOCAL_refresh_inside(root: Path, path: str) -> Path | None:  # wiki/refresh.py _inside
    p = Path(path)
    if not path or p.is_absolute() or ".." in p.parts:
        return None
    full = root / p
    try:
        full.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return None
    return full


def LOCAL_evidence_inside(path: Path, parent: Path) -> str | None:  # auditor/evidence.py _inside
    try:
        return str(path.resolve().relative_to(parent.resolve()))
    except ValueError:
        return None


def _no_parent(p: str) -> str:
    """The lexical rule kept in front of cortex where the caller's own spelling goes on (to git, to a page)."""
    if ".." in Path(p).parts:
        raise fs.PathRefused("path: has a '..'")
    return p


# ── the table ────────────────────────────────────────────────────────────────────────────────────────────────────

def _tree(tmp: Path) -> tuple[Path, Path]:
    root, outside = tmp / "root", tmp / "outside"
    (root / "d").mkdir(parents=True)
    outside.mkdir()
    (root / "a.txt").write_text("a")
    (root / "d" / "b.txt").write_text("b")
    (outside / "o.txt").write_text("o")
    (root / "in_link").symlink_to(root / "a.txt")
    (root / "d_link").symlink_to(root / "d")
    (root / "out_link").symlink_to(outside / "o.txt")
    (root / "out_dir").symlink_to(outside)
    (root / "loop").symlink_to(root / "loop")
    return root, outside


def _cases(root: Path, outside: Path) -> dict[str, str]:
    up = os.pardir
    return {
        "plain": "a.txt",
        "nested": "d/b.txt",
        "dot prefix": "./a.txt",
        "double separator": "d//b.txt",
        "trailing separator": "d/",
        "parent inside": f"d/{up}/a.txt",
        "parent out": f"{up}/outside/o.txt",
        "parent out deep": f"d/{up}/{up}/outside/o.txt",
        "parent only": up,
        "dot only": ".",
        "empty": "",
        "absolute outside": str(outside / "o.txt"),
        "absolute inside": str(root / "a.txt"),
        "absolute root": str(root),
        "absolute lexical out": f"{root}/{up}/outside/o.txt",
        "link inside": "in_link",
        "dir link inside": "d_link/b.txt",
        "link out": "out_link",
        "dir link out": "out_dir/o.txt",
        "link loop": "loop",
        "link loop then parent": f"loop/{up}/a.txt",
        "nul": "a\x00b",
        "backslash": "d\\b.txt",
        "backslash parent": f"{up}\\outside",
        "tilde": "~",
        "tilde path": "~/x",
        "colon prefix": ":x",
        "drive letter": "C:x",
        "long name": "n" * 300,
        "long path": "/".join(["d"] * 3000),
        "not utf-8": os.fsdecode(b"x\xff.txt"),
        "missing": "missing.txt",
    }


def _abs(root: Path, rel: str) -> Path:
    return root / rel if rel else root


def _inside_or_raise(fn: Callable[[], bool]) -> bool:
    """profile._inside guards "refuse when inside": an exception there stops the load, so it counts as inside."""
    try:
        return fn()
    except (ValueError, OSError, RuntimeError):
        return True


# helper -> (local, cortex replacement). Each takes (root, input) and returns what it accepts (None/False/[] or an
# exception is a refusal). The cortex side is the exact call the migration uses.
PAIRS: dict[str, tuple[Callable[[Path, str], Any], Callable[[Path, str], Any]]] = {
    "safe_paths.contained": (LOCAL_contained, lambda r, p: fs.safe_join(r, p)),
    "callers._rel": (LOCAL_callers_rel, lambda r, p: fs.safe_join(r, p, allow_absolute=True)),
    "diff_auditor._contained_paths": (
        lambda r, p: LOCAL_contained_paths(r, [p]), lambda r, p: [p] if fs.safe_join(r, _no_parent(p)) else []),
    "pack_savings.cited_file": (LOCAL_cited_file, lambda r, p: fs.safe_join(r, p, allow_absolute=True)),
    # Moved by the follow-up: the cortex side is the module's own helper, now a wrapper around argus_cortex.fs.
    "wiki.citations._confined": (LOCAL_citations_confined, _confined),
    "wiki.refresh._inside": (LOCAL_refresh_inside, refresh_inside),
    "evidence._inside": (
        lambda r, p: LOCAL_evidence_inside(_abs(r, p), r), lambda r, p: evidence_inside(_abs(r, p), r)),
    # Kept (KEEP): see GAPS.
    # Guards "refuse a profile inside this repo", so answering "inside" is its refusal.
    "profile._inside": (
        lambda r, p: None if _inside_or_raise(lambda: profile_inside(_abs(r, p), r)) else "outside",
        lambda r, p: None if fs.is_within(r, _abs(r, p)) else "outside"),
    "safe_paths.normalize_rel": (lambda r, p: normalize_rel(p), lambda r, p: fs.safe_join(r, p)),
    "hunter_tools.confine": (lambda r, p: confine(p), lambda r, p: fs.safe_join(r, p)),
}

_LOOPS = {"link loop", "link loop then parent"}
_SEPARATORS = {"backslash", "backslash parent"}

# Cortex refuses, the local helper accepted.
STRICTER: dict[str, set[str]] = {
    "safe_paths.contained": {"dot only", "empty"} | _SEPARATORS,
    "callers._rel": {"parent out", "parent out deep", "parent only", "dot only", "absolute root",
                     "absolute lexical out", "link out", "dir link out", "link loop", "nul"} | _SEPARATORS,
    "diff_auditor._contained_paths": {"dot only"} | _SEPARATORS,
    "pack_savings.cited_file": {"dot only", "absolute root"} | _SEPARATORS,
    "wiki.refresh._inside": {"dot only"} | _SEPARATORS,
    "safe_paths.normalize_rel": {"dot only", "empty", "link out", "dir link out", "nul"} | _SEPARATORS,
    "hunter_tools.confine": {"link out", "dir link out", "backslash"},
}
# A link loop: whether a local Path.resolve() helper refused it (turning it into a ``stricter`` difference) depends
# on the Python release (3.12 raises, 3.13 resolves), so ``stricter`` ignores EITHER. ``gaps`` is exact on every
# Python: cortex always refuses loops in safe_join and answers False in is_within (so profile._inside's loop gaps
# hold on both 3.12 and 3.13+).
EITHER = _LOOPS

# The local helper refuses (or answers "inside"), cortex accepts.
GAPS: dict[str, set[str]] = {
    # Lexical: names a path in a git tree, read with `git show`, not a file on disk. Cortex resolves on disk and
    # has no rule for a pathspec's magic (":") or a shell's "~", and allows a ".." that stays inside.
    "hunter_tools.confine": {"parent inside", "tilde", "tilde path", "colon prefix"},
    # A deny-if-inside check: a path that can't be resolved (a loop, a NUL) must stop the load, but is_within
    # answers False ("not inside", so allowed). Needs a variant in cortex that raises instead.
    "profile._inside": {"nul"} | _LOOPS,
}
KEEP = {"safe_paths.normalize_rel", "hunter_tools.confine", "profile._inside"}


def _run(fn: Callable[[], Any]) -> Any:
    try:
        out = fn()
    except (ValueError, OSError, RuntimeError, ToolError):
        return REFUSED
    return REFUSED if out is None or out is False or out == [] else out


@pytest.fixture(scope="module")
def table(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict[str, tuple[Any, Any]]]:
    root, outside = _tree(tmp_path_factory.mktemp("oracle"))
    cases = _cases(root, outside)
    return {name: {case: (_run(lambda: local(root, p)), _run(lambda: cortex(root, p))) for case, p in cases.items()}
            for name, (local, cortex) in PAIRS.items()}


def _diff(rows: dict[str, tuple[Any, Any]]) -> tuple[set[str], set[str]]:
    stricter = {c for c, (lo, co) in rows.items() if lo != REFUSED and co == REFUSED}
    gaps = {c for c, (lo, co) in rows.items() if lo == REFUSED and co != REFUSED}
    return stricter, gaps


def test_cortex_refuses_everything_a_moved_helper_refused(table: dict) -> None:
    for name, rows in table.items():
        if name not in KEEP:
            assert not _diff(rows)[1], f"{name}: cortex accepts what the local helper refused"


def test_every_difference_is_pinned(table: dict) -> None:
    # A pin whose helper was renamed, removed, or misspelled is not in the table, so the loop below never
    # sees it and the pin stops guarding anything. Fail on that orphan instead of skipping it.
    orphans = (set(GAPS) | set(STRICTER)) - set(table)
    assert not orphans, f"orphaned pins (no table entry): {sorted(orphans)}"
    for name, rows in table.items():
        stricter, gaps = _diff(rows)
        assert gaps == GAPS.get(name, set()), name
        assert stricter - EITHER == STRICTER.get(name, set()) - EITHER, name


def test_orphaned_pin_fails() -> None:
    """A GAPS/STRICTER key with no table entry must fail, not be skipped by the items() loop."""
    with pytest.raises(AssertionError, match="orphaned pins"):
        test_every_difference_is_pinned({})


def test_a_kept_helper_is_kept_for_a_gap(table: dict) -> None:
    assert {n for n, rows in table.items() if _diff(rows)[1] or n in GAPS} <= KEEP
    assert KEEP <= set(GAPS) | {"safe_paths.normalize_rel"}  # normalize_rel: no disk root to join under


def _same_file(lo: Any, co: Any) -> bool:
    """Do both results name one file? A ``str`` or path-like result is a path, not a literal: a relative,
    trailing-separator, ``..`` or symlinked spelling of the same file is the same file, so those resolve.
    Anything else (``None``, a non-path) compares by value, so a mismatch is False rather than a TypeError."""
    if isinstance(lo, (str, os.PathLike)) and isinstance(co, (str, os.PathLike)):
        return os.path.realpath(lo) == os.path.realpath(co)
    return lo == co


def test_what_both_accept_is_the_same_file(table: dict) -> None:
    for name, rows in table.items():
        for case, (lo, co) in rows.items():
            if REFUSED in (lo, co) or isinstance(lo, (bool, list)) or name in KEEP:
                continue
            assert _same_file(lo, co), (name, case)


def test_the_oracle_compares_most_of_its_table(table: dict) -> None:
    """The same-file check skips refused, bool and list results and whole KEEP helpers. Count what it does compare, so
    a helper whose cases silently stop being compared fails here. 93 are compared today; the floor sits well under."""
    compared = sum(1 for name, rows in table.items() for _case, (lo, co) in rows.items()
                   if name not in KEEP and not (REFUSED in (lo, co) or isinstance(lo, (bool, list))))
    assert compared >= 60, f"only {compared} cases compared: the oracle is skipping most of its table"


def test_string_results_are_the_same_file_in_any_spelling(tmp_path: Path) -> None:
    """A ``str`` result is compared as a path: two spellings of one file must not read as a mismatch."""
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "d").mkdir()
    (tmp_path / "link").symlink_to(tmp_path)
    canonical = str(tmp_path / "a.txt")
    spellings = [canonical,
                 os.path.join(str(tmp_path), "d", os.pardir, "a.txt"),
                 canonical + "/",
                 os.path.join(str(tmp_path / "link"), "a.txt"),
                 os.path.relpath(canonical)]
    for spelled in spellings:
        test_what_both_accept_is_the_same_file({"evidence._inside": {"plain": (canonical, spelled)}})
    with pytest.raises(AssertionError):
        test_what_both_accept_is_the_same_file({"evidence._inside": {"plain": (canonical, str(tmp_path / "d"))}})


def test_non_path_results_compare_by_value_not_realpath() -> None:
    """None and other non-paths are values: equal ones agree, a mismatch is a clean disagreement, not TypeError."""
    assert _same_file(None, None)
    assert _same_file(1, 1)
    assert not _same_file(None, "/tmp/a")
    assert not _same_file("/tmp/a", None)
    # The oracle reports that mismatch as AssertionError, not a crash inside the helper.
    test_what_both_accept_is_the_same_file({"evidence._inside": {"both none": (None, None)}})
    with pytest.raises(AssertionError, match="none vs path"):
        test_what_both_accept_is_the_same_file({"evidence._inside": {"none vs path": (None, "/tmp/a")}})
