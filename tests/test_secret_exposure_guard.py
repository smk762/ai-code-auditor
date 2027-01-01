"""Secret-exposure class guard (``pack-class-secret-exposure``, CWE-200, #1148).

The part of the class a check can hold: a request is given a credential only by :mod:`auditor.http_credential`,
which refuses a URL that is plain http to a host neither this machine nor listed in ``ARGUS_PLAIN_HTTP_KEY_HOSTS``
(the rule is ``argus_cortex.net.plaintext_credential_host``, the suite's one copy), and whose urllib requests carry
the credential on the first request and on a redirect to the same scheme, host and port, never to another.

:func:`findings` reports a credential header (:data:`CREDENTIAL_HEADERS`) written anywhere
else: as a key of a dict (literal, concatenated or constant-bound variable), stored under its name, passed to
``add_header``, ``add_unredirected_header``, ``setdefault`` or ``update(<header>=...)``, or attached via ``auth=`` on a
``requests`` / ``httpx`` request or session. Reading one (``headers.get("Authorization")``) or naming one in text is
not a hit.

A comment waives nothing here. The call sites not moved yet, and the few that write the header somewhere that is no
request, are listed in ``ALLOWED`` with their count and the reason; a stale entry fails, so the list only shrinks.

The suite rule recorded on the class pack is argus-ci's ``token-compare`` (a secret compared with ``==``), run over
this repo by the suite-rules workflow and never copied here; the baseline grandfathers none of its hits.

This file is the class pack's proof test: the nightly runs it on dev and on the tree before the guard merged, where it
must fail because of the headers it finds. So it imports nothing the guard added; the helper's tests are in
``test_http_credential.py``.

It fires on ``fixtures/secret_exposure_guard/unguarded.py`` and stays quiet on ``guarded.py``. Tests are out of
scope, as they are for the suite rules.
"""
from __future__ import annotations

import ast
import functools
import json
from collections.abc import Iterator, Mapping
from pathlib import Path

from tests import repo_files as tree

REPO = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "secret_exposure_guard"
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "fixtures", "build", "dist",
             ".claude", "reports", "alembic", "tests"}
HELPER = "auditor/http_credential.py"
SUITE_RULE = "token-compare"
# The helper's own set, spelled out because the proof runs where the helper doesn't exist. test_http_credential.py
# checks the two are the same.
CREDENTIAL_HEADERS = frozenset({"authorization", "proxy-authorization", "x-api-token", "x-api-key", "x-goog-api-key",
                                "x-auth-code", "private-token", "cookie"})
_SETTERS = {"add_header", "add_unredirected_header", "setdefault"}
_HTTP_LIBS = {"requests", "httpx"}
_HTTP_VERBS = {"get", "post", "put", "patch", "delete", "head", "options", "request", "stream", "send"}
_HTTP_SESSION_CTORS = {"Session", "Client", "AsyncClient"}
_NESTED_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_NOT_MOVED = "a call site not moved to auditor.http_credential yet (#1148)"
# path → (hits, why). A stale entry fails, so the list only shrinks.
ALLOWED: dict[str, tuple[int, str]] = {
    "auditor/agent_box.py": (1, "no request: the boxed session's MCP config file, which names the header its client "
                                "sends to the audit API"),
    "auditor/bombadil.py": (1, _NOT_MOVED),
    "auditor/fixer_proxy.py": (1, _NOT_MOVED),
    "auditor/llm_client.py": (2, _NOT_MOVED),
    "auditor/outside_models.py": (3, _NOT_MOVED),
    "auditor/pr_intel.py": (1, _NOT_MOVED),
    "auditor/service_checks.py": (1, _NOT_MOVED),
    "auditor/topology_public.py": (1, _NOT_MOVED),
    "conductor/llm.py": (2, _NOT_MOVED),
    "scripts/check_pack_awareness.py": (1, _NOT_MOVED),
}


def _const_str(node: ast.AST | None, env: Mapping[str, str] = {}) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _const_str(node.left, env)
        right = _const_str(node.right, env)
        return (left + right) if (left is not None and right is not None) else None
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for v in node.values:
            s = _const_str(v, env)
            if s is None:
                return None
            parts.append(s)
        return "".join(parts)
    return None


def _is_credential(node: ast.AST | None, env: Mapping[str, str] = {}) -> bool:
    val = _const_str(node, env)
    return val is not None and val.lower() in CREDENTIAL_HEADERS


def _own(scope: ast.AST) -> Iterator[ast.AST]:
    todo = list(ast.iter_child_nodes(scope))
    while todo:
        n = todo.pop(0)
        yield n
        if not isinstance(n, _NESTED_SCOPES):
            todo.extend(ast.iter_child_nodes(n))


def _is_session_ctor(node: ast.AST | None) -> bool:
    if not isinstance(node, ast.Call):
        return False
    fn = node.func
    if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
        return fn.value.id in _HTTP_LIBS and fn.attr in _HTTP_SESSION_CTORS
    if isinstance(fn, ast.Name):
        return fn.id in _HTTP_SESSION_CTORS
    return False


