"""Tests that a change removed: what the fix loop asks before it validates, commits or pushes a session's edits.

On 2026-12-23 a session sent to fix the formatting of argus-echo #307 rewrote ``tests/test_repo_rules.py`` from memory:
about 1,350 lines of tests went, it reported "fixed formatting", and the loop pushed it. Every prompt says never to
delete a test. Nothing looked.

A test is known by its file and its name: a Python ``test*`` function (with its class), the title of a JavaScript
``test``/``it``, a Go ``Test*``/``Fuzz*`` function, a Rust ``#[test]``. One that turns up in another file under the same name has moved
and isn't lost. A renamed one is: from here a rename and a deletion with a new test beside it look the same, and a
person can tell them apart.

A merge has two sides. A test both have, or one side added, must be in the result; one that a side deleted may go.

It reads names, not bodies: a Python test skipped, or any test emptied or weakened, under its own name is not seen here.
"""
from __future__ import annotations

import ast
import re
import subprocess
from collections.abc import Callable, Iterable
from pathlib import Path

from auditor.change_kinds import is_test_file
from auditor.textio import LENIENT_TEXT

Key = tuple[str, str]  # (path, test name)
Read = Callable[[str], str]  # path → its text, "" when the file isn't there

_PY_DEF = re.compile(r"^[ \t]*(?:async[ \t]+)?def[ \t]+(test\w*)", re.MULTILINE)
_JS = re.compile(r"""^[ \t]*(?:test|it)(?:\.(?!skip|todo)\w+)*(?:\([^()\n]*\))?\(\s*(?:"((?:[^"\\\n]|\\.)+)"|'((?:[^'\\\n]|\\.)+)'|`((?:[^`\\]|\\.)+)`)""",
                 re.MULTILINE)
_GO = re.compile(r"^func[ \t]+((?:Test|Fuzz)\w*)\(", re.MULTILINE)
_RUST = re.compile(r"#\[(?:\w+::)*test\b[^\]]*\]\s*(?:#\[[^\]]*\]\s*)*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+(\w+)")
_JS_SUFFIXES = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")


def _python(text: str) -> set[str]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return set(_PY_DEF.findall(text))  # no classes: a file that doesn't parse is still compared by name
    got: set[str] = set()

    def walk(node: ast.AST, inside: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if child.name.startswith("test"):  # not what it defines inside: pytest doesn't collect that
                    got.add(inside + child.name)
            elif isinstance(child, ast.ClassDef):
                walk(child, f"{inside}{child.name}::")
            elif isinstance(child, ast.stmt):  # if, try, with: a test can be defined under one
                walk(child, inside)

    walk(tree, "")
    return got


def may_hold_tests(path: str) -> bool:
    return is_test_file(path) or path.endswith(("_test.go", ".rs"))  # Rust keeps its tests beside the code


def names(path: str, text: str) -> set[str]:
    """The tests that *text*, the file *path*, defines."""
    if path.endswith(".py"):
        return _python(text)
    if path.endswith(_JS_SUFFIXES):
        return {a or b or c for a, b, c in _JS.findall(text)}
    if path.endswith(".go"):
        return set(_GO.findall(text))
    return set(_RUST.findall(text)) if path.endswith(".rs") else set()


def lost(paths: Iterable[str], after: Read, side: Read, other: Read | None = None, base: Read | None = None) -> list[Key]:
    """The tests in *paths* that must be in *after* and aren't. *side* is the tree before the change. For a merge,
    *other* is the side merged in and *base* where the two parted."""
    paths = sorted(set(paths))

    def keys(read: Read) -> set[Key]:
        return {(p, n) for p in paths for n in names(p, read(p))}

    now, mine = keys(after), keys(side)
    must, known = mine, mine
    if other is not None and base is not None:
        theirs, old = keys(other), keys(base)
        must, known = (mine & theirs) | (mine - old) | (theirs - old), mine | theirs
    moved = {_bare(n) for _p, n in now - known}
    return sorted(k for k in must - now if _bare(k[1]) not in moved)


def _bare(name: str) -> str:
    """A test's name without its class: moving it into or out of one keeps the test."""
    return name.rsplit("::", 1)[-1]


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, timeout=120,
                          **LENIENT_TEXT).stdout


def in_worktree(root: Path, *, merging: str = "") -> list[Key]:
    """The tests that *root*'s files lost since ``HEAD``, before anything is committed. *merging* names the commit a
    started merge brings in. Raises when git can't answer: nothing is known then, so nothing may be pushed on it."""
    def at(ref: str) -> Read:
        there = set(_git(root, "ls-tree", "-r", "--name-only", "-z", "--full-tree", ref).split("\0"))
        return lambda path: _git(root, "show", f"{ref}:{path}") if path in there else ""

    def here(path: str) -> str:
        file = root / path
        return file.read_text(encoding="utf-8", errors="replace") if file.is_file() and not file.is_symlink() else ""

    changed: set[str] = set()
    for ref in ("HEAD", merging) if merging else ("HEAD",):
        changed |= set(_git(root, "diff", "--name-only", "--no-renames", "-z", ref).split("\0"))
    changed |= set(_git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0"))
    paths = [p for p in changed if p and may_hold_tests(p)]
    if not merging:
        return lost(paths, here, at("HEAD"))
    return lost(paths, here, at("HEAD"), at(merging), at(_git(root, "merge-base", "HEAD", merging).strip()))
