"""Patch quality for the fixer eval (#675): what a fix costs to keep, measured beside whether it works.

Correctness (``fixer_eval.judge``'s ``correct``) and quality are separate axes. Two fixers can pass the same
hidden tests while one leaves a scoped change and the other a sprawl, so quality is never folded into
``correct`` and never decides it. Every number is read from the trees, with no model:

==================  ==========================================================================================
``code_added``      Lines added (and ``code_removed`` removed) in changed non-test text files.
``test_added``      The same for test files (``test_removed`` likewise): the fixer's own tests, which the judge
                    replaces with the hidden ones but which stay in the repo.
``files``           Changed files; ``off_target`` the non-test ones besides the cited file.
``vs_reference``    Code lines changed (added + removed) over the reference fix's in the cited file. ``None``
                    when there is no reference or it is empty, or it changed no line.
``new_workarounds`` Workaround comments (``auditor.workaround``) in changed files beyond the base's count of
                    the same comment there.
``new_cycles``      Module cycles (``auditor.structure``) in the patched tree that no base cycle contains, and
``new_private_imports`` private imports it has and the base lacks. Both ``None`` (unknown, never 0) when a
                    scan failed or the patch left a Python file the scan can't read; 0 without a scan when no
                    Python file changed.
==================  ==========================================================================================

Like the rest of #167's rows, nothing that resolves, closes or measures packs reads these.
"""
from __future__ import annotations

import difflib
import subprocess
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from auditor import structure, workaround
from auditor.evidence import is_test_file

Scan = Callable[[dict[str, str]], dict[str, Any]]


def _lines(data: bytes | None) -> list[str] | None:
    """*data* as lines, or None for a binary file (counted as a file, never as lines)."""
    if data is None:
        return []
    if b"\0" in data[:8192]:
        return None
    return data.decode("utf-8", "replace").splitlines()


# ``SequenceMatcher(..., autojunk=False)`` is exact, but quadratic on repeated lines
# (generated code, large JSON, long blank runs). Exact diffs stay at or under
# ``_EXACT_DIFF_LINES`` a side, where that worst case is still cheap. Larger sides use
# the default junk heuristic. Past ``_MAX_DIFF_LINES`` we do not align at all.
_EXACT_DIFF_LINES = 800
_MAX_DIFF_LINES = 2_000
_BOUNDED_COUNT = _MAX_DIFF_LINES


def _bounded_line_counts(a: list[str], b: list[str]) -> tuple[int, int]:
    """(added, removed) without aligning. Each figure is capped at ``_BOUNDED_COUNT``.

    Matching lines cancel regardless of order. That is linear in the lines already held, so an
    oversized file cannot force the quadratic matcher or an unbounded quality figure."""
    if a == b:
        return 0, 0
    ca, cb = Counter(a), Counter(b)
    added = min(sum((cb - ca).values()), _BOUNDED_COUNT)
    removed = min(sum((ca - cb).values()), _BOUNDED_COUNT)
    return added, removed


def line_counts(old: bytes | None, new: bytes | None) -> tuple[int, int]:
    """(added, removed) lines from *old* to *new*; a missing side is an empty file, a binary one counts 0.

    A side longer than ``_MAX_DIFF_LINES`` is not aligned — ``autojunk=False`` is quadratic on repeated
    lines — and contributes a capped count instead. Sides past ``_EXACT_DIFF_LINES`` still align, but
    with the default junk heuristic."""
    a, b = _lines(old), _lines(new)
    if a is None or b is None:
        return 0, 0
    if len(a) > _MAX_DIFF_LINES or len(b) > _MAX_DIFF_LINES:
        return _bounded_line_counts(a, b)
    added = removed = 0
    # Default autojunk once either side leaves the exact-diff budget: popular lines stay junk.
    autojunk = len(a) > _EXACT_DIFF_LINES or len(b) > _EXACT_DIFF_LINES
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=autojunk).get_opcodes():
        if tag in ("replace", "delete"):
            removed += i2 - i1
        if tag in ("replace", "insert"):
            added += j2 - j1
    return added, removed


