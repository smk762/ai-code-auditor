"""Whether a change to one test file can only keep or strengthen its tests, read from the diff alone.

``autonomy.sensitive_reason`` matches names: ``*secret*`` holds ``auditor/secret_screen.py`` and
``tests/test_secret_screen.py`` alike. A test file this module passes doesn't count as a sensitive path, and the words
of a title don't hold a PR made of nothing else. ``merge_trust.kept_tests`` asks it for every file of a diff, and every
gate that holds a diff gets its answer there, so no two of them differ.

**It is an allowlist.** What it can't show is safe counts as sensitive, so a false hold is the expected mistake:

- a new test file, in a ``tests`` directory and named ``test_*.py``;
- in an existing one: new ``test_*`` functions between the ones there; imports added, none taken away; code at the very
  end of a test, where nothing already there runs after it; plain assertions anywhere in a test's own block, those that
  became the same conditions and more among them.

Everything else holds the file: any other removed or changed line (a changed input weakens a test as surely as a changed
assertion), a helper or fixture added to an existing file, a deleted, renamed, binary or mode-changed file,
``conftest.py``, a file under ``fixtures``. So does added code that skips, returns early, sets an attribute, silences
the linter, or replaces something: by a mock, or by a ``monkeypatch.setattr`` of a name the same test also reads.

Two limits. A diff shows three lines around a change, not the file: a new name that hides an older one is caught by
ruff's F811 in CI, not here, which is why ``noqa`` holds the file. And it reads what a change does to the tests that
were there, not whether a new test is a good one.
"""
from __future__ import annotations

import ast
import posixpath
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from auditor.change_kinds import is_test_file, named_like_a_test

_HUNK_RE = re.compile(r"^@@ -[0-9]+(?:,([0-9]+))? \+[0-9]+(?:,([0-9]+))? @@ ?(.*)")
_HEADERS = ("index ", "--- ", "+++ ", "new file mode 100644")
_CONTEXT = 3  # the unchanged lines git and GitHub show after a change, fewer only at the end of the file
_DECORATORS = frozenset({"pytest.mark.parametrize", "pytest.mark.asyncio", "pytest.mark.anyio"})
# Read anywhere in added code, as a name, an attribute, a keyword argument or a whole string.
_REFUSED = frozenset({
    # a test that doesn't run, or a run that stops
    "skip", "skipif", "skipIf", "skipUnless", "skipTest", "SkipTest", "xfail", "importorskip", "exit", "_exit", "abort",
    "kill", "pytestmark", "pytest_plugins", "collect_ignore", "collect_ignore_glob", "__test__", "autouse", "fail_under",
    # something replaced by another thing, for this test or for those after it
    "setattr", "delattr", "setitem", "delitem", "patch", "mock", "Mock", "MagicMock", "AsyncMock", "create_autospec",
    "__setattr__", "__dict__", "__code__", "__class__", "modules", "reload", "globals", "vars", "locals", "exec", "eval",
    "__import__", "settrace", "setprofile", "mocker", "environ", "putenv",
})
# Methods that change what they are called on: refused on another module's data, which the tests after it read too.
_MUTATORS = frozenset({"clear", "update", "pop", "popitem", "append", "extend", "insert", "remove", "discard", "add"})
_REFUSED_COMMENT = re.compile(r"noqa|ruff\s*:|^\s*#.*coding\s*[:=]", re.IGNORECASE)
# The calls a condition asserted in the middle of a test may make: none of them changes what it reads.
_PURE_CALLS = frozenset({"len", "isinstance", "type", "str", "repr", "bool", "int"})


class _Held(Exception):
    """Why the file is not shown to keep its tests."""


@dataclass(frozen=True)
class _Run:
    """One unbroken group of changed lines, and the unchanged ones either side of it in its hunk."""
    before: list[str]
    removed: list[str]
    added: list[str]
    after: list[str]
    last: bool  # no later change in its hunk, and no later hunk
    within: str  # the top-level line it is under: the last one before it in its hunk, else the hunk header's


