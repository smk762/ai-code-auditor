"""Secret-exposure class guard (``pack-class-secret-exposure``, CWE-200, #1148).

The part of the class a check can hold: a request is given a credential only by :mod:`auditor.http_credential`,
which refuses a URL that is plain http to a host neither this machine nor listed in ``ARGUS_PLAIN_HTTP_KEY_HOSTS``
(the rule is ``argus_cortex.net.plaintext_credential_host``, the suite's one copy), and whose urllib requests carry
the credential on the first request and on a redirect to the same scheme, host and port, never to another.

:func:`findings` reports a credential header (:data:`CREDENTIAL_HEADERS`) written anywhere
else: as a key of a dict or dict comprehension (literal, concatenated, interpolated f-string, conditional expression,
or constant-bound variable), stored under its name, passed to ``add_header``, ``add_unredirected_header``,
``setdefault``, ``update(<header>=...)`` or ``dict(<header>=...)``, or attached via ``auth=`` / ``.auth = ...`` on a
``requests`` / ``httpx`` request, client or session. Reading one (``headers.get("Authorization")``) or naming one in
text is not a hit.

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
from collections.abc import Mapping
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
_HTTP_AUTH_CTORS = _HTTP_SESSION_CTORS | {"Request"}
_FUNC_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_MAX_CONST_COMBINATIONS = 16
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

ConstEnv = dict[str, frozenset[str]]


def _const_strs(node: ast.AST | None, env: Mapping[str, frozenset[str]] = {}) -> frozenset[str]:
    """Constant string value(s) *node* can evaluate to at this program point, or ``frozenset()``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return frozenset({node.value})
    if isinstance(node, ast.Name):
        return env.get(node.id, frozenset())
    if isinstance(node, ast.NamedExpr):
        return _const_strs(node.value, env)
    if isinstance(node, ast.IfExp):
        merged = _const_strs(node.body, env) | _const_strs(node.orelse, env)
        return merged if len(merged) <= _MAX_CONST_COMBINATIONS else frozenset()
    if isinstance(node, ast.FormattedValue):
        if node.format_spec is not None or node.conversion not in (-1, 115):
            return frozenset()
        return _const_strs(node.value, env)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _const_strs(node.left, env)
        right = _const_strs(node.right, env)
        if not left or not right or len(left) * len(right) > _MAX_CONST_COMBINATIONS:
            return frozenset()
        return frozenset(lhs + rhs for lhs in left for rhs in right)
    if isinstance(node, ast.JoinedStr):
        acc: frozenset[str] = frozenset({""})
        for part in node.values:
            vals = _const_strs(part, env)
            if not vals or len(acc) * len(vals) > _MAX_CONST_COMBINATIONS:
                return frozenset()
            acc = frozenset(prefix + s for prefix in acc for s in vals)
        return acc
    return frozenset()


def _is_credential(node: ast.AST | None, env: Mapping[str, frozenset[str]] = {}) -> bool:
    return any(val.lower() in CREDENTIAL_HEADERS for val in _const_strs(node, env))


