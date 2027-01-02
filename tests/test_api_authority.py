"""The served API keeps its access control whatever an unprotected file says.

``auditor/audit_api.py`` and ``auditor/routes`` are not on the protected list, so an agent's PR may change them. These
checks read the app as it is served (``auditor/api_app.py``) and fail when one of those files serves a write without the
auth check, takes a protected route's place, or changes the middleware. Those files may only hold routes: each runs
nothing when it loads but its own definitions, chooses nothing by where it runs, and uses of the protected modules only
what is listed here, by whichever name it reaches them. The checks allow the shapes those files have and refuse the rest.

They are for mistakes and ordinary shortcuts, not for code written to look like something else: that, and what a handler
does through a function of an unprotected module, is for review.

On the protected list itself (``auditor/protected_paths.py``): what a list here allows is the owner's to change.
"""
from __future__ import annotations

import ast
import functools
import importlib
import inspect
import re
import runpy
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path
from types import FunctionType, MethodType, ModuleType
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI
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
ROUTES = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "auditor/routes").rglob("*.py"))
CHECKED = (ORDINARY, *ROUTES)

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
WRITE_AUTH = "auditor/api_core.py:_require_mutating_auth"
PERSON_AUTH = {"auditor/api_core.py:_require_person_auth", "auditor/api_core.py:_require_person"}
ADMIN_AUTH = "auditor/api_core.py:_require_admin_auth"
# A write with no _require_mutating_auth, and what checks its caller instead.
OWN_AUTH = {
    "POST /audit/hooks/github": "GitHub's signature, and refused when no secret is set",
    "POST /mcp": "each tool forwards the caller's token to its route",
    "DELETE /mcp": "a stateless server holds no session to delete",
}
# Served by something other than a FastAPI route.
PLAIN = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc", "/mcp"}

# All that each file uses of a protected module, and of the ones that write packs (PACK_WRITERS). None of it grants, merges,
# tags, labels, resolves, or sets who the caller is, but for a person's answer to a refused pack in routes/decisions.py.
USES: dict[str, dict[str, set[str]]] = defaultdict(dict, {
    ORDINARY: {
        "action_log": {"agent", "caller", "note", "refuse"},
        "agent_pack": {"AgentCodingPack", "BUNDLE_STATUSES", "CHARS_PER_TOKEN", "DEFAULT_BUNDLE_TOKEN_BUDGET",
                       "PACK_DISCOVERY", "build_pack_bundle", "emit_packs_from_findings", "index_path", "list_packs",
                       "load_pack", "rebuild_index"},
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
        "validator": {"validate_repo"},  # POST /audit/validate: runs a repo's suite and answers, records no evidence
    },
    # the one file here whose writes decide something: a person's answer, by the two routes the person check is on
    "auditor/routes/decisions.py": {
        "action_log": {"caller", "note", "refuse"},
        "agent_pack": {"PackStatusConflict", "load_pack", "refresh_pack_rag"},
        "pack_decisions": {"Answer", "HalfSaved", "NotWaiting", "Unreadable", "answer", "item", "queue", "undo"},
    },
    # the rest read
    "auditor/routes/labelling.py": {
        "finding_class": {"taxonomy"},
        "harm_labels": {"DIFF_ITEMS", "LABEL_TEXT", "candidates"},
    },
    "auditor/routes/review.py": {"pr_intel": {"load_report"}},
    "auditor/routes/structure.py": {"config": {"load_ecosystem_config"}},
    "auditor/routes/trust.py": {
        "action_log": {"summary"},
        "harness_changes": {"report"},
        "risk": {"TIERS", "is_tier"},
        "tag_grants": {"live"},
        "trust_metrics": {"load_history", "load_report"},
    },
    "auditor/routes/work.py": {
        "agent_pack": {"AgentCodingPack", "load_pack"},
        "agent_tokens": {"TokenRefused", "is_job", "resolve"},
    },
})
# Not on the protected list, but each sets a pack's status, or a person's answer to one.
PACK_WRITERS = {"auditor.agent_pack", "auditor.pack_decisions", "auditor.proposal_approval"}
# The calls a file makes while it loads, and what each must be the name of ("" for Python's own): each makes a value of its
# own, or declares a route or a model.
LOADS_WITH = {
    "APIRouter": {"fastapi.APIRouter"}, "Depends": {"fastapi.Depends"}, "Header": {"fastapi.Header"}, "Query": {"fastapi.Query"},
    "Path": {"fastapi.Path"}, "Field": {"pydantic.Field"}, "answers": {"auditor.api_models.answers"},
    "dataclass": {"dataclasses.dataclass"}, "timedelta": {"datetime.timedelta"}, "logging.getLogger": {"logging"},
    "re.compile": {"re"}, "threading.Event": {"threading"}, "threading.Lock": {"threading"},
    "frozenset": {""}, "list": {""}, "set": {""}, "str": {""}, "','.join": {""},
}
ROUTER_TAKES = {"include_in_schema", "tags"}
ROUTE_TAKES = {"dependencies", "include_in_schema", "response_class", "response_model", "responses", "status_code", "tags"}
# All the web framework a file may import, each under its own name.
FRAMEWORK = {"APIRouter", "BackgroundTasks", "Depends", "HTTPException", "Header", "Path", "Query", "Request",
             "FileResponse", "JSONResponse", "PlainTextResponse", "RedirectResponse", "Response", "StreamingResponse"}
