"""Tests that a change removed: what the fix loop asks before it validates, commits or pushes a session's edits.

On 2026-12-23 a session sent to fix the formatting of argus-echo #307 rewrote ``tests/test_repo_rules.py`` from memory:
about 1,350 lines of tests went, it reported "fixed formatting", and the loop pushed it. Every prompt says never to
delete a test. Nothing looked.

A test is known by its file and its name: a Python ``test*`` function (with its class), the title of a JavaScript
``test``/``it`` (its first argument as written, where that is no plain string), a Go ``Test*``/``Fuzz*`` function, a
Rust ``#[test]``, a Solidity ``test*``/``invariant*`` function. One that turns up in another file under the same name
has moved and isn't lost. A renamed one is: from here a rename and a deletion with a new test beside it look the same,
and a person can tell them apart.

A merge has two sides. A test both have, or one side added, must be in the result; one that a side deleted may go. Two
different tests of one name that each side added to the same file count as the same test.

It reads names, not bodies: a test emptied, weakened, commented out in a block or skipped under its own name is not
seen here (JavaScript's ``it.skip`` and ``it.todo`` are: they count as gone).
"""
from __future__ import annotations

import ast
import os
import re
import subprocess
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from argus_cortex.fs import PathRefused, safe_join

from auditor.change_kinds import is_test_file

Key = tuple[str, str]  # (path, test name)
Read = Callable[[str], str]  # path → its text, "" when the file isn't there

_PY_DEF = re.compile(r"^[ \t]*(?:async[ \t]+)?def[ \t]+(test\w*)", re.MULTILINE)
_JS = re.compile(r"^[ \t]*(?:test|it)(?=[.(`])", re.MULTILINE)
_JS_WORD = re.compile(r"\.(\w+)")
_SPACE = re.compile(r"\s*")  # always matches; reads past any run of whitespace, however long
_JS_STRING = re.compile(r"""\s*(["'`])((?:(?!\1)[^\\]|\\.){0,2000})\1\s*[,)]""", re.DOTALL)
_JS_SUFFIXES = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")
_JS_TAKES = ("each", "for", "skipIf", "runIf")  # take arguments of their own before the title
_JS_RUNS = (*_JS_TAKES, "only", "concurrent", "sequential", "fails", "failing")  # any other word is no test that runs
_JS_SCAN = 4000  # characters read for one bracketed argument; past it, the test is known by its first line
_GO = re.compile(r"^func[ \t]+(?:\([^()\n]*\)[ \t]*)?((?:Test|Fuzz)\w*)\(", re.MULTILINE)
_RUST_TEST = re.compile(r"\s*#\[(?:\w+::)*(?:test|rstest|test_case)\b")
_RUST_FN = re.compile(r"\bfn\s+(\w+)")
_SOL = re.compile(r"^[ \t]*function[ \t]+((?:test|invariant)\w*)[ \t]*\(", re.MULTILINE)


def _python(text: str) -> list[str]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return _PY_DEF.findall(text)  # no classes: a file that doesn't parse is still compared by name
    got: dict[str, None] = {}  # once each: a second definition of a name replaces the first
    todo: list[tuple[ast.AST, str]] = [(tree, "")]
    while todo:
        node, inside = todo.pop()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if child.name.startswith("test"):  # not what it defines inside: pytest doesn't collect that
                    got[inside + child.name] = None
            elif isinstance(child, ast.ClassDef):
                todo.append((child, f"{inside}{child.name}::"))
            elif not isinstance(child, ast.expr):  # if, try, except, with, match: a test can be defined under one
                todo.append((child, inside))
    return list(got)


_JS_REGEX_KW = frozenset({
    "await", "case", "delete", "else", "in", "instanceof", "new", "of", "return", "throw", "typeof", "void", "yield",
})
_JS_REGEX_AFTER = frozenset("([{,;=:?!&|^~*%<>")