def workaround_comments(rel: str, data: bytes | None) -> Counter:
    """(kind, comment) -> count for the workaround comments in one file, by ``auditor.workaround``'s rules."""
    if data is None or not workaround.scanned(rel) or len(data) > workaround.MAX_FILE_BYTES:
        return Counter()
    text = data.decode("utf-8", "replace")
    if workaround.generated(text):
        return Counter()  # generated comments are a copied description, not a new workaround
    lines = text.splitlines()
    out: Counter = Counter()
    for line_no, comment in workaround.comments(rel, text):
        if kind := workaround.classify(comment, lines, line_no):
            out[(kind, " ".join(comment.split()))] += 1
    return out


def _python(snapshot: dict[str, bytes]) -> dict[str, str]:
    return {k: v.decode("utf-8-sig", "replace") for k, v in snapshot.items() if structure.in_scope(k)}


def structure_delta(before: dict[str, bytes], after: dict[str, bytes], changed: list[str],
                    scan: Scan) -> dict[str, int | None]:
    """New cycles and private imports the patch brings, or ``None`` for each when it can't be told."""
    if not any(structure.in_scope(c) for c in changed):
        return {"new_cycles": 0, "new_private_imports": 0}
    base, patched = scan(_python(before)), scan(_python(after))
    unknown: dict[str, int | None] = {"new_cycles": None, "new_private_imports": None}
    if base.get("error") or patched.get("error"):
        return unknown
    if set(patched.get("unparsed") or ()) - set(base.get("unparsed") or ()):
        return unknown
    was = [set(c["members"]) for c in base.get("cycles") or ()]
    new_cycles = [c for c in patched.get("cycles") or () if not any(set(c["members"]) <= w for w in was)]
    old_keys = {p["key"] for p in base.get("private_imports") or ()}
    new_private = {p["key"] for p in patched.get("private_imports") or ()} - old_keys
    return {"new_cycles": len(new_cycles), "new_private_imports": len(new_private)}


def measure(before: dict[str, bytes], after: dict[str, bytes], *, cited: str, reference: bytes | None = None,
            scan: Scan = structure.scan_sources_isolated) -> dict[str, Any]:
    """The quality block for one run: *before* is the base snapshot, *after* the fixer's (repo path -> bytes),
    *cited* the pack's file and *reference* that file as the reference fix left it (None or empty: no
    reference)."""
    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    q: dict[str, Any] = {"code_added": 0, "code_removed": 0, "test_added": 0, "test_removed": 0,
                         "files": len(changed), "off_target": 0, "new_workarounds": 0}
    for rel in changed:
        added, removed = line_counts(before.get(rel), after.get(rel))
        side = "test" if is_test_file(rel) else "code"
        q[f"{side}_added"] += added
        q[f"{side}_removed"] += removed
        if side == "code" and rel != cited:
            q["off_target"] += 1
        grew = workaround_comments(rel, after.get(rel)) - workaround_comments(rel, before.get(rel))
        q["new_workarounds"] += sum(grew.values())
    ref = sum(line_counts(before.get(cited), reference)) if reference else 0
    q["vs_reference"] = round((q["code_added"] + q["code_removed"]) / ref, 2) if ref else None
    return {**q, **structure_delta(before, after, changed, scan)}


def read_reference(mirror: Path, sha: str, rel: str, show: Callable[..., bytes]) -> bytes | None:
    """The cited file as the reference commit left it; None without a commit, or if it was deleted there."""
    if not sha:
        return None
    try:
        return show(mirror, "cat-file", "blob", f"{sha}:{rel}")
    except subprocess.CalledProcessError:  # the reference is optional: no blob means no ratio, not a failed judge
        return None