def is_test_module(path: str) -> bool:
    """A Python test module where the repo keeps its tests: never one a test name alone makes look like it
    (``auditor/test_auth.py``), a ``conftest.py``, or a file tests load as data."""
    parts = path.split("/")
    return (posixpath.normpath(path) == path and is_test_file(path) and not named_like_a_test(path)
            and parts[-1].startswith("test_") and parts[-1].endswith(".py") and "fixtures" not in parts)


def why_not(path: str, lines: Sequence[str]) -> str:
    """Why this change to *path* may weaken a test, or "" when it is shown not to. *lines* are the file's section of a
    git diff, after its ``diff --git`` line."""
    if not is_test_module(path):
        return "not a test module in a tests directory"
    try:
        new, runs = _runs(lines)
        if new:
            _new_file(runs)
        for run in () if new else runs:
            _changed(run)
    except _Held as exc:
        return str(exc)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        return f"its added lines can't be read as Python on their own ({type(exc).__name__})"
    return ""


def _runs(lines: Sequence[str]) -> tuple[bool, list[_Run]]:
    """Whether the file is new, and its changed runs. Anything in the section this doesn't know holds the file."""
    hunks: list[list[str]] = []
    within: list[str] = []
    new = False
    old_left = new_left = 0
    for ln in lines:
        if old_left > 0 or new_left > 0:
            tag = ln[:1] or " "
            if tag not in " +-\\":
                raise _Held("its diff is cut short")
            old_left -= tag in " -"
            new_left -= tag in " +"
            if tag != "\\":
                hunks[-1].append(tag + ln[1:])
        elif m := _HUNK_RE.match(ln):
            old_left, new_left = int(m.group(1) or 1), int(m.group(2) or 1)
            hunks.append([])
            within.append(m.group(3))
        elif ln.startswith("\\"):
            continue
        elif not hunks and ln.startswith(_HEADERS):
            new = new or ln.startswith("new file mode")
        else:
            raise _Held("it is deleted, renamed, binary or has its mode changed")
    if old_left or new_left or not hunks:
        raise _Held("its diff is cut short")
    return new, [r for i, h in enumerate(hunks) for r in _split(h, within[i], i == len(hunks) - 1)]


def _split(hunk: list[str], within: str, last_hunk: bool) -> list[_Run]:
    out: list[_Run] = []
    i = 0
    while i < len(hunk):
        if hunk[i][0] == " ":
            i += 1
            continue
        j = i
        while j < len(hunk) and hunk[j][0] != " ":
            j += 1
        group, rest = hunk[i:j], hunk[j:]
        before = [x[1:] for x in hunk[:i] if x[0] != "-"]
        top = next((x for x in reversed(before) if re.match(r"[A-Za-z_@]", x)), within)
        out.append(_Run(within=top, before=before, removed=[x[1:] for x in group if x[0] == "-"],
                        added=[x[1:] for x in group if x[0] == "+"],
                        after=[x[1:] for x in rest if x[0] != "-"], last=last_hunk and all(x[0] == " " for x in rest)))
        i = j
    return out


# ── a new file ───────────────────────────────────────────────────────────────

def _new_file(runs: list[_Run]) -> None:
    if len(runs) != 1 or runs[0].removed or runs[0].before or runs[0].after:
        raise _Held("a new file whose diff shows other lines")
    _readable(runs[0].added)
    module = ast.parse("\n".join(runs[0].added))
    _replaces(module)  # over the whole file: a fixture may replace what a test below it reads
    for i, node in enumerate(module.body):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _function(node, helper=not node.name.startswith("test_"))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            _names(node)
        elif isinstance(node, ast.ClassDef):
            _class(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            _names(node)
        elif not (i == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)):
            raise _Held(f"code run on import (line {node.lineno} of the new file)")


def _class(node: ast.ClassDef) -> None:
    for d in node.decorator_list:
        _names(d)
    for sub in node.body:
        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _function(sub, helper=not sub.name.startswith("test_"))
        else:
            _names(sub)