# All a file may do with a request it is given. None hands on the app, its routes or the request itself.
REQUEST_READS = {
    "request.base_url", "request.is_disconnected", "request.scope['path']", "request.url",
    "request.app.state.is_person(request)", "request.app.state.output_dir()", "request.app.state.wiki_regenerating()",
}
# What a file does as it loads beside declaring: its source, and why that is fine.
STATEMENTS = {
    ORDINARY: {
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))": "the repo's own root",
    },
    "auditor/routes/moved.py": {
        "for _path in PAGES:\n    router.add_api_route(_path, get_page, methods=['GET'], include_in_schema=False)":
            "one GET handler, which only redirects, on each address in a list the file spells out",
    },
}
# What makes the outcome depend on where the file runs, while it loads.
CHOICES = (ast.IfExp, ast.BoolOp, ast.Compare, ast.If, ast.Match, ast.Try, ast.TryStar, ast.While, ast.For, ast.With,
           ast.NamedExpr)
ENVIRONMENT = {"os", "platform", "socket", "sys"}  # the modules that tell
FIRST_PARTY = {p.parent.name for p in ROOT.glob("*/*.py")} | {p.stem for p in ROOT.glob("*.py")}
SHARED = {"UI_TAG", "output_dir", "person"}  # what the route files take from auditor/routes/__init__.py, and only that
OWNERS = "if the change needs it, the lists in tests/test_api_authority.py are the owner's to change"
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
    """``path:name`` of the code *f* runs, the path from the repo's root and the name with what it is defined inside:
    a function of the same name in another file, one of the same file name included, is another origin."""
    if not isinstance(f, FunctionType):
        return f"no plain function: {type(f).__name__}"  # never its repr, which it could choose
    path = Path(f.__code__.co_filename).resolve()
    name = str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)
    return f"{name}:{f.__code__.co_qualname}"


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
    own = str(Path(str(module.__file__)).resolve().relative_to(ROOT))
    assert names
    assert {n for n in names if not _origin(inspect.unwrap(vars(module)[n])).startswith(f"{own}:")} == set()


def test_the_middleware_and_error_handlers_are_the_ones_listed_and_in_order() -> None:
    app = api_app.app
    assert [_origin(m.kwargs.get("dispatch")) for m in app.user_middleware] == [
        "auditor/api_core.py:_log_actions", "auditor/api_core.py:_revalidate_html",
        "auditor/api_core.py:_time_requests"]
    ours = {k: v for k, v in app.exception_handlers.items() if FastAPI().exception_handlers.get(k) is not v}
    assert [_origin(f) for f in ours.values()] == ["auditor/api_core.py:_log_invalid_request"]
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


# ── what the ordinary files hold ─────────────────────────────────────────────

def _problems(src: str, path: str = ORDINARY) -> list[str]:
    """What *src*, as the file *path*, may not do."""
    tree = ast.parse(src)
    given = _inline_build_router(tree)
    bound = _bound(tree)
    if bound["TYPE_CHECKING"] == ["typing.TYPE_CHECKING"]:  # imports for a type checker: the same rules, as they stand
        tree.body = [m for n in tree.body for m in (n.body if _is_typing_only(n) else [n])]
        bound = _bound(tree)
    bound.update({name: [*bound[name], "given"] for name in given})
    allowed = [n for n in tree.body if ast.unparse(n) in STATEMENTS.get(path, {})]
    out = [f"{n.lineno}: {m.id} is not spelled out in this file" for n in allowed for m in ast.walk(n)
           if isinstance(m, ast.Name) and isinstance(m.ctx, ast.Load) and m.id != "router" and not _spelled_out(m.id, n, bound)]
    tree.body = [n for n in tree.body if n not in allowed]
    declares = (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Expr, ast.Assign,
                ast.AnnAssign)
    out += [f"{n.lineno}: a {type(n).__name__} while it loads" for n in tree.body if not isinstance(n, declares)]
    out += _at_load_beyond(tree, bound)
    defs = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    routes = [d for n in defs for d in n.decorator_list if isinstance(d, ast.Call) and _is_route(d)]
    out += [f"{d.lineno}: a decorator that is no route" for n in defs for d in n.decorator_list if d not in routes]
    named = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == "router"]
    if len(named) != (1 + len(routes) if named else 0):
        out.append("names its router other than to declare a route")
    out += _routes_beyond(tree, routes, bound) + _request_beyond(tree) + _sets_beyond(tree)
    return out + [f"{n.lineno}: {name}" for n, name in _names(tree) if name in INDIRECT] + _uses_beyond(tree, path)


