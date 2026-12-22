"""Missing-timeout class guard (``pack-class-missing-timeout``, CWE-400, #1146).

A wait on a child process or on the network names how long it may last. The rules that fail CI are argus-ci's,
run over this repo by the suite-rules workflow and never copied here: ``subprocess-timeout`` (``subprocess.run``
and its siblings, and ``Popen``'s ``communicate()`` and ``wait()``, with no timeout) and ``missing-timeout`` (ruff
``S113``: a ``requests`` or ``httpx`` call with none). The class pack records them as ``suite:`` rules, so the
proof, the seeded eval and child closure run the same rules.

This file holds the repo's side:

* the baseline was written with both rules and grandfathers no hit, so a new unbounded wait fails CI;
* the stricter stdlib half (:func:`findings`), which also reports what those rules can't see: ``timeout=None``
  written out, a child annotated ``Popen | None`` or waited on in the expression that builds it, and ``urlopen``
  with no timeout (``S113`` doesn't read ``urllib``; this repo fetches through ``auditor.http_open.urlopen``, whose
  ``timeout`` is required).

A comment waives nothing here (the waiver ratchet lets no file gain one). A wait that is meant to last as long
as its child is listed in ``ALLOWED`` with its count and the reason; the list only shrinks.

It fires on ``fixtures/missing_timeout_guard/unguarded.py`` and stays quiet on ``guarded.py``. Tests are out of
scope, as they are for the suite rules; ``test_subprocess_timeouts`` holds the packages' ``subprocess`` calls
without any waiver.
"""
from __future__ import annotations

import ast
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests import repo_files as tree

REPO = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "missing_timeout_guard"
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "fixtures", "build", "dist",
             ".claude", "reports", "alembic", "tests"}
SUITE_RULES = {"missing-timeout", "subprocess-timeout"}
CHILD = "subprocess-timeout"
FETCH = "urlopen-timeout"
_ONE_CALL = {"run", "call", "check_call", "check_output"}
# path → (hits, why): waits with no set length. A stale entry fails, so the list only shrinks.
ALLOWED: dict[str, tuple[int, str]] = {
    "auditor/audit_api.py": (1, "the audit pipeline a run starts has no set length; cancel_run is what ends one"),
}


def _no_timeout(call: ast.Call, *, positional: int | None = None) -> bool:
    """Whether *call* names no timeout: no ``timeout=`` (or ``timeout=None``), no ``**mapping`` that may carry one,
    and fewer than *positional* arguments, where the timeout can be given by position."""
    for k in call.keywords:
        if k.arg is None:
            return False
        if k.arg == "timeout":
            return isinstance(k.value, ast.Constant) and k.value.value is None
    return positional is None or len(call.args) < positional


def _is_popen(node: ast.AST | None, modules: set[str], names: dict[str, str]) -> bool:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):  # an annotation: subprocess.Popen | None
        return _is_popen(node.left, modules, names) or _is_popen(node.right, modules, names)
    if isinstance(node, ast.Subscript):  # an annotation: subprocess.Popen[str], Optional[subprocess.Popen]
        of = node.value
        if (of.attr if isinstance(of, ast.Attribute) else getattr(of, "id", "")) in ("Optional", "Union"):
            inner = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
            return any(_is_popen(n, modules, names) for n in inner)
        node = of
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Attribute):
        return node.attr == "Popen" and isinstance(node.value, ast.Name) and node.value.id in modules
    return isinstance(node, ast.Name) and names.get(node.id) == "Popen"


_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _own(scope: ast.AST):
    """The nodes of *scope* itself: a function inside it is a scope of its own."""
    todo = list(ast.iter_child_nodes(scope))
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, _FUNCS):
            todo.extend(ast.iter_child_nodes(node))


def _children(nodes: list[ast.AST], modules: set[str], names: dict[str, str]) -> set[str]:
    """What a Popen is bound to among *nodes*, as written: ``proc``, ``self._proc``."""
    out: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Assign) and _is_popen(node.value, modules, names):
            out |= {ast.unparse(t) for t in node.targets}
        elif isinstance(node, ast.AnnAssign) and (_is_popen(node.value, modules, names)
                                                  or _is_popen(node.annotation, modules, names)):
            out.add(ast.unparse(node.target))
        elif isinstance(node, ast.withitem) and node.optional_vars and _is_popen(node.context_expr, modules, names):
            out.add(ast.unparse(node.optional_vars))
        elif isinstance(node, ast.arg) and _is_popen(node.annotation, modules, names):
            out.add(node.arg)
    return out


