"""Fail-open class guard (``pack-class-fail-open``, CWE-636, #1147).

The class's guard covers one thing: an access check that lets the caller through when its token is unset (its
``guard_scope`` in ``config/finding_classes.yaml``). Trust logic, docs, CI gates and network exposure are ordinary
findings, which no rule here closes.

The rule that fails CI is argus-ci's ``admin-fail-open``, run over this repo by the suite-rules workflow and never
copied here. The class pack records it as a ``suite:`` rule, so the proof, the seeded eval and child closure run the
same rule.

This file holds the repo's side:

* the baseline was written with the rule and grandfathers only the hits named in ``ALLOWED``, so a new one fails CI;
* the stdlib half (:func:`findings`), which reads the same two shapes in a function that checks a credential
  (``compare_digest``, ``check_bearer``, ``enforce_role``) and allows no opt-out of its own: ``unset``, a branch on
  an unset token, secret or key that returns anything but ``False``; and ``only-if``, a check that runs only when
  there is a token, with nothing after it that refuses;
* a third shape the suite rule doesn't read: ``opt-out``, a branch on an environment variable or on a flag named
  for switching the check off (``auth_disabled``, ``skip_auth``, ``dev_mode``) that returns anything but ``False``
  before the credential is checked.

A comment waives nothing here. A check that is open by design is listed in ``ALLOWED`` with its count and the
reason; the list only shrinks.

It fires on ``fixtures/fail_open_guard/unguarded.py`` and stays quiet on ``guarded.py``. Tests are out of scope,
as they are for the suite rule.
"""
from __future__ import annotations

import ast
import functools
import json
import re
from pathlib import Path

from tests import repo_files as tree

REPO = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "fail_open_guard"
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "fixtures", "build", "dist",
             ".claude", "reports", "alembic", "tests"}
SUITE_RULE = "admin-fail-open"
UNSET, ONLY_IF, OPT_OUT = "unset", "only-if", "opt-out"
_CHECKS = {"compare_digest", "check_bearer", "enforce_role"}
_TOKEN = re.compile(r"(?i)^[\w.]*(token|secret|api_?key)\w*$")
_FLAG = re.compile(r"(?i)(disabled?|skip|bypass|insecure|no_?auth|auth_?off|dev_?mode|allow_?anon|open_?mode)")
_ENV = re.compile(r"\b(getenv|environ)\b")
# path → (hits, why): access checks that are open by design. A stale entry fails, so the list only shrinks.
ALLOWED: dict[str, tuple[int, str]] = {
    "auditor/audit_api.py": (1, "_check_mutating_auth: AI_AUDIT_AUTH_OPEN=1 opens a local dev API's writes, and is "
                                "read only when no auth mode, shared token or agent token is configured; a "
                                "configured API never reaches it"),
    "auditor/auth.py": (1, "enforce_cli_role: with auth_mode off (the host default, where timers and agents run the "
                           "CLI locally) the JWT is an optional narrowing check; with auth_mode on a missing JWT "
                           "is refused"),
    "cli.py": (1, "_enforce_cli_role: the same optional narrowing check for the CLI's own commands; with auth_mode on "
                  "a missing JWT is refused"),
}

_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _own(node: ast.AST) -> list[ast.AST]:
    """*node*'s descendants, without what an inner function or class holds."""
    out, todo = [], list(ast.iter_child_nodes(node))
    while todo:
        n = todo.pop()
        out.append(n)
        if not isinstance(n, _FUNCS):
            todo += ast.iter_child_nodes(n)
    return out


def _checks(nodes: list[ast.AST]) -> bool:
    return any(isinstance(n, ast.Call) and (n.func.attr if isinstance(n.func, ast.Attribute) else
                                            n.func.id if isinstance(n.func, ast.Name) else "") in _CHECKS
               for n in nodes)


def _token(expr: ast.expr) -> bool:
    return isinstance(expr, (ast.Name, ast.Attribute)) and bool(_TOKEN.match(ast.unparse(expr)))


def _opt_out(test: ast.expr) -> bool:
    """Whether *test* reads the environment, or a name that says the check is switched off."""
    for n in ast.walk(test):
        if isinstance(n, (ast.Name, ast.Attribute)):
            word = ast.unparse(n)
            if _ENV.search(word) or _FLAG.search(word.rpartition(".")[2]):
                return True
    return False


def _refusal(stmt: ast.stmt) -> bool:
    """Whether *stmt* is the closed answer: a raise, or ``return False``."""
    return isinstance(stmt, ast.Raise) or (isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Constant)
                                           and stmt.value.value is False)


def _refuses(rest: list[ast.stmt]) -> bool:
    """Whether the statements that run next end in the closed answer, with nothing between but plain calls and
    assignments (a log line, a counter): no branch, loop or other return that could let the caller through."""
    for stmt in rest:
        if _refusal(stmt):
            return True
        if not isinstance(stmt, (ast.Expr, ast.Assign, ast.AnnAssign, ast.AugAssign)):
            return False
    return False


