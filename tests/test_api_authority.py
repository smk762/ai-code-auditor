"""The served API keeps its access control whatever an unprotected file says.

``auditor/audit_api.py`` and ``auditor/routes`` are not on the protected list, so an agent's PR may change them. These
checks read the app as it is served (``auditor/api_app.py``) and fail when one of those files serves a write without the
auth check, takes a protected route's place, or changes the middleware. ``audit_api.py`` itself may only hold routes: it
runs nothing when it loads but its own definitions, and uses of the protected modules only what is listed here. What a
handler does through an unprotected module is for review, as it is for ``auditor/routes``.

On the protected list itself (``auditor/protected_paths.py``): what a list here allows is the owner's to change.
"""
from __future__ import annotations

import ast
import inspect
import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.routing import Route

from auditor import (
    action_log,
    agent_tokens,
    api_app,
    api_core,
    api_evidence,
    api_harm,
    api_hooks,
    api_merge,
    api_packs,
    api_prs,
    api_tokens,
    autonomy,
)

ROOT = Path(__file__).resolve().parents[1]
ORDINARY = "auditor/audit_api.py"

# Who serves each protected route. Each module is on the protected list; the route is its own, and nothing else's.
SERVED_BY = {
    api_tokens: {"GET /audit/agents/tokens.json", "POST /audit/agents/tokens", "POST /audit/agents/tokens/revoke",
                   "POST /audit/agents/tokens/{sha_prefix}/rotate"},
    api_harm: {"POST /audit/trust/harm-labels"},
    api_hooks: {"GET /audit/merge", "POST /audit/merge", "POST /audit/hooks/github"},
    api_evidence: {"POST /audit/validate_patch"},
    api_prs: {"POST /audit/prs/opened", "POST /audit/prs/audit/answers", "POST /audit/prs/reviewed",
                "POST /audit/work/unblock/{repo}/{pr}/claim", "POST /audit/work/unblock/{repo}/{pr}/release"},
    api_merge: {"GET /audit/autonomy/decide", "POST /audit/autonomy/merge", "POST /audit/landing/run",
                  "GET /audit/landing.json", "POST /audit/landing/submit", "POST /audit/landing/hold",
                  "GET /audit/landing/submissions", "GET /audit/landing/submissions/{submission_id}",
                  "GET /audit/autonomy/grants.json", "POST /audit/autonomy/grants",
                  "POST /audit/autonomy/grants/{grant_id}/revoke", "GET /audit/autonomy/tag-grants.json",
                  "POST /audit/autonomy/tag-grants", "POST /audit/autonomy/tag-grants/{grant_id}/revoke",
                  "GET /audit/autonomy/tag/decide", "POST /audit/autonomy/tag"},
    api_packs: {"POST /audit/packs/{pack_id}/guard", "POST /audit/packs/{pack_id}/status",
                  "POST /audit/packs/{pack_id}/move", "POST /audit/packs/{pack_id}/feedback"},
}
WRITE_AUTH = "api_core._require_mutating_auth"
PERSON_AUTH = {"api_core._require_person_auth", "api_core._require_person"}
ADMIN_AUTH = "api_core._require_admin_auth"
# A write with no _require_mutating_auth, and what checks its caller instead.
OWN_AUTH = {
    "POST /audit/hooks/github": "GitHub's signature, and refused when no secret is set",
    "POST /mcp": "each tool forwards the caller's token to its route",
    "DELETE /mcp": "a stateless server holds no session to delete",
}
# Served by something other than a FastAPI route.
PLAIN = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc", "/mcp"}

# All that audit_api.py uses of a protected module, and of the ones that write packs (PACK_WRITERS). None of it grants, merges, tags,
# labels, resolves, or sets who the caller is.
USES = {
    "action_log": {"agent", "caller", "note", "refuse"},
    "agent_pack": {"AgentCodingPack", "BUNDLE_STATUSES", "CHARS_PER_TOKEN", "DEFAULT_BUNDLE_TOKEN_BUDGET",
                   "PACK_DISCOVERY", "build_pack_bundle", "emit_packs_from_findings", "index_path", "list_packs",
                   "load_pack", "pack_file_path", "rebuild_index"},
    "agent_tokens": {"TokenRefused", "resolve"},
    "api_core": {"_NO_STORE", "_output_dir", "_person_by", "_require_mutating_auth", "_require_person_auth", "slow_requests"},
    "api_evidence": {"_validation_slot", "test_timeout_s"},
    "config": {"load_ecosystem_config"},
    "pr_intel": {"refresh"},
    "proc": {"release", "stop"},
    "providers": {"BY_ID"},
    "repo_readiness": {"load_report"},
    "trailers": {"pack_pr_title", "render", "summary_markdown", "validate_pack_ids"},
    "trust_eval": {"REPORT_NAME"},
    "trust_metrics": {"LostInputs", "load_history", "load_report", "refresh"},
}
# Not on the protected list, but each sets a pack's status, or a person's answer to one.
PACK_WRITERS = {"auditor.agent_pack", "auditor.pack_decisions", "auditor.proposal_approval"}
# The calls audit_api.py makes while it loads: each makes a value of its own, or declares a route or a model.
LOADS_WITH = {
    "APIRouter", "Depends", "Field", "Header", "Path", "Path(__file__).resolve", "Query", "answers", "list",
    "logging.getLogger", "re.compile", "set", "str", "sys.path.insert", "threading.Event", "threading.Lock", "','.join",
}
# Python's ways to reach or change a module without naming it in an import.
INDIRECT = {"__builtins__", "__import__", "builtins", "delattr", "eval", "exec", "gc", "getattr", "globals", "importlib",
            "inspect", "locals", "modules", "pkgutil", "runpy", "setattr", "vars"}