def _inline_build_router(tree: ast.Module) -> set[str]:
    """Puts the body of a ``build_router`` after its signature in the file's own: ``api_app`` calls it as it loads. Returns
    the arguments ``api_app`` has to give."""
    build = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "build_router"), None)
    if build is None or build.decorator_list or ast.unparse(build.body[-1]) != "return router":
        return set()  # as any other function that names a router: a problem
    at = tree.body.index(build)
    body, build.body = build.body[:-1], [ast.Pass()]
    tree.body[at + 1:at + 1] = body
    return {a.arg for a, default in zip(build.args.kwonlyargs, build.args.kw_defaults, strict=True) if default is None}


def _is_typing_only(n: ast.stmt) -> bool:
    return (isinstance(n, ast.If) and ast.unparse(n.test) == "TYPE_CHECKING" and not n.orelse
            and all(isinstance(m, (ast.Import, ast.ImportFrom)) for m in n.body))


def _bound(tree: ast.Module) -> dict[str, list[str]]:
    """Each name the file binds as it loads, and to what, once for every time: the import it is, ``def``, ``literal`` or
    ``made``."""
    out: dict[str, list[str]] = defaultdict(list)
    literal = {id(t) for n in tree.body if isinstance(n, ast.Assign) and _is_literal(n.value) for t in n.targets}
    for n in _at_load(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out[n.name].append("def")
        elif isinstance(n, ast.Import):
            for a in n.names:
                out[a.asname or a.name.split(".")[0]].append(a.name)
        elif isinstance(n, ast.ImportFrom):
            for a in n.names:
                out[a.asname or a.name].append(f"{n.module}.{a.name}")
        elif isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load):
            out[n.id].append("literal" if id(n) in literal else "made")
    return out


def _is_literal(n: ast.expr) -> bool:
    try:
        ast.literal_eval(n)
    except ValueError:
        return False
    return True


def _spelled_out(name: str, at: ast.stmt, bound: dict[str, list[str]]) -> bool:
    """Whether *name*, read in *at*, is Python's own, a library's, a function or a literal of this file, or a loop's."""
    if any(isinstance(m, ast.Name) and m.id == name and isinstance(m.ctx, ast.Store) for m in ast.walk(at)):
        return bound[name] == ["made"]
    return not bound[name] or (len(bound[name]) == 1 and bound[name][0] != "made"
                               and bound[name][0].split(".")[0] not in FIRST_PARTY)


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


def _at_load(tree: ast.Module) -> Iterator[ast.AST]:
    """All that runs when the file loads: a function's default and decorator and a class's fields do, its body doesn't."""
    todo: list[ast.AST] = [tree]
    while todo:
        n = todo.pop()
        yield n
        body = set(map(id, n.body)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) else set()
        todo += [c for c in ast.iter_child_nodes(n) if id(c) not in body]


def _at_load_beyond(tree: ast.Module, bound: dict[str, list[str]]) -> list[str]:
    """Each thing the file does as it loads but make a value. A choice is one too: what is served would then depend on
    where the file runs, and these checks read it in one place."""
    out: list[str] = []
    tells = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names if a.name in ENVIRONMENT}
    tells |= {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module in ENVIRONMENT
              for a in n.names}
    for n in _at_load(tree):
        if isinstance(n, ast.Call) and not _is_route(n):
            does = ast.unparse(n.func)
            if (bound[does.split(".")[0]] or [""])[0] not in LOADS_WITH.get(does, set()) or len(bound[does.split(".")[0]]) > 1:
                out.append(f"{n.lineno}: calls {does} while it loads")
        elif isinstance(n, ast.ClassDef):
            out += [f"{d.lineno}: a class decorated by {ast.unparse(d)}" for d in n.decorator_list
                    if not isinstance(d, ast.Call) and (ast.unparse(d), bound["dataclass"]) != ("dataclass", ["dataclasses.dataclass"])]
        elif isinstance(n, (ast.Attribute, ast.Subscript)) and not isinstance(n.ctx, ast.Load):
            out.append(f"{n.lineno}: sets something of another object while it loads")
        elif isinstance(n, CHOICES) or (isinstance(n, ast.comprehension) and n.ifs):
            out.append(f"{getattr(n, 'lineno', 0)}: a choice ({type(n).__name__}) while it loads")
        elif isinstance(n, ast.Name) and n.id in tells:
            out.append(f"{n.lineno}: reads {n.id} while it loads")
    return out