def _is_http_auth_target(func: ast.AST, sessions: set[str]) -> bool:
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if func.value.id in _HTTP_LIBS and (func.attr in _HTTP_VERBS or func.attr in _HTTP_SESSION_CTORS):
            return True
        if func.value.id in sessions and func.attr in _HTTP_VERBS:
            return True
    if isinstance(func, ast.Attribute) and _is_session_ctor(func.value) and func.attr in _HTTP_VERBS:
        return True
    if isinstance(func, ast.Name) and func.id in _HTTP_SESSION_CTORS:
        return True
    return False


def _scan_scope(scope: ast.AST) -> list[int]:
    env: dict[str, str] = {}
    sessions: set[str] = set()
    for node in _own(scope):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if (s := _const_str(node.value, env)) is not None:
                env[name] = s
            else:
                env.pop(name, None)
            if _is_session_ctor(node.value):
                sessions.add(name)
            else:
                sessions.discard(name)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            name = node.target.id
            if (s := _const_str(node.value, env)) is not None:
                env[name] = s
            else:
                env.pop(name, None)
            if _is_session_ctor(node.value):
                sessions.add(name)
            else:
                sessions.discard(name)

    out: list[int] = []
    for node in _own(scope):
        if isinstance(node, ast.Dict):
            out += [k.lineno for k in node.keys if k is not None and _is_credential(k, env)]
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) and _is_credential(node.slice, env):
            out.append(node.lineno)
        elif isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Attribute)
            and t.attr == "auth"
            and ((isinstance(t.value, ast.Name) and t.value.id in sessions) or _is_session_ctor(t.value))
            for t in node.targets
        ) and not (isinstance(node.value, ast.Constant) and node.value.value is None):
            out.append(node.lineno)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in _SETTERS:
                if node.args and _is_credential(node.args[0], env):
                    out.append(node.lineno)
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "update":
                out += [
                    kw.lineno
                    for kw in node.keywords
                    if kw.arg is not None and kw.arg.lower() in CREDENTIAL_HEADERS
                ]
            if _is_http_auth_target(node.func, sessions):
                out += [
                    kw.lineno
                    for kw in node.keywords
                    if kw.arg == "auth" and not (isinstance(kw.value, ast.Constant) and kw.value.value is None)
                ]
    return out


def findings(path: Path) -> list[int]:
    """The line of every credential header or HTTP ``auth=`` *path* writes by hand, one entry per hit."""
    tree_root = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    scopes = [tree_root, *(n for n in ast.walk(tree_root) if isinstance(n, _NESTED_SCOPES))]
    out: list[int] = []
    for sc in scopes:
        out.extend(_scan_scope(sc))
    return sorted(out)


def repo_files() -> list[Path]:
    return sorted(p for p in tree.repo_files("*.py", root=REPO)
                  if not SKIP_DIRS.intersection(p.relative_to(REPO).parts[:-1])
                  and p.relative_to(REPO).as_posix() != HELPER)


def _expected(name: str) -> list[int]:
    """Lines of fixture *name*, once per ``header`` in their ``# expect:`` comment."""
    return [i for i, line in enumerate((FIXTURES / name).read_text(encoding="utf-8").splitlines(), 1)
            for word in line.partition("# expect:")[2].split() if word == "header"]


def test_fires_on_the_positive_fixture() -> None:
    got = findings(FIXTURES / "unguarded.py")
    assert got == _expected("unguarded.py") and len(got) == 12, got


def test_silent_on_the_negative_fixture() -> None:
    assert findings(FIXTURES / "guarded.py") == []


@functools.cache  # one scan for the tests that read it
def _repo_hits() -> dict[str, list[int]]:
    files = repo_files()
    assert len(files) > 100, "the scan found too few files: REPO moved?"
    return {f.relative_to(REPO).as_posix(): got for f in files if (got := findings(f))}


def test_repo_gives_a_request_its_credential_only_through_the_helper() -> None:
    over = {path: hits for path, hits in _repo_hits().items() if len(hits) > ALLOWED.get(path, (0, ""))[0]}
    assert over == {}, ("build the header with auditor.http_credential (with_bearer, with_header, request): it "
                        "judges the URL first")


def test_every_allowed_header_is_still_there_and_says_why() -> None:
    hits = _repo_hits()
    for path, (count, why) in ALLOWED.items():
        assert len(hits.get(path, [])) == count, f"{path}: lower or drop its ALLOWED entry"
        assert len(why) >= 20, f"{path}: say why this header is written by hand"


def test_the_suite_rule_runs_in_ci_with_nothing_grandfathered() -> None:
    base = json.loads((REPO / ".suite-rules-baseline.json").read_text(encoding="utf-8"))
    assert SUITE_RULE in base["rules"], f"the suite-rules baseline doesn't record {SUITE_RULE}"
    kept = [f"{e['rule']} {e['path']}" for e in base["entries"] if e["rule"] == SUITE_RULE]
    assert kept == [], "compare the secret with hmac.compare_digest instead of baselining it"