def _key(method: str, route: Route) -> str:
    return f"{method} {route.path}"


def _served(app: FastAPI) -> Iterator[tuple[str, Route]]:
    """``METHOD /path`` and its route, in the order the app tries them. A mount or a websocket has no such line."""
    for r in app.routes:
        assert isinstance(r, Route), f"{r!r}: teach this test what it serves, and who may call it"
        assert r.methods, f"{r.path} takes every method"
        for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
            yield _key(m, r), r


def _writes(app: FastAPI) -> dict[str, Route]:
    return {k: r for k, r in _served(app) if not k.startswith("GET ")}


def _origin(f: Any) -> str:
    """``file.name`` of the code *f* runs: another file's function under the same name is another origin."""
    code = getattr(f, "__code__", None)
    return f"{Path(code.co_filename).stem}.{code.co_name}" if code else repr(f)


def _runs(route: Route) -> set[str]:
    """The origin of every dependency *route* runs before its handler, at any depth."""
    found: set[str] = set()
    todo = list(route.dependant.dependencies) if isinstance(route, APIRoute) else []
    while todo:
        d = todo.pop()
        found.add(_origin(d.call))
        todo += d.dependencies
    return found


def _overlap(a: str, b: str) -> bool:
    """Whether one address can match both templates."""
    left, right = a.strip("/").split("/"), b.strip("/").split("/")
    for x, y in zip(left, right, strict=False):  # one may be longer
        if ":path}" in x or ":path}" in y:
            return True
        if x != y and "{" not in x and "{" not in y:
            return False
    return len(left) == len(right)


# ── the app as it is served ──────────────────────────────────────────────────

def test_the_container_serves_the_app_these_checks_read() -> None:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert re.findall(r"uvicorn (\S+)", re.sub(r"^\s*#.*$", "", compose, flags=re.MULTILINE)) == ["auditor.api_app:app"]
    assert api_app.app is api_core.app


def test_every_write_runs_the_auth_check() -> None:
    writes = _writes(api_app.app)
    assert len(writes) > 50
    assert {k for k, r in writes.items() if WRITE_AUTH not in _runs(r)} == set(OWN_AUTH)


def test_a_persons_routes_are_exactly_the_ones_that_refuse_agents() -> None:
    gated = {k for k, r in _served(api_app.app) if _runs(r) & PERSON_AUTH}
    assert gated == {f"{m} {p}" for m, p in api_core.PERSON_ROUTES}
    assert len(gated) >= 16


def test_the_token_list_runs_the_admin_check() -> None:
    assert ADMIN_AUTH in _runs(dict(_served(api_app.app))["GET /audit/agents/tokens.json"])


@pytest.mark.parametrize("module", [api_core, agent_tokens, action_log, *SERVED_BY], ids=lambda m: m.__name__)
def test_each_function_of_a_protected_module_is_its_own(module: ModuleType) -> None:
    """Another file could put its own function under one of these names, and every route would run that."""
    tree = ast.parse(Path(str(module.__file__)).read_text(encoding="utf-8"))
    names = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    own = Path(str(module.__file__)).stem
    assert names
    assert {n for n in names if not _origin(inspect.unwrap(vars(module)[n])).startswith(f"{own}.")} == set()


def test_the_middleware_and_error_handlers_are_the_ones_listed_and_in_order() -> None:
    app = api_app.app
    assert [_origin(m.kwargs.get("dispatch")) for m in app.user_middleware] == [
        "api_core._log_actions", "api_core._revalidate_html", "api_core._time_requests"]
    ours = {k: v for k, v in app.exception_handlers.items() if FastAPI().exception_handlers.get(k) is not v}
    assert [_origin(f) for f in ours.values()] == ["api_core._log_invalid_request"]
    assert not app.dependency_overrides