def _is_none_const(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _http_module_root(node: ast.AST, http_modules: set[str]) -> bool:
    """True when *node* is ``requests`` / ``httpx`` (or an import alias, or ``requests.sessions``)."""
    cur = node
    if isinstance(cur, ast.Attribute) and cur.attr in ("sessions", "models", "_client"):
        cur = cur.value
    return isinstance(cur, ast.Name) and cur.id in http_modules


def _is_session_ctor(
    node: ast.AST | None,
    http_modules: set[str],
    http_names: Mapping[str, str],
) -> bool:
    if not isinstance(node, ast.Call):
        return False
    fn = node.func
    if isinstance(fn, ast.Attribute) and fn.attr in _HTTP_SESSION_CTORS:
        return _http_module_root(fn.value, http_modules)
    if isinstance(fn, ast.Name):
        return http_names.get(fn.id) in _HTTP_SESSION_CTORS
    return False


def _is_session_expr(
    node: ast.AST,
    sessions: set[str],
    shared_sessions: set[str],
    http_modules: set[str],
    http_names: Mapping[str, str],
) -> bool:
    if isinstance(node, ast.Name) and node.id in sessions:
        return True
    if _is_session_ctor(node, http_modules, http_names):
        return True
    key = ast.unparse(node) if isinstance(node, ast.Attribute) else ""
    return bool(key and key in shared_sessions)


def _is_http_auth_target(
    func: ast.AST,
    sessions: set[str],
    shared_sessions: set[str],
    http_modules: set[str],
    http_names: Mapping[str, str],
) -> bool:
    if isinstance(func, ast.Attribute):
        if _http_module_root(func.value, http_modules) and (
            func.attr in _HTTP_VERBS or func.attr in _HTTP_AUTH_CTORS
        ):
            return True
        if func.attr in _HTTP_VERBS and _is_session_expr(
            func.value, sessions, shared_sessions, http_modules, http_names
        ):
            return True
    if isinstance(func, ast.Name):
        orig = http_names.get(func.id, "")
        if orig in _HTTP_VERBS or orig in _HTTP_AUTH_CTORS:
            return True
    return False


def _param_names(fn: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> set[str]:
    args = fn.args
    names = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    if args.vararg is not None:
        names.add(args.vararg.arg)
    if args.kwarg is not None:
        names.add(args.kwarg.arg)
    return names


def _bind_target(
    target: ast.AST,
    value: ast.AST | None,
    env: ConstEnv,
    sessions: set[str],
    http_modules: set[str],
    http_names: Mapping[str, str],
    *,
    merge: bool = False,
) -> None:
    if isinstance(target, (ast.Tuple, ast.List)):
        elts = value.elts if isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(target.elts) else None
        for idx, sub_t in enumerate(target.elts):
            _bind_target(
                sub_t,
                elts[idx] if elts is not None else None,
                env,
                sessions,
                http_modules,
                http_names,
                merge=merge,
            )
        return
    if not isinstance(target, ast.Name):
        return
    name = target.id
    consts = _const_strs(value, env) if value is not None else frozenset()
    if merge:
        combined = env.get(name, frozenset()) | consts
        if combined and len(combined) <= _MAX_CONST_COMBINATIONS:
            env[name] = combined
        elif not combined:
            env.pop(name, None)
    elif consts:
        env[name] = consts
    else:
        env.pop(name, None)

    is_sess = _is_session_ctor(value, http_modules, http_names)
    if merge:
        if is_sess:
            sessions.add(name)
    elif is_sess:
        sessions.add(name)
    else:
        sessions.discard(name)


def _bind_iter_target(target: ast.AST, iter_node: ast.AST, env: ConstEnv, sessions: set[str], *, merge: bool = False) -> None:
    """Bind comprehension or ``for``-loop *target* when *iter_node* is a literal collection of constants."""
    if isinstance(iter_node, (ast.Tuple, ast.List, ast.Set)):
        if isinstance(target, ast.Name):
            vals: set[str] = set()
            for elt in iter_node.elts:
                vals.update(_const_strs(elt, env))
            if merge:
                vals.update(env.get(target.id, frozenset()))
            if vals and len(vals) <= _MAX_CONST_COMBINATIONS:
                env[target.id] = frozenset(vals)
            elif not merge:
                env.pop(target.id, None)
            sessions.discard(target.id)
            return
        if isinstance(target, (ast.Tuple, ast.List)):
            col_vals: list[set[str]] = [set() for _ in target.elts]
            matched = False
            for elt in iter_node.elts:
                if isinstance(elt, (ast.Tuple, ast.List)) and len(elt.elts) == len(target.elts):
                    matched = True
                    for idx, sub_elt in enumerate(elt.elts):
                        col_vals[idx].update(_const_strs(sub_elt, env))
            for idx, sub_t in enumerate(target.elts):
                if isinstance(sub_t, ast.Name):
                    comb = col_vals[idx] | (set(env.get(sub_t.id, frozenset())) if merge else set())
                    if matched and comb and len(comb) <= _MAX_CONST_COMBINATIONS:
                        env[sub_t.id] = frozenset(comb)
                    elif not merge:
                        env.pop(sub_t.id, None)
                    sessions.discard(sub_t.id)
            return
    for n in ast.walk(target):
        if isinstance(n, ast.Name):
            if not merge:
                env.pop(n.id, None)
            sessions.discard(n.id)


def _merge_envs(*envs: ConstEnv) -> ConstEnv:
    merged: ConstEnv = {}
    for e in envs:
        for k, vals in e.items():
            comb = merged.get(k, frozenset()) | vals
            if len(comb) <= _MAX_CONST_COMBINATIONS:
                merged[k] = comb
    return merged


def findings(path: Path) -> list[int]:
    """The line of every credential header or HTTP ``auth=`` *path* writes by hand, one entry per hit."""
    tree_root = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    all_nodes = list(ast.walk(tree_root))
    http_modules: set[str] = set(_HTTP_LIBS)
    http_names: dict[str, str] = {}
    for n in all_nodes:
        if isinstance(n, ast.Import):
            for alias in n.names:
                top = alias.name.split(".", 1)[0]
                if top in _HTTP_LIBS:
                    if alias.asname:
                        http_modules.add(alias.asname)
                    else:
                        http_modules.add(top)
        elif isinstance(n, ast.ImportFrom) and (n.module or "").split(".", 1)[0] in _HTTP_LIBS:
            for alias in n.names:
                http_names[alias.asname or alias.name] = alias.name

    shared_sessions: set[str] = set()
    for n in all_nodes:
        if isinstance(n, ast.Assign) and _is_session_ctor(n.value, http_modules, http_names):
            for t in n.targets:
                if isinstance(t, ast.Attribute):
                    shared_sessions.add(ast.unparse(t))
        elif isinstance(n, ast.AnnAssign) and _is_session_ctor(n.value, http_modules, http_names):
            if isinstance(n.target, ast.Attribute):
                shared_sessions.add(ast.unparse(n.target))
        elif isinstance(n, ast.withitem) and n.optional_vars is not None and _is_session_ctor(
            n.context_expr, http_modules, http_names
        ):
            if isinstance(n.optional_vars, ast.Attribute):
                shared_sessions.add(ast.unparse(n.optional_vars))

    hits: list[int] = []

    def check_expr(node: ast.AST | None, env: ConstEnv, sessions: set[str]) -> None:
        if node is None:
            return
        if isinstance(node, _FUNC_SCOPES):
            scan_func(node, env, sessions)
            return
        if isinstance(node, ast.NamedExpr):
            check_expr(node.value, env, sessions)
            _bind_target(node.target, node.value, env, sessions, http_modules, http_names)
            return
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=True):
                if k is not None:
                    check_expr(k, env, sessions)
                    if _is_credential(k, env):
                        hits.append(k.lineno)
                check_expr(v, env, sessions)
            return
        if isinstance(node, ast.DictComp):
            comp_env = dict(env)
            comp_sessions = set(sessions)
            for gen in node.generators:
                check_expr(gen.iter, comp_env, comp_sessions)
                _bind_iter_target(gen.target, gen.iter, comp_env, comp_sessions)
                for cond in gen.ifs:
                    check_expr(cond, comp_env, comp_sessions)
            check_expr(node.key, comp_env, comp_sessions)
            if _is_credential(node.key, comp_env):
                hits.append(node.key.lineno)
            check_expr(node.value, comp_env, comp_sessions)
            return
        if isinstance(node, ast.Call):
            for child in ast.iter_child_nodes(node):
                check_expr(child, env, sessions)
            if isinstance(node.func, ast.Attribute) and node.func.attr in _SETTERS:
                key_arg: ast.AST | None = node.args[0] if node.args else None
                if key_arg is None:
                    for kw in node.keywords:
                        if kw.arg in ("key", "name"):
                            key_arg = kw.value
                            break
                if key_arg is not None and _is_credential(key_arg, env):
                    hits.append(node.lineno)
            elif (isinstance(node.func, ast.Attribute) and node.func.attr == "update") or (
                isinstance(node.func, ast.Name) and node.func.id == "dict" and "dict" not in env
            ):
                for kw in node.keywords:
                    if kw.arg is not None and kw.arg.lower() in CREDENTIAL_HEADERS:
                        hits.append(kw.lineno)
            if _is_http_auth_target(node.func, sessions, shared_sessions, http_modules, http_names):
                for kw in node.keywords:
                    if kw.arg == "auth" and not _is_none_const(kw.value):
                        hits.append(kw.lineno)
            return
        for child in ast.iter_child_nodes(node):
            check_expr(child, env, sessions)

    def scan_func(
        fn: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
        lexical_env: ConstEnv,
        lexical_sessions: set[str],
    ) -> None:
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in fn.decorator_list:
                check_expr(dec, lexical_env, lexical_sessions)
            for default in (*fn.args.defaults, *(d for d in fn.args.kw_defaults if d is not None)):
                check_expr(default, lexical_env, lexical_sessions)
        else:
            for default in (*fn.args.defaults, *(d for d in fn.args.kw_defaults if d is not None)):
                check_expr(default, lexical_env, lexical_sessions)
        fn_env = dict(lexical_env)
        fn_sessions = set(lexical_sessions)
        for p in _param_names(fn):
            fn_env.pop(p, None)
            fn_sessions.discard(p)
        if isinstance(fn, ast.Lambda):
            check_expr(fn.body, fn_env, fn_sessions)
        else:
            scan_block(fn.body, fn_env, fn_sessions, lexical_env, lexical_sessions)

    def scan_stmt(
        stmt: ast.stmt,
        env: ConstEnv,
        sessions: set[str],
        lexical_env: ConstEnv,
        lexical_sessions: set[str],
    ) -> None:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # Functions inherit current module/enclosing-function bindings (not ClassDef body dict).
            base_env = env if lexical_env is env else lexical_env
            base_sess = sessions if lexical_sessions is sessions else lexical_sessions
            scan_func(stmt, base_env, base_sess)
            env.pop(stmt.name, None)
            sessions.discard(stmt.name)
            return
        if isinstance(stmt, ast.ClassDef):
            for dec in stmt.decorator_list:
                check_expr(dec, env, sessions)
            for base in stmt.bases:
                check_expr(base, env, sessions)
            for kw in stmt.keywords:
                check_expr(kw.value, env, sessions)
            cls_env = dict(lexical_env)
            cls_sessions = set(lexical_sessions)
            scan_block(stmt.body, cls_env, cls_sessions, lexical_env, lexical_sessions)
            env.pop(stmt.name, None)
            sessions.discard(stmt.name)
            return
        if isinstance(stmt, ast.Assign):
            check_expr(stmt.value, env, sessions)
            auth_written = False
            for t in stmt.targets:
                if isinstance(t, ast.Subscript) and isinstance(t.ctx, ast.Store):
                    check_expr(t.value, env, sessions)
                    check_expr(t.slice, env, sessions)
                    if _is_credential(t.slice, env):
                        hits.append(stmt.lineno)
                elif (
                    isinstance(t, ast.Attribute)
                    and t.attr == "auth"
                    and not _is_none_const(stmt.value)
                    and _is_session_expr(t.value, sessions, shared_sessions, http_modules, http_names)
                ):
                    check_expr(t.value, env, sessions)
                    auth_written = True
                else:
                    _bind_target(t, stmt.value, env, sessions, http_modules, http_names)
            if auth_written:
                hits.append(stmt.lineno)
            return
        if isinstance(stmt, ast.AnnAssign):
            check_expr(stmt.value, env, sessions)
            t = stmt.target
            if isinstance(t, ast.Subscript) and isinstance(t.ctx, ast.Store):
                check_expr(t.value, env, sessions)
                check_expr(t.slice, env, sessions)
                if _is_credential(t.slice, env):
                    hits.append(stmt.lineno)
            elif (
                isinstance(t, ast.Attribute)
                and t.attr == "auth"
                and stmt.value is not None
                and not _is_none_const(stmt.value)
                and _is_session_expr(t.value, sessions, shared_sessions, http_modules, http_names)
            ):
                check_expr(t.value, env, sessions)
                hits.append(stmt.lineno)
            elif stmt.value is not None:
                _bind_target(t, stmt.value, env, sessions, http_modules, http_names)
            return
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                check_expr(item.context_expr, env, sessions)
                if item.optional_vars is not None:
                    _bind_target(item.optional_vars, item.context_expr, env, sessions, http_modules, http_names)
            scan_block(stmt.body, env, sessions, lexical_env, lexical_sessions)
            return
        if isinstance(stmt, ast.If):
            check_expr(stmt.test, env, sessions)
            body_env, body_sess = dict(env), set(sessions)
            else_env, else_sess = dict(env), set(sessions)
            scan_block(stmt.body, body_env, body_sess, body_env if lexical_env is env else lexical_env, body_sess if lexical_sessions is sessions else lexical_sessions)
            scan_block(stmt.orelse, else_env, else_sess, else_env if lexical_env is env else lexical_env, else_sess if lexical_sessions is sessions else lexical_sessions)
            env.clear()
            env.update(_merge_envs(body_env, else_env))
            sessions.clear()
            sessions.update(body_sess | else_sess)
            return
        if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            pre_env = dict(env)
            loop_env, loop_sess = dict(env), set(sessions)
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                check_expr(stmt.iter, loop_env, loop_sess)
                _bind_iter_target(stmt.target, stmt.iter, loop_env, loop_sess, merge=True)
            else:
                check_expr(stmt.test, loop_env, loop_sess)
            scan_block(stmt.body, loop_env, loop_sess, loop_env if lexical_env is env else lexical_env, loop_sess if lexical_sessions is sessions else lexical_sessions)
            scan_block(stmt.orelse, loop_env, loop_sess, loop_env if lexical_env is env else lexical_env, loop_sess if lexical_sessions is sessions else lexical_sessions)
            merged_loop = _merge_envs(pre_env, loop_env)
            env.clear()
            env.update(merged_loop)
            sessions.update(loop_sess)
            return
        if isinstance(stmt, (ast.Try, ast.TryStar)):
            pre_try = dict(env)
            try_envs: list[ConstEnv] = []
            try_sess: set[str] = set(sessions)
            for block in (stmt.body, *(h.body for h in stmt.handlers), stmt.orelse, stmt.finalbody):
                if not block:
                    continue
                b_env, b_sess = dict(pre_try), set(sessions)
                scan_block(block, b_env, b_sess, b_env if lexical_env is env else lexical_env, b_sess if lexical_sessions is sessions else lexical_sessions)
                try_envs.append(b_env)
                try_sess |= b_sess
            if try_envs:
                merged_try = _merge_envs(pre_try, *try_envs)
                env.clear()
                env.update(merged_try)
            sessions.update(try_sess)
            return
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.stmt):
                scan_stmt(child, env, sessions, lexical_env, lexical_sessions)
            else:
                check_expr(child, env, sessions)

    def scan_block(
        stmts: list[ast.stmt],
        env: ConstEnv,
        sessions: set[str],
        lexical_env: ConstEnv,
        lexical_sessions: set[str],
    ) -> None:
        for s in stmts:
            scan_stmt(s, env, sessions, lexical_env, lexical_sessions)

    mod_env: ConstEnv = {}
    mod_sessions: set[str] = set()
    scan_block(tree_root.body, mod_env, mod_sessions, mod_env, mod_sessions)
    return sorted(hits)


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
    assert got == _expected("unguarded.py") and len(got) == 18, got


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