# ── an existing file ─────────────────────────────────────────────────────────

def _changed(run: _Run) -> None:
    _readable(run.added)
    if _imports(run):
        return
    # code at the end of the function above, then new functions: each judged on its own
    at = next((i for i, ln in enumerate(run.added) if _is_code(ln) and re.match(r"(@|def |async def )", ln)),
              len(run.added))
    # a class's own functions are indented once; they are only ever added alone
    if not run.removed and (first := next((ln for ln in run.added if _is_code(ln)), "")) and re.match(
            r" {4}(@|def test_|async def test_)", first):
        _new_functions(run, run.added, run.before, "    ")
        return
    head, tail = run.added[:at], run.added[at:]
    if any(_is_code(ln) for ln in head) or run.removed or not tail:
        _end_of_function(run, head, tail)
        before = [*run.before, *head]
    else:
        before, tail = run.before, run.added
    if any(_is_code(ln) for ln in tail):
        _new_functions(run, tail, before, "")


def _is_code(line: str) -> bool:
    return bool(line.strip()) and not line.lstrip().startswith("#")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _next_code(run: _Run) -> str | None:
    """The first line of code after *run*; None when the file ends there. Held when the diff doesn't show which."""
    if got := next((ln for ln in run.after if _is_code(ln)), None):
        return got
    if run.last and len(run.after) < _CONTEXT:
        return None
    raise _Held("the diff doesn't show what follows an added line")


def _imports(run: _Run) -> bool:
    """Whether *run* is only top-level imports, keeping every name it had."""
    if not run.added or any(not ln.startswith((" ", ")", "#", "import ", "from ")) for ln in
                            (*run.added, *run.removed) if ln.strip()):
        return False
    if _indent(next((ln for ln in run.added if _is_code(ln)), " ")):
        return False
    added, removed = (ast.parse("\n".join(x)).body for x in (run.added, run.removed))
    if not added or not all(isinstance(n, (ast.Import, ast.ImportFrom)) for n in (*added, *removed)):
        return False
    if any(ln.lstrip().startswith("#") for ln in run.removed):
        raise _Held("a removed line")
    if gone := _imported(removed) - _imported(added):
        raise _Held(f"an import taken away ({sorted(gone)[0][1]})")
    for n in added:
        _names(n)
    for module, name, asname in _imported(added) - _imported(removed):
        root = module.split(".")[0]
        if asname or name == "*" or root in ("", "tests", "test", "conftest") or root.startswith("test_"):
            raise _Held(f"an import that may replace what the tests use ({name})")
    return True