def _ifs(block: list[ast.stmt], after: list[ast.stmt]) -> list[tuple[ast.If, list[ast.stmt]]]:
    """Every ``if`` under *block* outside an inner function, each with the statements that run once it is done and
    didn't leave (for the last of a block, *after*: what follows the statement that holds it)."""
    out: list[tuple[ast.If, list[ast.stmt]]] = []
    for i, stmt in enumerate(block):
        rest = [*block[i + 1:], *after]
        if isinstance(stmt, _FUNCS):
            continue
        if isinstance(stmt, ast.If):
            out.append((stmt, rest))
        # a loop's body runs again before what follows it, so nothing is known to follow its last statement
        inner_after = [] if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)) else rest
        for name in ("body", "orelse", "finalbody"):
            if isinstance(inner := getattr(stmt, name, None), list):
                out += _ifs(inner, inner_after)
        for handler in getattr(stmt, "handlers", []):
            out += _ifs(handler.body, inner_after)
        for case in getattr(stmt, "cases", []):
            out += _ifs(case.body, inner_after)
    return out


def findings(path: Path) -> list[tuple[int, str]]:
    """(line, code) of every access check in *path* that is open when its token is unset."""
    out: list[tuple[int, str]] = []
    module = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for func in ast.walk(module):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)) or not _checks(_own(func)):
            continue
        for stmt, rest in _ifs(func.body, []):
            test, inside = stmt.test, [n for s in stmt.body for n in [s, *_own(s)]]
            if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not) and _token(test.operand):
                if any(isinstance(n, ast.Return) and not _refusal(n) for n in inside):
                    out.append((stmt.lineno, UNSET))
            elif _token(test) and _checks(inside) and not _refuses(stmt.orelse or rest):
                out.append((stmt.lineno, ONLY_IF))
            elif (_opt_out(test) and not _checks([test, *inside]) and _checks([n for s in rest for n in [s, *_own(s)]])
                  and any(isinstance(s, ast.Return) and not _refusal(s) for s in stmt.body)):
                out.append((stmt.lineno, OPT_OUT))
    return sorted(set(out))


def repo_files() -> list[Path]:
    return sorted(p for p in tree.repo_files("*.py", root=REPO)
                  if not SKIP_DIRS.intersection(p.relative_to(REPO).parts[:-1]))


def _expected(name: str, word: str) -> list[int]:
    """Lines of fixture *name* whose ``# expect:`` comment is *word*."""
    return [i for i, line in enumerate((FIXTURES / name).read_text(encoding="utf-8").splitlines(), 1)
            if line.partition("# expect:")[2].strip() == word]


def test_fires_on_the_positive_fixture() -> None:
    got = findings(FIXTURES / "unguarded.py")
    assert [n for n, code in got if code == UNSET] == _expected("unguarded.py", UNSET)
    assert [n for n, code in got if code == ONLY_IF] == _expected("unguarded.py", ONLY_IF)
    assert [n for n, code in got if code == OPT_OUT] == _expected("unguarded.py", OPT_OUT)
    assert len(got) == 10, got


def test_silent_on_the_negative_fixture() -> None:
    assert findings(FIXTURES / "guarded.py") == []


@functools.cache  # one scan for the tests that read it
def _repo_hits() -> dict[str, list[str]]:
    files = repo_files()
    assert len(files) > 100, "the scan found too few files: REPO moved?"
    return {str(f.relative_to(REPO)): [f"{line} {code}" for line, code in got] for f in files if (got := findings(f))}


def test_repo_has_no_access_check_that_is_open_when_its_token_is_unset() -> None:
    over = {path: hits for path, hits in _repo_hits().items() if len(hits) > ALLOWED.get(path, (0, ""))[0]}
    assert over == {}, "refuse when the token is unset (raise, or return False); an opt-out goes in ALLOWED with why"


def test_every_allowed_check_is_still_there_and_says_why() -> None:
    hits = _repo_hits()
    for path, (count, why) in ALLOWED.items():
        assert len(hits.get(path, [])) == count, f"{path}: lower or drop its ALLOWED entry"
        assert len(why) >= 20, f"{path}: say why this check is open"


def test_the_rule_runs_in_ci_and_grandfathers_only_what_is_allowed() -> None:
    # The rule reaches CI: argus-ci's suite-rules workflow scans with its whole catalogue (the rule included) at
    # the pinned commit, and runs on every PR. Remove or unpin this call and the rule no longer runs at all.
    wf = (REPO / ".github" / "workflows" / "suite-rules.yml").read_text(encoding="utf-8")
    calls = re.findall(r"uses:\s*smk762/argus-ci/\.github/workflows/suite-rules\.yml@(\S+)", wf)
    assert calls and all(re.fullmatch(r"[0-9a-f]{40}", c) for c in calls), (
        f"a workflow must run argus-ci's suite-rules catalogue, which carries {SUITE_RULE}: {calls}")
    assert re.search(r"^\s+pull_request:", wf, re.M), (
        f"the catalogue never runs on a PR, so a new hit of {SUITE_RULE} would not fail CI")
    base = json.loads((REPO / ".suite-rules-baseline.json").read_text(encoding="utf-8"))
    assert SUITE_RULE in base["rules"], f"the suite-rules baseline doesn't record {SUITE_RULE}"
    kept = {e["path"]: int(e.get("count", 1)) for e in base["entries"] if e["rule"] == SUITE_RULE}
    assert all(count <= ALLOWED.get(path, (0, ""))[0] for path, count in kept.items()), (  # no debt left passes too
        "fail closed instead of baselining it; a check that is open by design is named in ALLOWED too")
