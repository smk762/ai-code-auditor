"""Waiver ratchet: no file gains a lint or type waiver, and a waiver that goes lowers the baseline.

A waiver is a comment that switches a check off on its line: ``# noqa`` (bare or with codes, each code counted),
``# type: ignore`` (with or without codes, counted once), ``# nosemgrep``, ``# pragma: no cover``, and the
file-level and other tools' forms (``# ruff: noqa``, ``# flake8: noqa``, ``# mypy: ignore-errors``,
``# pyright: ignore``, ``# nosec``). Agents copy
what they see, so every waiver in the tree reads as permission for the next one. ``tests/waiver_baseline.json``
holds each file's count per kind, and both directions fail:

* a count above the baseline names the file: use the form the check accepts instead (a blind ``except`` that logs
  its traceback with ``exc_info=True`` or ``logger.exception`` needs no ``BLE001``; a shared fixture is registered in
  ``tests/conftest.py``'s ``pytest_plugins``, not imported; a script puts only ``sys.path.insert`` above its
  imports, so ``E402`` has nothing to flag);
* a count below it (a waiver removed, or a file renamed) fails until the baseline is lowered, so it can't grow back
  unnoticed: ``python -m tests.test_waiver_ratchet --lower``. That never raises or adds a count; a rename moves its
  counts by hand.

Comments only: a ``# noqa`` inside a string (a test's sample source) is not a waiver. Fixture trees the scanners
read (``tests/fixtures``) and local checkouts (``.claude``, ``reports``) are out of scope.
"""
from __future__ import annotations

import io
import json
import re
import sys
import tokenize
from collections import Counter
from pathlib import Path

from tests import repo_files as tree

REPO = Path(__file__).resolve().parents[1]
BASELINE = Path(__file__).resolve().parent / "waiver_baseline.json"
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "fixtures", "build", "dist",
             ".claude", "reports", "alembic"}

_NOQA = re.compile(r"#\s*noqa\b(?::\s*((?:[A-Z]+[0-9]+)(?:[,\s]+[A-Z]+[0-9]+)*))?", re.IGNORECASE)
_OTHERS = {
    "type: ignore": re.compile(r"#\s*type:\s*ignore\b"),
    "nosemgrep": re.compile(r"#\s*nosemgrep\b"),
    "pragma: no cover": re.compile(r"#\s*pragma:\s*no\s+cover\b"),
    # file-level and other tools' forms: one of these switches a check off for a whole file
    "file noqa": re.compile(r"#\s*(?:ruff|flake8)\s*:\s*noqa\b", re.IGNORECASE),
    "mypy: ignore-errors": re.compile(r"#\s*mypy:\s*ignore-errors\b"),
    "pyright: ignore": re.compile(r"#\s*pyright:\s*ignore\b"),
    "nosec": re.compile(r"#\s*nosec\b"),
}


def waivers(source: str) -> Counter[str]:
    """Each waiver kind in *source*'s comments: ``noqa: <CODE>`` per code, ``noqa`` for a bare one."""
    out: Counter[str] = Counter()
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type != tokenize.COMMENT:
            continue
        for m in _NOQA.finditer(tok.string):
            codes = re.findall(r"[A-Z]+[0-9]+", (m.group(1) or "").upper())
            out.update([f"noqa: {c}" for c in codes] or ["noqa"])
        out.update(kind for kind, rx in _OTHERS.items() if rx.search(tok.string))
    return out


def scanned() -> list[Path]:
    return [p for p in tree.repo_files("*.py", root=REPO)
            if not SKIP_DIRS.intersection(p.relative_to(REPO).parts[:-1])]


def current() -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for path in scanned():
        if c := waivers(path.read_text(encoding="utf-8")):
            out[path.relative_to(REPO).as_posix()] = dict(sorted(c.items()))
    return dict(sorted(out.items()))


def _baseline() -> dict[str, dict[str, int]]:
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def _diff(more: bool) -> list[str]:
    now, base = current(), _baseline()
    return [f"{f}: {kind} x{n} (baseline {b})"
            for f in sorted(set(now) | set(base))
            for kind in sorted(set(now.get(f, {})) | set(base.get(f, {})))
            if (n := now.get(f, {}).get(kind, 0)) != (b := base.get(f, {}).get(kind, 0)) and (n > b) is more]


def test_no_file_adds_a_waiver() -> None:
    new = _diff(more=True)
    assert not new, (
        "New waivers (see this module's docstring for the forms that need none). Fix the line rather than "
        "silence it; raising the baseline is not the fix.\n  " + "\n  ".join(new))


def test_the_baseline_is_lowered_when_a_waiver_goes() -> None:
    gone = _diff(more=False)
    assert not gone, (
        "Fewer waivers than the baseline: lower it so they can't come back unnoticed "
        "(python -m tests.test_waiver_ratchet --lower; a renamed file moves its counts by hand).\n  "
        + "\n  ".join(gone))


def test_only_comments_count() -> None:
    src = ('x = "# noqa: BLE001"  # noqa: E501, F401 why\n'
           "try:\n    pass\nexcept Exception:  # noqa: BLE001 — one bad repo must not stop the pass\n    pass\n"
           "import faiss  # type: ignore[import]  # noqa\n"
           "h = 1  # nosemgrep: rule.id\n"
           "def f():  # pragma: no cover\n    '''# type: ignore'''\n"
           "# ruff: noqa: E402\n# flake8: noqa\n# mypy: ignore-errors\ny = 2  # pyright: ignore  # nosec\n")
    assert waivers(src) == Counter({"noqa: E501": 1, "noqa: F401": 1, "noqa: BLE001": 1, "type: ignore": 1,
                                    "noqa": 1, "nosemgrep": 1, "pragma: no cover": 1, "file noqa": 2,
                                    "mypy: ignore-errors": 1, "pyright: ignore": 1, "nosec": 1})


def _total(counts: dict[str, dict[str, int]]) -> int:
    return sum(sum(kinds.values()) for kinds in counts.values())


def lower() -> int:
    """Lower each baseline count to today's; never raise one or add one."""
    now, base = current(), _baseline()
    lowered = {f: kept for f, kinds in base.items()
               if (kept := {k: min(n, now.get(f, {}).get(k, 0)) for k, n in kinds.items()
                            if now.get(f, {}).get(k, 0) > 0})}
    BASELINE.write_text(json.dumps(lowered, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"waiver baseline: {_total(base)} -> {_total(lowered)}")
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--lower"]:
        sys.exit(lower())
    sys.exit("usage: python -m tests.test_waiver_ratchet --lower")