def _imported(nodes: Iterable[ast.stmt]) -> set[tuple[str, str, str]]:
    out: set[tuple[str, str, str]] = set()
    for n in nodes:
        if isinstance(n, ast.Import):
            out |= {(a.name, a.name, a.asname or "") for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            out |= {("." * n.level + (n.module or ""), a.name, a.asname or "") for a in n.names}
    return out


def _new_functions(run: _Run, lines: list[str], before: list[str], margin: str) -> None:
    """*lines* are whole new ``test_*`` functions, put between two others."""
    if run.removed:
        raise _Held("a removed line")
    body = [ln[len(margin):] if ln.startswith(margin) else ln.lstrip(" ") for ln in lines]
    if margin and any(ln.strip() and not ln.startswith(margin) for ln in lines):
        raise _Held("added lines at mixed depths")
    above = [*before, *lines[:next(i for i, ln in enumerate(lines) if _is_code(ln))]]
    # past comments: a decorator holds over them, and one written over several lines ends in its closing bracket
    last = next((ln for ln in reversed(above) if _is_code(ln)), "@")
    if last.lstrip()[0] in "@)]}" or above[-1].strip() and not above[-1].lstrip().startswith("#"):
        raise _Held("a new function with no blank line above it: a decorator may move to it")
    after = _next_code(run)
    if after is not None and (_indent(after) > len(margin) or not re.match(r"[@A-Za-z_]", after.lstrip(" "))):
        raise _Held("a new function in the middle of another")
    for node in ast.parse("\n".join(body)).body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not node.name.startswith("test_"):
            raise _Held("something other than a test added beside the tests (a helper, a fixture, a constant)")
        _function(node, helper=False)


def _end_of_function(run: _Run, lines: list[str], new_functions: list[str]) -> None:
    """*lines* end a top-level test, in its own block, so nothing already there runs after them. Plain assertions may
    also be anywhere in that block: one under a ``with pytest.raises`` could satisfy it."""
    code = [ln for ln in lines if _is_code(ln)]
    if not code:
        raise _Held("a removed line" if run.removed else "only comments or blank lines: they may be inside a string")
    depth = 4
    if _indent(code[0]) != depth or not re.match(r"(async )?def test_", run.within):
        raise _Held("a change that isn't in a test's own block")
    if not new_functions:
        if _only_asserts(run, lines, depth):
            return
        after = _next_code(run)
        if after is not None and not re.match(r"[@A-Za-z_]", after):
            raise _Held("a change that isn't at the end of a test")
    if any(ln.strip() and not ln.startswith(" " * depth) for ln in lines):
        raise _Held("added lines at mixed depths")
    module = ast.parse("\n".join(ln[depth:] for ln in lines))
    _replaces(module)
    added = module.body
    for node in added:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            raise _Held("a function added inside a test")
        _names(node)
        _no_return(node)
    if run.removed:
        _stronger(run.removed, added, depth)


def _only_asserts(run: _Run, lines: list[str], depth: int) -> bool:
    """Whether *lines* are assertions that only read, at the depth of the code after them: what was asserted there
    before is asserted still, and nothing below runs on other values."""
    if any(ln.strip() and not ln.startswith(" " * depth) for ln in (*lines, *run.removed)):
        return False
    after = next((ln for ln in run.after if _is_code(ln)), None)
    if after is None or _indent(after) != depth:
        return False
    try:
        added = ast.parse("\n".join(ln[depth:] for ln in lines)).body
    except SyntaxError:
        return False
    if not all(isinstance(n, ast.Assert) for n in added):
        return False
    old = {ast.dump(x) for n in ast.parse("\n".join(ln[depth:] for ln in run.removed)).body
           for x in (_conditions(n) if isinstance(n, ast.Assert) else [])}
    for node in added:
        for cond in _conditions(node) if isinstance(node, ast.Assert) else []:
            if ast.dump(cond) not in old and any(
                    isinstance(n, (ast.NamedExpr, ast.Await, ast.Yield, ast.YieldFrom, ast.comprehension)) or
                    isinstance(n, ast.Call) and not (isinstance(n.func, ast.Name) and n.func.id in _PURE_CALLS)
                    for n in ast.walk(cond)):
                return False
    if run.removed:
        _stronger(run.removed, added, depth)
    return True


def _stronger(removed: list[str], added: list[ast.stmt], depth: int) -> None:
    """Every removed line was an assertion, and the same conditions are still asserted, in order."""
    if any(not _is_code(ln) or not ln.startswith(" " * depth) for ln in removed):
        raise _Held("a removed line")
    left = iter(added)
    for old in ast.parse("\n".join(ln[depth:] for ln in removed)).body:
        if not isinstance(old, ast.Assert):
            raise _Held("a removed line that isn't an assertion")
        want = [ast.dump(x) for x in _conditions(old)]
        for new in left:
            if not isinstance(new, ast.Assert):
                raise _Held("code put in front of an assertion that changed")
            got = _conditions(new)
            have = [ast.dump(x) for x in got]
            if have[:len(want)] == want:
                break
            if any(isinstance(n, (ast.Call, ast.Await)) for x in got for n in ast.walk(x)):
                raise _Held("an assertion changed")
        else:
            raise _Held("an assertion removed or changed")


def _conditions(node: ast.Assert) -> list[ast.expr]:
    """What an assertion asserts, each side of a top-level ``and`` apart."""
    t = node.test
    return list(t.values) if isinstance(t, ast.BoolOp) and isinstance(t.op, ast.And) else [t]


# ── any added code ───────────────────────────────────────────────────────────

def _readable(lines: Iterable[str]) -> None:
    for ln in lines:
        # a lone carriage return or form feed ends a line for Python and not for the diff
        if not ln.isprintable():
            raise _Held("an added line with a tab, a control character or an invisible one")
        if _REFUSED_COMMENT.search(ln):
            raise _Held("an added line that silences the linter or names an encoding")


def _function(node: ast.FunctionDef | ast.AsyncFunctionDef, *, helper: bool) -> None:
    for d in node.decorator_list:
        call = d.func if isinstance(d, ast.Call) else d
        if not helper and ast.unparse(call) not in _DECORATORS:
            raise _Held(f"a new test under @{ast.unparse(call)[:60]}")
    _names(node)
    if not helper:
        for sub in node.body:
            _no_return(sub)


def _no_return(node: ast.AST) -> None:
    """Held when a test returns early: a ``return`` of its own, not of a function inside it."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
        return
    if isinstance(node, ast.Return):
        raise _Held("a test that returns early")
    for sub in ast.iter_child_nodes(node):
        _no_return(sub)


def _replaces(node: ast.AST) -> set[ast.AST]:
    """The ``monkeypatch.setattr`` functions called in *node* (pytest undoes those after the test), each shown to
    replace something *node* doesn't name anywhere else: a test that replaces what it then reads tests its own fake."""
    calls: dict[ast.AST, tuple[str, ast.AST]] = {}
    for n in ast.walk(node):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "setattr"
                and isinstance(n.func.value, ast.Name) and n.func.value.id == "monkeypatch"):
            at = 0 if len(n.args) == 2 else 1
            name = n.args[at] if len(n.args) in (2, 3) else None
            if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
                raise _Held("it replaces something by monkeypatch that it doesn't name")
            calls[n.func] = (name.value.rsplit(".", 1)[-1], name)
    replaced = {name for name, _ in calls.values()}
    for n in ast.walk(node):
        if (said := n.id if isinstance(n, ast.Name) else n.attr if isinstance(n, ast.Attribute) else "") in replaced:
            raise _Held(f"it replaces what it tests by monkeypatch ({said})")
    return set(calls)