def test_each_protected_route_is_served_by_its_protected_module() -> None:
    served = dict(_served(api_app.app))
    for module, keys in SERVED_BY.items():
        assert autonomy.policy_reason([f"auditor/{Path(str(module.__file__)).name}"]), module
        assert {_key(m, r) for r in module.router.routes for m in r.methods} == keys, module
        for key in keys:
            route = served[key]
            assert route.endpoint is getattr(module, route.endpoint.__name__), key
            assert Path(route.endpoint.__code__.co_filename) == Path(str(module.__file__)), key


def test_no_other_route_answers_a_protected_routes_address() -> None:
    protected = set().union(*SERVED_BY.values()) | {f"{m} {p}" for m, p in api_core.PERSON_ROUTES}
    served = [(*k.split(" ", 1), k) for k, _ in _served(api_app.app)]
    clashes = {(k, other) for m, p, k in served if k in protected
               for om, op, other in served if om == m and other != k and _overlap(p, op)}
    assert not clashes


def test_no_address_is_served_twice() -> None:
    seen = Counter(re.sub(r"{[^}:]*", "{", k) for k, _ in _served(api_app.app))
    assert not {k for k, n in seen.items() if n > 1}


def test_only_known_addresses_are_served_outside_fastapi() -> None:
    assert {r.path for _, r in _served(api_app.app) if not isinstance(r, APIRoute)} == PLAIN


@pytest.fixture
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "shared-" + "p" * 25)
    monkeypatch.delenv("AI_AUDIT_AUTH_OPEN", raising=False)
    monkeypatch.delenv("AI_AUDIT_MERGE_WEBHOOK_SECRET", raising=False)
    return TestClient(api_app.app, raise_server_exceptions=False)


def _ask(api: TestClient, key: str, token: str = "") -> int:
    method, path = key.split(" ", 1)
    url = re.sub(r"{(\w+)[^}]*}", lambda m: "7" if m[1] == "pr" else "x1", path)
    return api.request(method, url, json=None if method == "DELETE" else {"not": "a body"},
                       headers={"X-API-Token": token} if token else {}).status_code


def test_every_write_refuses_a_request_with_no_credential(api: TestClient) -> None:
    answers = {k: _ask(api, k) for k in _writes(api_app.app) if not k.endswith(" /mcp")}
    assert {k: v for k, v in answers.items() if v != 401} == {}


def test_every_persons_route_refuses_an_agents_admin_token(api: TestClient, set_limits) -> None:
    set_limits({"tokens.max_scope_by_model": {"claude-opus-5.5": "admin"}})
    admin = agent_tokens.add("claude-code:claude-opus-5.5", "admin")
    assert {k: v for m, p in api_core.PERSON_ROUTES if (v := _ask(api, k := f"{m} {p}", admin)) != 403} == {}


def test_a_work_token_is_refused_every_write_that_is_not_work(api: TestClient) -> None:
    work = agent_tokens.add("claude-code:claude-opus-5.5", "work")
    others = [k for k in _writes(api_app.app) if tuple(k.split(" ", 1)) not in agent_tokens.WORK_ROUTES
              and k not in OWN_AUTH]
    assert others
    assert {k: v for k in others if (v := _ask(api, k, work)) != 403} == {}


# ── what the ordinary file holds ─────────────────────────────────────────────

def _problems(src: str) -> list[str]:
    """What *src*, as ``audit_api.py``, may not do."""
    tree = ast.parse(src)
    out: list[str] = []
    for n in tree.body:
        if isinstance(n, (ast.Assign, ast.AnnAssign)):
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            if not all(isinstance(t, ast.Name) for t in targets):
                out.append(f"{n.lineno}: sets something of another object while it loads")
        elif not isinstance(n, (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Expr)):
            out.append(f"{n.lineno}: a {type(n).__name__} while it loads")
    out += [f"{c.lineno}: calls {ast.unparse(c.func)} while it loads" for c in _calls_at_load(tree)
            if ast.unparse(c.func) not in LOADS_WITH and not _is_route(c)]
    routes = {id(d) for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) for d in n.decorator_list
              if isinstance(d, ast.Call) and _is_route(d)}
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n in tree.body:
            out += [f"{d.lineno}: a decorator that is no route" for d in n.decorator_list if id(d) not in routes]
    named = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == "router"]
    if len(named) != 1 + len(routes):
        out.append("names its router other than to declare a route")
    return out + [f"{n.lineno}: {name}" for n, name in _names(tree) if name in INDIRECT] + _uses_beyond(tree)