def findings(path: Path) -> list[tuple[int, str]]:
    """``(line, code)`` for each wait in *path* with no timeout."""
    module = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    everything = list(ast.walk(module))
    modules: set[str] = set()     # names the subprocess module goes by here
    names: dict[str, str] = {}    # a name imported from it → what it is there
    for node in everything:
        if isinstance(node, ast.Import):
            modules |= {a.asname or a.name for a in node.names if a.name == "subprocess"}
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            names |= {a.asname or a.name: a.name for a in node.names}
    # An attribute (self._proc) is the same child in every method; a plain name only in the function that binds it.
    shared = {c for c in _children(everything, modules, names) if "." in c}
    out = []
    for scope in [module, *(n for n in everything if isinstance(n, _FUNCS))]:
        own = [*_own(scope), *(ast.walk(scope.args) if isinstance(scope, _FUNCS) else ())]
        children = shared | _children(own, modules, names)
        awaited = {id(n.value) for n in own if isinstance(n, ast.Await)}
        for node in own:
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            code = ""
            if name == "urlopen":
                code = FETCH if _no_timeout(node, positional=3) else ""  # urlopen(url, data, timeout)
            elif isinstance(func, ast.Name):
                code = CHILD if names.get(name) in _ONE_CALL and _no_timeout(node) else ""
            elif not isinstance(func, ast.Attribute):
                continue
            elif isinstance(func.value, ast.Name) and func.value.id in modules:
                code = CHILD if name in _ONE_CALL and _no_timeout(node) else ""
            elif id(node) not in awaited and (ast.unparse(func.value) in children or (
                    isinstance(func.value, ast.Call) and _is_popen(func.value, modules, names))):
                # a child by its name, or built and waited on in one expression: subprocess.Popen(cmd).wait()
                # communicate(input, timeout), wait(timeout)
                if name in ("communicate", "wait") and _no_timeout(node, positional=2 if name == "communicate" else 1):
                    code = CHILD
            if code:
                out.append((node.lineno, code))
    return sorted(out)


def repo_files() -> list[Path]:
    return sorted(p for p in tree.repo_files("*.py", root=REPO)
                  if not SKIP_DIRS.intersection(p.relative_to(REPO).parts[:-1]))


def _expected(name: str, *words: str) -> list[int]:
    """Lines of fixture *name* whose ``# expect:`` comment holds every one of *words*."""
    out = []
    for i, line in enumerate((FIXTURES / name).read_text(encoding="utf-8").splitlines(), 1):
        _, sep, said = line.partition("# expect:")
        if sep and set(words) <= set(said.split()):
            out.append(i)
    return out


def test_fires_on_the_positive_fixture() -> None:
    got = findings(FIXTURES / "unguarded.py")
    assert [n for n, code in got if code == CHILD] == _expected("unguarded.py", CHILD)
    assert [n for n, code in got if code == FETCH] == _expected("unguarded.py", FETCH)
    assert len(got) == 18, got


def test_silent_on_the_negative_fixture() -> None:
    assert findings(FIXTURES / "guarded.py") == []


def test_ruff_agrees_on_the_fixtures() -> None:
    """Ruff's S113, the ``missing-timeout`` suite rule, fires on the marked ``ruff`` lines and on nothing else."""
    # the interpreter's own first: the proof sandbox refuses to run one from a venv it finds on the host's PATH
    ruff = shutil.which("ruff", path=str(Path(sys.executable).parent)) or shutil.which("ruff")
    if not ruff:
        pytest.skip("ruff is not installed")
    r = subprocess.run([ruff, "check", "--isolated", "--select", "S113", "--output-format", "concise",
                        "unguarded.py", "guarded.py"], cwd=FIXTURES, capture_output=True, text=True, timeout=60)
    got = sorted(line.split(":")[:2] for line in r.stdout.splitlines() if ": S113 " in line)
    want = _expected("unguarded.py", "S113", "ruff")
    assert len(want) == 2 and got == sorted(["unguarded.py", str(i)] for i in want), r.stdout


def _repo_hits() -> dict[str, list[str]]:
    files = repo_files()
    assert len(files) > 100, "the scan found too few files: REPO moved?"
    return {str(f.relative_to(REPO)): [f"{line} {code}" for line, code in got] for f in files if (got := findings(f))}


def test_repo_has_no_wait_without_a_timeout() -> None:
    over = {path: hits for path, hits in _repo_hits().items() if len(hits) > ALLOWED.get(path, (0, ""))[0]}
    assert over == {}, ("pass timeout= and handle the timeout (after a kill, wait with one too: auditor.proc.stop); "
                        "fetch with auditor.http_open.urlopen")


def test_every_allowed_wait_is_still_there_and_says_why() -> None:
    hits = _repo_hits()
    for path, (count, why) in ALLOWED.items():
        assert len(hits.get(path, [])) == count, f"{path}: lower or drop its ALLOWED entry"
        assert len(why) >= 20, f"{path}: say why this wait has no bound"
    assert all(code == CHILD for got in hits.values() for code in (h.split()[1] for h in got)), "a fetch is never allowed"


def test_the_timeout_rules_run_in_ci_with_nothing_grandfathered() -> None:
    base = json.loads((REPO / ".suite-rules-baseline.json").read_text(encoding="utf-8"))
    missing = SUITE_RULES - set(base["rules"])
    assert not missing, f"the suite-rules baseline doesn't record {sorted(missing)}"
    kept = [f"{e['rule']} {e['path']}" for e in base["entries"] if e["rule"] in SUITE_RULES]
    assert kept == [], "give the call a timeout instead of baselining it"