def _shared(node: ast.expr) -> bool:
    """Whether *node* reads like a module's own data (``rules.TABLE``, ``TABLE``), not a value the test made."""
    name = node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""
    return name.lstrip("_").isupper()


def _names(node: ast.AST) -> None:
    """Held when *node* names anything in :data:`_REFUSED`, or changes what the tests after it would read."""
    undone = _replaces(node)
    for n in ast.walk(node):
        if n in undone:
            continue
        said: list[str] = []
        if isinstance(n, ast.Name):
            said = [n.id]
        elif isinstance(n, ast.Attribute):
            said = [n.attr]
            if n.attr in _MUTATORS and _shared(n.value):
                raise _Held(f"it changes a module's data (.{n.attr})")
            if isinstance(n.ctx, (ast.Store, ast.Del)) and not (isinstance(n.value, ast.Name) and n.value.id == "self"):
                raise _Held(f"it sets or deletes an attribute ({n.attr})")
        elif isinstance(n, ast.Subscript):
            if isinstance(n.ctx, (ast.Store, ast.Del)) and _shared(n.value):
                raise _Held("it changes a module's data")
        elif isinstance(n, ast.arg):
            said = [n.arg]
        elif isinstance(n, ast.keyword):
            said = [n.arg or ""]
        elif isinstance(n, ast.alias):
            said = [*n.name.split("."), n.asname or ""]
        elif isinstance(n, ast.Constant) and isinstance(n.value, str):
            said = [n.value]
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            said = [n.name]
            if n.name.startswith("pytest_"):
                raise _Held("a pytest hook")
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            raise _Held("it rebinds an outer name")
        if hit := next((s for s in said if s in _REFUSED), ""):
            raise _Held(f"it uses {hit!r}")