def _routes_beyond(tree: ast.Module, routes: list[ast.Call], bound: dict[str, list[str]]) -> list[str]:
    """Each route whose address or checks can't be read off the file, and each ``Depends`` on something else than one
    function of this file, of a protected module or of another file checked here."""
    out: list[str] = []
    plain: set[int] = set()
    for r in routes:
        if len(r.args) != 1 or not isinstance(r.args[0], ast.Constant) or not {k.arg for k in r.keywords} <= ROUTE_TAKES:
            out.append(f"{r.lineno}: a route whose address or options are made elsewhere")
        for deps in (k.value for k in r.keywords if k.arg == "dependencies"):
            if isinstance(deps, ast.List) and all(isinstance(d, ast.Call) and ast.unparse(d.func) == "Depends" for d in deps.elts):
                plain |= set(map(id, deps.elts))
            else:
                out.append(f"{r.lineno}: a route whose checks are made elsewhere")
    for n in ast.walk(tree):
        if isinstance(n, ast.arguments):
            plain |= {id(d) for d in (*n.defaults, *n.kw_defaults) if d}
        elif isinstance(n, ast.Call) and ast.unparse(n.func) == "APIRouter":
            if n.args or not {k.arg for k in n.keywords} <= ROUTER_TAKES:
                out.append(f"{n.lineno}: a router made with more than {', '.join(sorted(ROUTER_TAKES))}")
        elif isinstance(n, ast.Call) and ast.unparse(n.func) == "Depends":
            what = n.args[0].id if len(n.args) == 1 and not n.keywords and isinstance(n.args[0], ast.Name) else ""
            if id(n) not in plain or len(bound[what]) != 1 or not _checks(bound[what][0]):
                out.append(f"{n.lineno}: {ast.unparse(n)} is not one known function")
    return out


def _checks(origin: str) -> bool:
    module = origin.rpartition(".")[0]
    return origin in {"def", "given"} or _watched(module) or _module_file(module) in CHECKED


def _request_beyond(tree: ast.Module) -> list[str]:
    """Each use of the web framework or of a request beyond :data:`FRAMEWORK` and :data:`REQUEST_READS`."""
    out: list[str] = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out += [f"{n.lineno}: imports {a.name}" for a in n.names if a.name.split(".")[0] in {"fastapi", "starlette"}]
        elif isinstance(n, ast.ImportFrom) and str(n.module).split(".")[0] in {"fastapi", "starlette"}:
            out += [f"{n.lineno}: imports {a.name} of {n.module}" for a in n.names if a.name not in FRAMEWORK or a.asname]
    given: set[int] = set()
    for f in ast.walk(tree):
        if not isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for a in (*f.args.posonlyargs, *f.args.args, *f.args.kwonlyargs):
            if a.arg == "request" and isinstance(a.annotation, ast.Name) and a.annotation.id == "Request":
                given.add(id(a.annotation))
                fine = {id(m) for n in ast.walk(f) if isinstance(n, ast.expr) and ast.unparse(n) in REQUEST_READS for m in ast.walk(n)}
                out += [f"{m.lineno}: a request used for more than it may be" for m in ast.walk(f)
                        if isinstance(m, ast.Name) and m.id == "request" and id(m) not in fine]
    return out + [f"{n.lineno}: Request other than as `request: Request`" for n in ast.walk(tree)
                  if (isinstance(n, ast.Name) and n.id == "Request" and id(n) not in given)
                  or (isinstance(n, ast.arg) and isinstance(n.annotation, ast.Constant))]