def _names(tree: ast.Module) -> Iterator[tuple[ast.AST, str]]:
    """Each name the file says, the attributes ``getattr`` reads by a literal name among them."""
    plain = {id(c.func): str(c.args[1].value) for c in ast.walk(tree) if isinstance(c, ast.Call) and ast.unparse(c.func) == "getattr"
             and len(c.args) > 1 and isinstance(c.args[1], ast.Constant) and not str(c.args[1].value).startswith("_")}
    for n in ast.walk(tree):
        if isinstance(n, ast.Name):
            yield n, plain.get(id(n), n.id)
        elif isinstance(n, ast.Attribute):
            yield n, "vars" if n.attr.startswith("__") and n.attr != "__name__" else n.attr
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            yield from ((n, a.name.split(".")[0]) for a in n.names)
            if isinstance(n, ast.ImportFrom):
                yield n, "vars" if n.level else str(n.module).split(".")[0]


def _is_route(call: ast.Call) -> bool:
    return ast.unparse(call.func) in {"router.get", "router.post", "router.put", "router.patch", "router.delete"}


def _calls_at_load(tree: ast.Module) -> Iterator[ast.Call]:
    """Every call outside a function's body: a default, a decorator and a class's fields run when the file loads."""
    todo: list[ast.AST] = [tree]
    while todo:
        n = todo.pop()
        if isinstance(n, ast.Call):
            yield n
        body = set(map(id, n.body)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) else set()
        todo += [c for c in ast.iter_child_nodes(n) if id(c) not in body]


def _watched(module: str) -> bool:
    path = module.replace(".", "/")
    return module in PACK_WRITERS or any(
        autonomy.policy_reason([f]) for f in (f"{path}.py", f"{path}/__init__.py") if (ROOT / f).is_file())


def _uses_beyond(tree: ast.Module) -> list[str]:
    """Each use of a protected module that :data:`USES` doesn't list."""
    used: list[tuple[int, str, str]] = []
    handles: dict[str, str] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            used += [(n.lineno, a.name, "the module") for a in n.names if a.name.split(".")[0] == "auditor"]
        elif isinstance(n, ast.ImportFrom):
            for a in n.names:
                if _watched(whole := f"{n.module}.{a.name}"):
                    handles[a.asname or a.name] = whole
                    if a.name not in USES:
                        used.append((n.lineno, whole, "the module"))
                elif _watched(str(n.module)):
                    used.append((n.lineno, str(n.module), a.name))
    known = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in handles:
            known.add(id(n.value))
            what = n.attr if isinstance(n.ctx, ast.Load) else f"{n.attr}, which it sets"
            used.append((n.lineno, handles[n.value.id], what))
    used += [(n.lineno, handles[n.id], "the module") for n in ast.walk(tree)
             if isinstance(n, ast.Name) and n.id in handles and id(n) not in known]
    return [f"{line}: {module}: {what}" for line, module, what in used
            if what not in USES.get(module.split(".", 1)[-1], set())]


def test_the_ordinary_file_only_declares_routes() -> None:
    assert not autonomy.policy_reason([ORDINARY])  # an agent's PR may change it, so the rest of this file matters
    assert _problems((ROOT / ORDINARY).read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("added", [
    "from auditor.api_core import app",
    "from auditor import merge_grants",
    "from auditor import api_core\n\ndef f():\n    return api_core.app",
    "def f():\n    from auditor import merge_grants\n    return merge_grants.add",
    "def f():\n    from auditor.agent_pack import update_pack_status as done\n    return done",
    "def f():\n    import auditor.server_merge",
    "def f():\n    from auditor.proposal_approval import set_status\n    return set_status",
    "def f():\n    from auditor import pack_decisions\n    return pack_decisions.answer",
    "def f():\n    action_log.agent = str",
    "def f():\n    return action_log.set_caller",
    "def f():\n    return [action_log]",
    "def f():\n    import sys\n    return sys.modules",
    "def f():\n    import sys\n    return getattr(sys, 'modules')",
    "import importlib",
    "import auditor",
    "from . import merge_grants",
    "from importlib import import_module",
    "def f(x):\n    return getattr(x, '__dict__')",
    "def f(x):\n    return x.__dict__",
    "router.routes.clear()",
    "action_log.agent = str",
    "X = print(1)",
    "if True:\n    X = 1",
    "def f(x=print(1)): ...",
    "class C:\n    x = print(1)",
    "@print\ndef f(): ...",
    "def f():\n    router.routes.clear()",
])
def test_the_check_of_the_ordinary_file_sees_each_way_out(added: str) -> None:
    src = (ROOT / ORDINARY).read_text(encoding="utf-8")
    assert _problems(f"{src}\n\n{added}\n")


def test_these_checks_and_what_they_rely_on_are_protected() -> None:
    for path in ("tests/test_api_authority.py", "auditor/api_app.py", "auditor/api_core.py", "docker-compose.yml"):
        assert autonomy.policy_reason([path]), path