def _regex_end(text: str, i: int, end: int) -> int:
    """Index after the JS regex literal starting at ``text[i] == '/'``, or -1 when none closes on the line."""
    j, in_class = i + 1, False
    while j < end:
        rc = text[j]
        if rc in "\n\r":
            return -1
        if rc == "\\":
            j += 2
            continue
        if in_class:
            if rc == "]":
                in_class = False
        elif rc == "[":
            in_class = True
        elif rc == "/":
            j += 1
            while j < end and (text[j].isalnum() or text[j] in "_$"):
                j += 1
            return j
        j += 1
    return -1


def _past(text: str, at: int) -> int:
    """Where the bracket or template string that opens at *at* has closed, or -1 when it doesn't within reach."""
    closes, i = {"(": ")", "[": "]", "{": "}"}, at
    stack: list[str] = []
    end = min(len(text), at + _JS_SCAN)
    prev_char, prev_word, inc_dec = "", "", False
    while i < end:
        c = text[i]
        if stack and stack[-1] in "'\"`":
            if c == "\\":
                i += 1
            elif c == stack[-1]:
                stack.pop()
                prev_char, prev_word, inc_dec = c, "", False
            elif c == "\n" and stack[-1] != "`":
                stack.pop()
        elif c in "'\"`":
            stack.append(c)
        elif text.startswith("//", i):
            i = text.find("\n", i)
            if i < 0:
                return -1
        elif text.startswith("/*", i):
            i = text.find("*/", i) + 1
            if i <= 0:
                return -1
        elif c == "/" and (prev_char in _JS_REGEX_AFTER or (prev_char in "+-" and not inc_dec)
                           or prev_word in _JS_REGEX_KW) and (rx := _regex_end(text, i, end)) > i:
            prev_char, prev_word, inc_dec = "/", "", False
            i = rx
            continue
        else:
            if c in closes:
                stack.append(closes[c])
            elif stack and c == stack[-1]:
                stack.pop()
            if not c.isspace():
                if c.isalnum() or c in "_$":
                    prev_word = (prev_word + c) if (prev_char.isalnum() or prev_char in "_$") else c
                    inc_dec = False
                else:
                    inc_dec = c in "+-" and prev_char == c
                    prev_word = ""
                prev_char = c
        i += 1
        if not stack:
            return i
    return -1


def _javascript(text: str) -> list[str]:
    got = []
    for m in _JS.finditer(text):
        at, off = m.end(), False
        while True:  # .each(table), .each`table`, .skipIf(x), .only: what stands between the word and its arguments
            if word := _JS_WORD.match(text, at):
                off, at = off or word[1] not in _JS_RUNS, word.end()
                if word[1] in _JS_TAKES and text[at:at + 1] in ("(", "`"):
                    at = _past(text, at)
                    if at < 0:
                        break
                    if space := _SPACE.match(text, at):  # always matches; the guard is for the type checker
                        at = space.end()
            else:
                break
        if off:
            continue
        if at >= 0 and text[at:at + 1] != "(":
            continue  # a call this file makes of something else named it or test
        title = _JS_STRING.match(text, at + 1) if at >= 0 else None
        if title:
            got.append(re.sub(r"\\(['\"`])", r"\1", title[2]))
        else:  # a computed title, or a table too long to read past: known by the line it starts on
            line = m.start() if at < 0 else at + 1
            got.append(" ".join(text[line:line + 200].strip().split("\n", 1)[0].split()))
    return got


def _rust(text: str) -> list[str]:
    got, marked = [], False
    for line in text.splitlines():
        marked = marked or bool(_RUST_TEST.match(line))
        if fn := _RUST_FN.search(line):
            if marked:
                got.append(fn[1])
            marked = False
    return got


def may_hold_tests(path: str) -> bool:
    return is_test_file(path) or path.endswith(("_test.go", ".t.sol", ".rs"))  # Rust keeps its tests beside the code


def names(path: str, text: str) -> list[str]:
    """The tests that *text*, the file *path*, defines, in its order; a name defined twice is there twice."""
    if path.endswith(".py"):
        return _python(text)
    if path.endswith(_JS_SUFFIXES):
        return _javascript(text)
    for suffix, pattern in ((".go", _GO), (".sol", _SOL)):
        if path.endswith(suffix):
            return pattern.findall(text)
    return _rust(text) if path.endswith(".rs") else []