def _sets_beyond(tree: ast.Module) -> list[str]:
    """Each place that sets something of an imported module or object, in a handler too."""
    names = {a.asname or a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
    out: list[str] = []
    for n in ast.walk(tree):
        root: ast.AST = n
        while isinstance(root, (ast.Attribute, ast.Subscript)):
            root = root.value
        if root is not n and not isinstance(n.ctx, ast.Load) and isinstance(root, ast.Name) and root.id in names:
            out.append(f"{n.lineno}: sets {ast.unparse(n)}")
    return out


@functools.cache
def _module_file(module: str) -> str:
    """The repo's file for a dotted module name, or "" when it isn't one of ours."""
    path = module.replace(".", "/")
    return next((f for f in (f"{path}.py", f"{path}/__init__.py") if (ROOT / f).is_file()), "")


@functools.cache
def _watched(module: str) -> bool:
    return module in PACK_WRITERS or bool((f := _module_file(module)) and autonomy.policy_reason([f]))


@functools.cache
def _imported(module: str) -> set[str]:
    """The names a module of ours has from another one."""
    tree = ast.parse((ROOT / _module_file(module)).read_text(encoding="utf-8"))
    return {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}


MISSING = object()


def _member(module: ModuleType, name: str) -> Any:
    """What ``from module import name`` gives, as Python finds it, or :data:`MISSING`."""
    if not hasattr(module, name) and _module_file(f"{module.__name__}.{name}"):
        importlib.import_module(f"{module.__name__}.{name}")
    return getattr(module, name, MISSING)


def _home(obj: Any) -> tuple[str, str]:
    """The module that holds *obj* and its name there, or ("", ""): a module that imports a protected one's function, or
    its store, hands it on."""
    while isinstance(obj, (functools.partial, MethodType)):
        obj = obj.func if isinstance(obj, functools.partial) else obj.__func__
    if isinstance(obj, (FunctionType, type)):
        obj = inspect.unwrap(obj)
        return str(obj.__module__), obj.__qualname__.split(".")[0]
    if isinstance(obj, (dict, list, set)) or type(obj).__module__.split(".")[0] in {*FIRST_PARTY, "fastapi"}:
        for name, module in list(sys.modules.items()):
            if name.split(".")[0] in FIRST_PARTY and _watched(name):
                if held := next((k for k, v in vars(module).items() if v is obj and k not in _imported(name)), ""):
                    return name, held
    return "", ""


def _uses_beyond(tree: ast.Module, path: str) -> list[str]:
    """Each use of a protected module that :data:`USES` doesn't list for *path*, whichever module it is reached by, and
    each use of any module of ours that hides what is used of it."""
    used: list[tuple[int, str, str]] = []
    handles: dict[str, list[ModuleType]] = defaultdict(list)

    def reach(line: int, module: ModuleType, attrs: list[ast.Attribute]) -> None:
        """Follows ``module.a.b`` for as long as it names modules of ours."""
        name = module.__name__
        if _module_file(name) in CHECKED:
            used.append((line, name, "another route file"))
        elif not attrs:
            used.append((line, name, "the module"))
        elif not isinstance(attrs[0].ctx, ast.Load):
            used.append((line, name, f"{attrs[0].attr}, which it sets"))
        elif _watched(name):
            used.append((line, name, attrs[0].attr))
        else:
            got(line, name, attrs[0].attr, _member(module, attrs[0].attr), attrs[1:])

    def got(line: int, source: str, name: str, obj: Any, attrs: list[ast.Attribute]) -> None:
        if obj is MISSING:  # set later, by something these checks can't see
            used.append((line, source, f"no {name} there"))
        elif isinstance(obj, (APIRouter, FastAPI)):
            used.append((line, source, f"{name}, which holds routes"))
        elif isinstance(obj, ModuleType):
            if obj.__name__.split(".")[0] in FIRST_PARTY:
                reach(line, obj, attrs)
        elif _watched((home := _home(obj))[0]):
            used.append((line, *home))

    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            used += [(n.lineno, a.name, "the module") for a in n.names if a.name.split(".")[0] in FIRST_PARTY]
        elif isinstance(n, ast.ImportFrom) and str(n.module).split(".")[0] in FIRST_PARTY:
            source = importlib.import_module(str(n.module))
            for a in n.names:
                if _module_file(source.__name__) in CHECKED and a.name not in SHARED:
                    used.append((n.lineno, f"{source.__name__}.{a.name}", "another route file"))
                elif a.name == "*" or _watched(source.__name__):
                    used.append((n.lineno, source.__name__, a.name))
                elif isinstance(obj := _member(source, a.name), ModuleType):
                    handles[a.asname or a.name].append(obj)
                    if _watched(obj.__name__) and _short(obj.__name__) not in USES[path]:
                        used.append((n.lineno, obj.__name__, "the module"))
                else:
                    got(n.lineno, source.__name__, a.name, obj, [])
    inside = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    for n in ast.walk(tree):
        attrs: list[ast.Attribute] = []
        root: ast.AST = n
        while isinstance(root, ast.Attribute):
            attrs.insert(0, root)
            root = root.value
        if id(n) not in inside and isinstance(root, ast.Name):
            for module in handles.get(root.id, []):
                reach(root.lineno, module, attrs)
    return [f"{line}: {module}: {what}" for line, module, what in used if what not in USES[path].get(_short(module), set())]


def _short(module: str) -> str:
    package, _, name = module.partition(".")
    return name if package == "auditor" else module


@pytest.mark.parametrize("path", CHECKED)
def test_an_ordinary_file_only_declares_routes(path: str) -> None:
    assert not autonomy.policy_reason([path])  # an agent's PR may change it, so the rest of this file matters
    problems = _problems((ROOT / path).read_text(encoding="utf-8"), path)
    assert not problems, f"{path} does more than declare routes ({OWNERS})"


def test_what_is_listed_is_still_there(monkeypatch: pytest.MonkeyPatch) -> None:
    """An entry nothing needs any more would excuse the next use of it."""
    assert {*USES, *STATEMENTS} <= set(CHECKED)
    for path, allowed in STATEMENTS.items():
        body = [ast.unparse(n) for n in ast.parse((ROOT / path).read_text(encoding="utf-8")).body]
        assert set(allowed) <= set(body), path
    listed = {(path, module, name) for path, uses in USES.items() for module, names in uses.items() for name in names}
    monkeypatch.setitem(globals(), "USES", defaultdict(dict))
    used = {(path, *u.split(": ")[1:]) for path in CHECKED
            for u in _uses_beyond(ast.parse((ROOT / path).read_text(encoding="utf-8")), path)}
    assert not listed - {(path, _short(module), name) for path, module, name in used}


BROKEN = [
    # a protected module, by its own name
    ("from auditor.api_core import app", "api_core: app"),
    ("from auditor import merge_grants", "merge_grants: the module"),
    ("from auditor import api_core\n\ndef planted():\n    return api_core.app", "api_core: app"),
    ("def planted():\n    from auditor import merge_grants\n    return merge_grants.add", "merge_grants: add"),
    ("def planted():\n    from auditor.agent_pack import update_pack_status as done\n    return done",
     "agent_pack: update_pack_status"),
    ("def planted():\n    import auditor.server_merge", "server_merge: the module"),
    ("def planted():\n    from auditor.proposal_approval import set_status\n    return set_status",
     "proposal_approval: set_status"),
    ("def planted():\n    from auditor import pack_decisions\n    return pack_decisions.answer", "pack_decisions: answer"),
    ("def planted():\n    action_log.agent = str", "agent, which it sets"),
    ("def planted():\n    return action_log.set_caller", "action_log: set_caller"),
    ("def planted():\n    return [action_log]", "action_log: the module"),
    # Python's ways round an import
    ("def planted():\n    import sys\n    return sys.modules", ": modules"),
    ("def planted():\n    import sys\n    return getattr(sys, 'modules')", ": modules"),
    ("import importlib", ": importlib"),
    ("import auditor", "auditor: the module"),
    ("from . import merge_grants", ": vars"),
    ("from importlib import import_module", ": importlib"),
    ("def planted(x):\n    return getattr(x, '__dict__')", ": getattr"),
    ("def planted(x):\n    return x.__dict__", ": vars"),
    # what runs as the file loads
    ("router.routes.clear()", "calls router.routes.clear"),
    ("action_log.agent = str", "sets something of another object"),
    ("X = print(1)", "calls print"),
    ("if True:\n    X = 1", "a If"),
    ("def f(x=print(1)): ...", "calls print"),
    ("class C:\n    x = print(1)", "calls print"),
    ("@print\ndef f(): ...", "no route"),
    ("@print\nclass C: ...", "a class decorated by print"),
    ("def planted():\n    router.routes.clear()", "names its router"),
    ("def re(): ...\n\nX = re.compile('a')", "calls re.compile"),
    ("from auditor.textio import LENIENT_TEXT as Query\n\nX = Query()", "calls Query"),
    # a factory's signature, which runs as api_app loads
    ("def build_router(x=print(1)):\n    return router", "calls print"),
    ("def build_router(*, x: print(1)):\n    return router", "calls print"),
    ("def build_router(*, check=person):\n    @router.post('/x', dependencies=[Depends(check)])\n    def planted(): ...\n    return router",
     "not one known function"),
    # what is served chosen by where the file runs
    ("X = os.environ['A']", "reads os"),
    ("X = [1, 2]['A' in os.environ]", "a choice"),
    ("X = 1 if os.environ else 2", "a choice"),
    ("X = {'posix': 1}[os.name]", "reads os"),
    ("from os import environ as e\nX = e['A']", "reads e"),
    ("class C:\n    if 'A' in os.environ:\n        x = 1", "a choice"),
    ("if TYPE_CHECKING:\n    from auditor.textio import LENIENT_TEXT", "a If"),
    ("from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    X = 1", "a If"),
    ("@router.post('/x', dependencies=[Depends(_require_mutating_auth)] if limits.LOCAL_ENV else [])\ndef planted(): ...",
     "a choice"),
    ("@router.post('/x', dependencies=[Depends(_require_mutating_auth if limits.LOCAL_ENV else person)])\ndef planted(): ...",
     "a choice"),
    # a route whose address or checks the file doesn't show
    ("@router.post('/x', dependencies=[[Depends(person)], [Depends(_require_mutating_auth)]][limits.DAY_OF_MONTH.lo])\ndef planted(): ...",
     "checks are made elsewhere"),
    ("@router.post('/x', dependencies=limits.OUTSIDE_PROVIDERS)\ndef planted(): ...", "checks are made elsewhere"),
    ("@router.post('/x', dependencies=[_require_mutating_auth])\ndef planted(): ...", "checks are made elsewhere"),
    ("@router.post('/x', dependencies=[Depends(_require_mutating_auth), *limits.OUTSIDE_PROVIDERS])\ndef planted(): ...",
     "checks are made elsewhere"),
    ("@router.post('/x', **limits.__annotations__)\ndef planted(): ...", "options are made elsewhere"),
    ("@router.post(limits.LOCAL_ENV, dependencies=[Depends(_require_mutating_auth)])\ndef planted(): ...",
     "address or options are made elsewhere"),
    ("@router.post('/x', dependencies=[Depends(_require_mutating_auth)], name=limits.LOCAL_ENV)\ndef planted(): ...",
     "options are made elsewhere"),
    ("from auditor.limits import number as check\n\n@router.post('/x', dependencies=[Depends(check)])\ndef planted(): ...",
     "not one known function"),
    ("def person(): ...\n\n@router.post('/x', dependencies=[Depends(person)])\ndef planted(): ...", "not one known function"),
    ("from fastapi import Depends as check\n\n@router.post('/x', dependencies=[check(_require_mutating_auth)])\ndef planted(): ...",
     "imports Depends of fastapi"),
    ("X = APIRouter(prefix='/a')", "a router made with more"),
    ("X = APIRouter(route_class=limits.LimitsError)", "a router made with more"),
    # a protected module, by another name
    ("def planted():\n    from auditor import mcp_server\n    return mcp_server.agent_tokens.add", "agent_tokens: add"),
    ("def planted():\n    from auditor import mcp_server\n    x = mcp_server\n    return x.agent_tokens.add",
     "mcp_server: the module"),
    ("def planted():\n    from auditor.mcp_server import agent_tokens\n    return agent_tokens.add", "agent_tokens: add"),
    ("def planted():\n    from auditor import merge_grants as other\n    return other.add", "merge_grants: add"),
    ("def planted():\n    import conductor.mirrors", "conductor.mirrors: the module"),
    ("def planted():\n    from conductor import mirrors\n    return mirrors", "conductor.mirrors: the module"),
    ("from auditor.textio import *", "textio: *"),
    ("from semantic.embedding_index import get_secret_from_env", "config: get_secret_from_env"),
    # a module or an object of another file, changed
    ("def planted():\n    limits.number = str", "sets limits.number"),
    ("def planted():\n    json.dumps = str", "sets json.dumps"),
    ("def planted():\n    del json.dumps", "sets json.dumps"),
    # another file's routes
    ("def planted():\n    from auditor.routes.ops import router as other\n    other.routes.clear()", "another route file"),
    ("def planted():\n    from auditor.routes import ops\n    ops.router.routes.clear()", "another route file"),
    ("def planted():\n    from auditor.routes.ops import get_timers\n    return get_timers", "another route file"),
    # the app, by the request
    ("def planted(request: Request):\n    request.app.dependency_overrides.clear()", "a request used for more"),
    ("def planted(request: Request):\n    request.app.state.is_person = str", "a request used for more"),
    ("def planted(request: Request):\n    return request.scope['router']", "a request used for more"),
    ("def planted(request: Request):\n    return request['app']", "a request used for more"),
    ("def planted(request: Request):\n    return request['router']", "a request used for more"),
    ("def planted(request: Request):\n    return request.get('router')", "a request used for more"),
    ("def planted(request: Request):\n    return request.scope.get('router')", "a request used for more"),
    ("def planted(request: Request):\n    return [*request.values()]", "a request used for more"),
    ("def planted(request: Request):\n    return request", "a request used for more"),
    ("def planted(request: Request):\n    x = request\n    return x", "a request used for more"),
    ("def planted(r: Request):\n    return r['router']", "Request other than as"),
    ("def planted(request: 'Request'):\n    return request['router']", "Request other than as"),
    ("def planted(request: Annotated[Request, 1]):\n    return request['router']", "Request other than as"),
    ("from starlette.requests import HTTPConnection", "imports HTTPConnection"),
    ("import fastapi", "imports fastapi"),
]


@pytest.mark.parametrize(("added", "why"), BROKEN)
def test_the_check_of_the_ordinary_file_sees_each_way_out(added: str, why: str) -> None:
    """Each added to the real file, and refused for what it tests, not for a name that isn't there."""
    problems = _problems(f"{(ROOT / ORDINARY).read_text(encoding='utf-8')}\n\n{added}\n")
    assert [p for p in problems if why in p]
    assert not [p for p in problems if re.search(r": no \w+ there$", p)]


@pytest.mark.parametrize("added", [
    "X = frozenset({'a', 'b'})",
    "from datetime import timedelta\n\nX = timedelta(hours=1)",
    "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from auditor.textio import LENIENT_TEXT as T",
    "from dataclasses import dataclass\n\n@dataclass(frozen=True)\nclass C:\n    x: int = 1",
    "@router.post('/x', dependencies=[Depends(_require_mutating_auth)])\ndef f(request: Request) -> str:\n    return request.url.path",
])
def test_an_ordinary_change_passes(added: str) -> None:
    assert _problems(f"{(ROOT / ORDINARY).read_text(encoding='utf-8')}\n\n{added}\n") == []


def test_a_name_that_is_not_there_is_refused() -> None:
    assert _uses_beyond(ast.parse("from auditor import trust_status\ntrust_status.autonomy.refresh"), ORDINARY)


@pytest.mark.parametrize("new", ["PAGES = limits.OUTSIDE_PROVIDERS", "from auditor.limits import OUTSIDE_PROVIDERS as PAGES"])
def test_the_addresses_a_loop_serves_are_spelled_out(new: str) -> None:
    path = "auditor/routes/moved.py"
    src = (ROOT / path).read_text(encoding="utf-8")
    changed = re.sub(r"^PAGES = .*$", f"from auditor import limits\n{new}", src, flags=re.MULTILINE)
    assert changed != src
    assert [p for p in _problems(changed, path) if "PAGES is not spelled out" in p]


@pytest.mark.parametrize("path", ROUTES)
def test_the_check_sees_a_route_that_issues_a_token_in_each_file(path: str) -> None:
    """Each way in turn: the module by name, a function of it, and by a module that imports it."""
    src = (ROOT / path).read_text(encoding="utf-8")
    for got in ("from auditor import agent_tokens", "from auditor.agent_tokens import add",
                "from auditor.mcp_server import agent_tokens"):
        call = "add" if got.endswith("import add") else "agent_tokens.add"
        added = f"def planted():\n    {got}\n    return {call}('claude-code:claude-opus-5.5', 'admin')"
        assert [p for p in _problems(f"{src}\n\n{added}\n", path) if p.endswith("agent_tokens: add")], got


def test_a_function_handed_on_is_still_the_protected_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import limits

    for name, value in (("one", agent_tokens.add), ("two", functools.partial(agent_tokens.add, "a:b")), ("app", api_core.app)):
        monkeypatch.setattr(limits, name, value, raising=False)
        assert _uses_beyond(ast.parse(f"from auditor.limits import {name}"), ORDINARY), name
        assert _uses_beyond(ast.parse(f"from auditor import limits\nlimits.{name}"), ORDINARY), name


def test_an_origin_is_the_whole_path_and_name(tmp_path: Path) -> None:
    """A file of the same name elsewhere, a function inside another, and an object that says it is the check."""
    assert _origin(api_app.app.state.write_auth) == WRITE_AUTH
    there = tmp_path / "api_core.py"
    there.write_text("def _require_mutating_auth(): ...\n", encoding="utf-8")
    assert _origin(runpy.run_path(str(there))["_require_mutating_auth"]) != WRITE_AUTH

    class Says:
        def __repr__(self) -> str:
            return WRITE_AUTH

    assert _origin(Says()) != WRITE_AUTH


def test_these_checks_and_what_they_rely_on_are_protected() -> None:
    for path in ("tests/test_api_authority.py", "auditor/api_app.py", "auditor/api_core.py", "docker-compose.yml"):
        assert autonomy.policy_reason([path]), path