def lost(paths: Iterable[str], after: Read, side: Read, other: Read | None = None, base: Read | None = None) -> list[Key]:
    """The tests in *paths* that must be in *after* and aren't. *side* is the tree before the change. For a merge,
    *other* is the side merged in and *base* where the two parted."""
    paths = sorted(set(paths))

    def count(read: Read) -> Counter[Key]:
        return Counter((p, n) for p in paths for n in names(p, read(p)))

    now, mine = count(after), count(side)
    must = known = mine
    if other is not None and base is not None:
        theirs, old = count(other), count(base)
        known = mine | theirs
        # neither side dropped one: the fuller side counts. One did: the other may follow it.
        must = Counter({k: known[k] if min(mine[k], theirs[k]) >= old[k] else min(mine[k], theirs[k]) for k in known})
    moved = Counter(_bare(n) for (_p, n), k in (now - known).items() for _ in range(k))
    gone = []
    for key in sorted((must - now).elements()):
        if moved[_bare(key[1])]:  # one new test excuses one missing one, not every namesake
            moved[_bare(key[1])] -= 1
        else:
            gone.append(key)
    return gone


def _bare(name: str) -> str:
    """A test's name without its class: moving it into or out of one keeps the test."""
    return name.rsplit("::", 1)[-1]


class Tree:
    """The regular files of commit *ref* in *root*. Git runs with the checkout's hooks off, in *env*."""

    def __init__(self, root: Path, ref: str, env: Mapping[str, str] | None = None):
        self.root, self.env = root, env
        self.blobs: dict[str, str] = {}
        for row in _git(root, "ls-tree", "-r", "-z", "--full-tree", ref, env=env).split(b"\0"):
            head, _, path = row.partition(b"\t")
            if head.startswith(b"100"):  # not a symlink, not a submodule
                self.blobs[os.fsdecode(path)] = head.split()[2].decode()

    def read(self, path: str) -> bytes | None:
        """The file's bytes, None when *ref* has no such file."""
        sha = self.blobs.get(path)
        return None if sha is None else _git(self.root, "cat-file", "blob", sha, env=self.env)

    def text(self, path: str) -> str:
        return (self.read(path) or b"").decode("utf-8", "replace")


def _git(root: Path, *args: str, env: Mapping[str, str] | None = None) -> bytes:
    return subprocess.run(["git", "-C", str(root), "-c", f"core.hooksPath={os.devnull}", *args], check=True,
                          capture_output=True, timeout=120, env=None if env is None else dict(env)).stdout


def in_worktree(root: Path, *, merging: str = "", env: Mapping[str, str] | None = None) -> list[Key]:
    """The tests that *root*'s files lost since ``HEAD``, before anything is committed. *merging* names the commit a
    started merge brings in. Raises when git can't answer: nothing is known then, so nothing may be pushed on it."""
    def here(path: str) -> str:
        try:
            file = safe_join(root, path)
        except PathRefused:  # a symlink that leads out of the tree: no test of this repo
            return ""
        return file.read_bytes().decode("utf-8", "replace") if file.is_file() else ""

    changed: set[bytes] = set()
    for ref in ("HEAD", merging) if merging else ("HEAD",):
        changed |= set(_git(root, "diff", "--name-only", "--no-renames", "--no-ext-diff", "-z", ref, env=env).split(b"\0"))
    changed |= set(_git(root, "ls-files", "--others", "--exclude-standard", "-z", env=env).split(b"\0"))
    paths = [p for p in map(os.fsdecode, changed) if p and may_hold_tests(p)]
    if not paths:
        return []
    mine = Tree(root, "HEAD", env)
    if not merging:
        return lost(paths, here, mine.text)
    base = _git(root, "merge-base", "HEAD", merging, env=env).decode().strip()
    return lost(paths, here, mine.text, Tree(root, merging, env).text, Tree(root, base, env).text)
