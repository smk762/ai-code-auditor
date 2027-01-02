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
import textwrap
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
_HTTP_SUBMODULES = {"sessions", "models", "_client"}
_HTTP_VERBS = {"get", "post", "put", "patch", "delete", "head", "options", "request", "stream", "send"}
_HTTP_SESSION_CTORS = {"Session", "Client", "AsyncClient"}
_HTTP_MODULE_SESSION_FACTORIES = _HTTP_SESSION_CTORS | {"session"}
_HTTP_AUTH_CTORS = _HTTP_SESSION_CTORS | {"Request"}
_COMPREHENSIONS = (ast.DictComp, ast.ListComp, ast.SetComp, ast.GeneratorExp)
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


def _unwrap_named(node: ast.AST | None) -> ast.AST | None:
    cur = node
    while isinstance(cur, ast.NamedExpr):
        cur = cur.value
    return cur


def _http_module_root(node: ast.AST, http_modules: set[str], http_submodules: set[str]) -> bool:
    """True when *node* is ``requests`` / ``httpx``, an import alias, or ``requests.sessions``."""
    if isinstance(node, ast.Name):
        return node.id in http_modules or node.id in http_submodules
    if isinstance(node, ast.Attribute) and node.attr in _HTTP_SUBMODULES:
        return isinstance(node.value, ast.Name) and node.value.id in http_modules
    return False


def _is_session_ctor(
    node: ast.AST | None,
    http_modules: set[str],
    http_submodules: set[str],
    http_names: Mapping[str, str],
) -> bool:
    raw = _unwrap_named(node)
    if not isinstance(raw, ast.Call):
        return False
    fn = raw.func
    if isinstance(fn, ast.Attribute) and fn.attr in _HTTP_MODULE_SESSION_FACTORIES:
        return _http_module_root(fn.value, http_modules, http_submodules)
    if isinstance(fn, ast.Name):
        return http_names.get(fn.id) in _HTTP_MODULE_SESSION_FACTORIES
    return False


def _is_session_expr(
    node: ast.AST,
    sessions: set[str],
    shared_sessions: set[str],
    http_modules: set[str],
    http_submodules: set[str],
    http_names: Mapping[str, str],
) -> bool:
    raw = _unwrap_named(node)
    if raw is None:
        return False
    if isinstance(raw, ast.Name) and raw.id in sessions:
        return True
    if _is_session_ctor(raw, http_modules, http_submodules, http_names):
        return True
    key = ast.unparse(raw) if isinstance(raw, ast.Attribute) else ""
    return bool(key and key in shared_sessions)


def _is_http_auth_target(
    func: ast.AST,
    sessions: set[str],
    shared_sessions: set[str],
    http_modules: set[str],
    http_submodules: set[str],
    http_names: Mapping[str, str],
) -> bool:
    if isinstance(func, ast.Attribute):
        if _http_module_root(func.value, http_modules, http_submodules) and (
            func.attr in _HTTP_VERBS or func.attr in _HTTP_AUTH_CTORS
        ):
            return True
        if func.attr in _HTTP_VERBS and _is_session_expr(
            func.value, sessions, shared_sessions, http_modules, http_submodules, http_names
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
    shared_sessions: set[str],
    http_modules: set[str],
    http_submodules: set[str],
    http_names: Mapping[str, str],
    *,
    merge: bool = False,
) -> None:
    if isinstance(target, ast.Starred):
        _bind_target(
            target.value,
            None,
            env,
            sessions,
            shared_sessions,
            http_modules,
            http_submodules,
            http_names,
            merge=merge,
        )
        return
    if isinstance(target, (ast.Tuple, ast.List)):
        elts = (
            value.elts
            if isinstance(value, (ast.Tuple, ast.List))
            and len(value.elts) == len(target.elts)
            and not any(isinstance(e, ast.Starred) for e in (*target.elts, *value.elts))
            else None
        )
        for idx, sub_t in enumerate(target.elts):
            _bind_target(
                sub_t,
                elts[idx] if elts is not None else None,
                env,
                sessions,
                shared_sessions,
                http_modules,
                http_submodules,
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

    is_sess = value is not None and _is_session_expr(
        value, sessions, shared_sessions, http_modules, http_submodules, http_names
    )
    if merge:
        if is_sess:
            sessions.add(name)
    elif is_sess:
        sessions.add(name)
    else:
        sessions.discard(name)


def _bind_iter_target(
    target: ast.AST,
    iter_node: ast.AST,
    env: ConstEnv,
    sessions: set[str],
    *,
    iter_env: Mapping[str, frozenset[str]] | None = None,
    merge: bool = False,
) -> None:
    """Bind comprehension or ``for``-loop *target* when *iter_node* is a literal collection of constants."""
    src_env = iter_env if iter_env is not None else env
    if isinstance(iter_node, (ast.Tuple, ast.List, ast.Set)) and not any(
        isinstance(e, ast.Starred) for e in iter_node.elts
    ):
        if isinstance(target, ast.Name):
            vals: set[str] = set()
            for elt in iter_node.elts:
                vals.update(_const_strs(elt, src_env))
            if merge:
                vals.update(env.get(target.id, frozenset()))
            if vals and len(vals) <= _MAX_CONST_COMBINATIONS:
                env[target.id] = frozenset(vals)
            elif not merge:
                env.pop(target.id, None)
            sessions.discard(target.id)
            return
        if isinstance(target, (ast.Tuple, ast.List)) and not any(isinstance(t, ast.Starred) for t in target.elts):
            col_vals: list[set[str]] = [set() for _ in target.elts]
            matched = False
            for elt in iter_node.elts:
                if (
                    isinstance(elt, (ast.Tuple, ast.List))
                    and len(elt.elts) == len(target.elts)
                    and not any(isinstance(se, ast.Starred) for se in elt.elts)
                ):
                    matched = True
                    for idx, sub_elt in enumerate(elt.elts):
                        col_vals[idx].update(_const_strs(sub_elt, src_env))
            for idx, sub_t in enumerate(target.elts):
                if isinstance(sub_t, ast.Name):
                    comb = col_vals[idx] | (set(env.get(sub_t.id, frozenset())) if merge else set())
                    if matched and comb and len(comb) <= _MAX_CONST_COMBINATIONS:
                        env[sub_t.id] = frozenset(comb)
                    elif not merge:
                        env.pop(sub_t.id, None)
                    sessions.discard(sub_t.id)
                else:
                    for n in ast.walk(sub_t):
                        if isinstance(n, ast.Name):
                            if not merge:
                                env.pop(n.id, None)
                            sessions.discard(n.id)
            return
    for n in ast.walk(target):
        if isinstance(n, ast.Name):
            if not merge:
                env.pop(n.id, None)
            sessions.discard(n.id)


def _pattern_is_irrefutable(pat: ast.pattern) -> bool:
    if isinstance(pat, ast.MatchAs):
        return pat.pattern is None or _pattern_is_irrefutable(pat.pattern)
    if isinstance(pat, ast.MatchOr):
        return any(_pattern_is_irrefutable(p) for p in pat.patterns)
    return False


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
    http_submodules: set[str] = set()
    http_names: dict[str, str] = {}
    for n in all_nodes:
        if isinstance(n, ast.Import):
            for alias in n.names:
                parts = alias.name.split(".")
                if parts[0] in _HTTP_LIBS:
                    if len(parts) == 2 and parts[1] in _HTTP_SUBMODULES and alias.asname:
                        http_submodules.add(alias.asname)
                    elif len(parts) == 1:
                        http_modules.add(alias.asname or parts[0])
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and (n.module or "").split(".", 1)[0] in _HTTP_LIBS:
            mod_parts = (n.module or "").split(".")
            for alias in n.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                if len(mod_parts) == 1 and alias.name in _HTTP_SUBMODULES:
                    http_submodules.add(bound)
                else:
                    http_names[bound] = alias.name

    shared_sessions: set[str] = set()
    for n in all_nodes:
        if isinstance(n, ast.Assign) and _is_session_ctor(n.value, http_modules, http_submodules, http_names):
            for t in n.targets:
                if isinstance(t, ast.Attribute):
                    shared_sessions.add(ast.unparse(t))
        elif isinstance(n, ast.AnnAssign) and _is_session_ctor(n.value, http_modules, http_submodules, http_names):
            if isinstance(n.target, ast.Attribute):
                shared_sessions.add(ast.unparse(n.target))
        elif (
            isinstance(n, ast.withitem)
            and isinstance(n.optional_vars, ast.Attribute)
            and _is_session_ctor(n.context_expr, http_modules, http_submodules, http_names)
        ):
            shared_sessions.add(ast.unparse(n.optional_vars))

    hits: list[int] = []

    def bind_param_defaults(
        fn: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
        def_env: ConstEnv,
        def_sessions: set[str],
        target_env: ConstEnv,
        target_sessions: set[str],
    ) -> None:
        pos_args = [*fn.args.posonlyargs, *fn.args.args]
        if fn.args.defaults:
            for arg, default in zip(pos_args[-len(fn.args.defaults):], fn.args.defaults, strict=True):
                consts = _const_strs(default, def_env)
                if consts:
                    target_env[arg.arg] = consts
                if _is_session_expr(
                    default, def_sessions, shared_sessions, http_modules, http_submodules, http_names
                ):
                    target_sessions.add(arg.arg)
        for arg, default in zip(fn.args.kwonlyargs, fn.args.kw_defaults, strict=True):
            if default is None:
                continue
            consts = _const_strs(default, def_env)
            if consts:
                target_env[arg.arg] = consts
            if _is_session_expr(
                default, def_sessions, shared_sessions, http_modules, http_submodules, http_names
            ):
                target_sessions.add(arg.arg)

    def check_expr(
        node: ast.AST | None,
        env: ConstEnv,
        sessions: set[str],
        lexical_env: ConstEnv,
        lexical_sessions: set[str],
        *,
        walrus_target: tuple[ConstEnv, set[str]] | None = None,
    ) -> None:
        if node is None:
            return
        if isinstance(node, ast.Lambda):
            for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
                check_expr(default, env, sessions, lexical_env, lexical_sessions, walrus_target=walrus_target)
            lam_env = dict(lexical_env)
            lam_sessions = set(lexical_sessions)
            for p in _param_names(node):
                lam_env.pop(p, None)
                lam_sessions.discard(p)
            bind_param_defaults(node, env, sessions, lam_env, lam_sessions)
            check_expr(node.body, lam_env, lam_sessions, lam_env, lam_sessions)
            return
        if isinstance(node, ast.NamedExpr):
            check_expr(node.value, env, sessions, lexical_env, lexical_sessions, walrus_target=walrus_target)
            _bind_target(
                node.target, node.value, env, sessions, shared_sessions, http_modules, http_submodules, http_names
            )
            if walrus_target is not None:
                _bind_target(
                    node.target,
                    node.value,
                    walrus_target[0],
                    walrus_target[1],
                    shared_sessions,
                    http_modules,
                    http_submodules,
                    http_names,
                )
            return
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=True):
                if k is not None:
                    check_expr(k, env, sessions, lexical_env, lexical_sessions, walrus_target=walrus_target)
                    if _is_credential(k, env):
                        hits.append(k.lineno)
                check_expr(v, env, sessions, lexical_env, lexical_sessions, walrus_target=walrus_target)
            return
        if isinstance(node, _COMPREHENSIONS):
            comp_env = dict(lexical_env)
            comp_sessions = set(lexical_sessions)
            outer_walrus = walrus_target if walrus_target is not None else (env, sessions)
            for idx, gen in enumerate(node.generators):
                if idx == 0:
                    check_expr(gen.iter, env, sessions, lexical_env, lexical_sessions, walrus_target=walrus_target)
                    _bind_iter_target(gen.target, gen.iter, comp_env, comp_sessions, iter_env=env)
                else:
                    check_expr(
                        gen.iter, comp_env, comp_sessions, comp_env, comp_sessions, walrus_target=outer_walrus
                    )
                    _bind_iter_target(gen.target, gen.iter, comp_env, comp_sessions, iter_env=comp_env)
                for cond in gen.ifs:
                    check_expr(cond, comp_env, comp_sessions, comp_env, comp_sessions, walrus_target=outer_walrus)
            if isinstance(node, ast.DictComp):
                check_expr(node.key, comp_env, comp_sessions, comp_env, comp_sessions, walrus_target=outer_walrus)
                if _is_credential(node.key, comp_env):
                    hits.append(node.key.lineno)
                check_expr(node.value, comp_env, comp_sessions, comp_env, comp_sessions, walrus_target=outer_walrus)
            else:
                check_expr(node.elt, comp_env, comp_sessions, comp_env, comp_sessions, walrus_target=outer_walrus)
            return
        if isinstance(node, ast.Call):
            for child in ast.iter_child_nodes(node):
                check_expr(child, env, sessions, lexical_env, lexical_sessions, walrus_target=walrus_target)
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
            if _is_http_auth_target(
                node.func, sessions, shared_sessions, http_modules, http_submodules, http_names
            ):
                for kw in node.keywords:
                    if kw.arg == "auth" and not _is_none_const(kw.value):
                        hits.append(kw.lineno)
            return
        for child in ast.iter_child_nodes(node):
            check_expr(child, env, sessions, lexical_env, lexical_sessions, walrus_target=walrus_target)

    def scan_func(
        fn: ast.FunctionDef | ast.AsyncFunctionDef,
        def_env: ConstEnv,
        def_sessions: set[str],
        lexical_env: ConstEnv,
        lexical_sessions: set[str],
    ) -> None:
        for dec in fn.decorator_list:
            check_expr(dec, def_env, def_sessions, lexical_env, lexical_sessions)
        for default in (*fn.args.defaults, *(d for d in fn.args.kw_defaults if d is not None)):
            check_expr(default, def_env, def_sessions, lexical_env, lexical_sessions)
        fn_env = dict(lexical_env)
        fn_sessions = set(lexical_sessions)
        for p in _param_names(fn):
            fn_env.pop(p, None)
            fn_sessions.discard(p)
        bind_param_defaults(fn, def_env, def_sessions, fn_env, fn_sessions)
        scan_block(fn.body, fn_env, fn_sessions, fn_env, fn_sessions)

    def apply_store_target(
        target: ast.AST,
        value: ast.AST | None,
        lineno: int,
        env: ConstEnv,
        sessions: set[str],
        lexical_env: ConstEnv,
        lexical_sessions: set[str],
    ) -> bool:
        if isinstance(target, ast.Starred):
            return apply_store_target(target.value, None, lineno, env, sessions, lexical_env, lexical_sessions)
        if isinstance(target, (ast.Tuple, ast.List)):
            elts = (
                value.elts
                if isinstance(value, (ast.Tuple, ast.List))
                and len(value.elts) == len(target.elts)
                and not any(isinstance(e, ast.Starred) for e in (*target.elts, *value.elts))
                else None
            )
            wrote_auth = False
            for idx, sub_t in enumerate(target.elts):
                if apply_store_target(
                    sub_t,
                    elts[idx] if elts is not None else None,
                    lineno,
                    env,
                    sessions,
                    lexical_env,
                    lexical_sessions,
                ):
                    wrote_auth = True
            return wrote_auth
        if isinstance(target, ast.Subscript):
            check_expr(target.value, env, sessions, lexical_env, lexical_sessions)
            check_expr(target.slice, env, sessions, lexical_env, lexical_sessions)
            if _is_credential(target.slice, env):
                hits.append(lineno)
            return False
        if isinstance(target, ast.Attribute):
            check_expr(target.value, env, sessions, lexical_env, lexical_sessions)
            return bool(
                target.attr == "auth"
                and value is not None
                and not _is_none_const(value)
                and _is_session_expr(
                    target.value, sessions, shared_sessions, http_modules, http_submodules, http_names
                )
            )
        _bind_target(
            target, value, env, sessions, shared_sessions, http_modules, http_submodules, http_names
        )
        return False

    def check_pattern(
        pat: ast.pattern,
        env: ConstEnv,
        sessions: set[str],
        lexical_env: ConstEnv,
        lexical_sessions: set[str],
    ) -> None:
        for sub in ast.walk(pat):
            if isinstance(sub, ast.MatchValue):
                check_expr(sub.value, env, sessions, lexical_env, lexical_sessions)
            elif isinstance(sub, ast.MatchMapping):
                for k in sub.keys:
                    check_expr(k, env, sessions, lexical_env, lexical_sessions)
                if sub.rest:
                    env.pop(sub.rest, None)
                    sessions.discard(sub.rest)
            elif isinstance(sub, (ast.MatchAs, ast.MatchStar)) and sub.name:
                env.pop(sub.name, None)
                sessions.discard(sub.name)

    def scan_stmt(
        stmt: ast.stmt,
        env: ConstEnv,
        sessions: set[str],
        lexical_env: ConstEnv,
        lexical_sessions: set[str],
    ) -> None:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name.split(".", 1)[0]
                env.pop(bound, None)
                sessions.discard(bound)
            return
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scan_func(stmt, env, sessions, lexical_env, lexical_sessions)
            env.pop(stmt.name, None)
            sessions.discard(stmt.name)
            return
        if isinstance(stmt, ast.ClassDef):
            for dec in stmt.decorator_list:
                check_expr(dec, env, sessions, lexical_env, lexical_sessions)
            for base in stmt.bases:
                check_expr(base, env, sessions, lexical_env, lexical_sessions)
            for kw in stmt.keywords:
                check_expr(kw.value, env, sessions, lexical_env, lexical_sessions)
            cls_env = dict(lexical_env)
            cls_sessions = set(lexical_sessions)
            scan_block(stmt.body, cls_env, cls_sessions, lexical_env, lexical_sessions)
            env.pop(stmt.name, None)
            sessions.discard(stmt.name)
            return
        if isinstance(stmt, ast.Assign):
            check_expr(stmt.value, env, sessions, lexical_env, lexical_sessions)
            auth_written = False
            for t in stmt.targets:
                if apply_store_target(t, stmt.value, stmt.lineno, env, sessions, lexical_env, lexical_sessions):
                    auth_written = True
            if auth_written:
                hits.append(stmt.lineno)
            return
        if isinstance(stmt, ast.AnnAssign):
            check_expr(stmt.annotation, env, sessions, lexical_env, lexical_sessions)
            check_expr(stmt.value, env, sessions, lexical_env, lexical_sessions)
            if (
                stmt.value is not None or isinstance(stmt.target, ast.Subscript)
            ) and apply_store_target(
                stmt.target, stmt.value, stmt.lineno, env, sessions, lexical_env, lexical_sessions
            ):
                hits.append(stmt.lineno)
            return
        if isinstance(stmt, ast.AugAssign):
            check_expr(stmt.value, env, sessions, lexical_env, lexical_sessions)
            t = stmt.target
            if isinstance(t, ast.Subscript):
                check_expr(t.value, env, sessions, lexical_env, lexical_sessions)
                check_expr(t.slice, env, sessions, lexical_env, lexical_sessions)
                if _is_credential(t.slice, env):
                    hits.append(stmt.lineno)
            elif isinstance(t, ast.Attribute):
                check_expr(t.value, env, sessions, lexical_env, lexical_sessions)
                if (
                    t.attr == "auth"
                    and not _is_none_const(stmt.value)
                    and _is_session_expr(
                        t.value, sessions, shared_sessions, http_modules, http_submodules, http_names
                    )
                ):
                    hits.append(stmt.lineno)
            elif isinstance(t, ast.Name):
                sessions.discard(t.id)
                if isinstance(stmt.op, ast.Add) and t.id in env:
                    rhs = _const_strs(stmt.value, env)
                    if rhs and len(env[t.id]) * len(rhs) <= _MAX_CONST_COMBINATIONS:
                        env[t.id] = frozenset(lhs + r for lhs in env[t.id] for r in rhs)
                    else:
                        env.pop(t.id, None)
                else:
                    env.pop(t.id, None)
            return
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                check_expr(item.context_expr, env, sessions, lexical_env, lexical_sessions)
                if item.optional_vars is not None:
                    apply_store_target(
                        item.optional_vars,
                        item.context_expr,
                        stmt.lineno,
                        env,
                        sessions,
                        lexical_env,
                        lexical_sessions,
                    )
            scan_block(stmt.body, env, sessions, lexical_env, lexical_sessions)
            return
        if isinstance(stmt, ast.If):
            check_expr(stmt.test, env, sessions, lexical_env, lexical_sessions)
            body_env, body_sess = dict(env), set(sessions)
            else_env, else_sess = dict(env), set(sessions)
            scan_block(
                stmt.body,
                body_env,
                body_sess,
                body_env if lexical_env is env else lexical_env,
                body_sess if lexical_sessions is sessions else lexical_sessions,
            )
            scan_block(
                stmt.orelse,
                else_env,
                else_sess,
                else_env if lexical_env is env else lexical_env,
                else_sess if lexical_sessions is sessions else lexical_sessions,
            )
            merged_if = _merge_envs(body_env, else_env)
            env.clear()
            env.update(merged_if)
            sessions.clear()
            sessions.update(body_sess | else_sess)
            return
        if isinstance(stmt, ast.Match):
            check_expr(stmt.subject, env, sessions, lexical_env, lexical_sessions)
            pre_match, pre_sess = dict(env), set(sessions)
            case_envs: list[ConstEnv] = []
            case_sess: set[str] = set()
            exhaustive = False
            for case in stmt.cases:
                c_env, c_sess = dict(pre_match), set(pre_sess)
                c_lex_env = c_env if lexical_env is env else lexical_env
                c_lex_sess = c_sess if lexical_sessions is sessions else lexical_sessions
                check_pattern(case.pattern, c_env, c_sess, c_lex_env, c_lex_sess)
                if case.guard is not None:
                    check_expr(case.guard, c_env, c_sess, c_lex_env, c_lex_sess)
                elif _pattern_is_irrefutable(case.pattern):
                    exhaustive = True
                scan_block(case.body, c_env, c_sess, c_lex_env, c_lex_sess)
                case_envs.append(c_env)
                case_sess |= c_sess
            if not exhaustive:
                case_envs.append(pre_match)
                case_sess |= pre_sess
            merged_match = _merge_envs(*case_envs)
            env.clear()
            env.update(merged_match)
            sessions.clear()
            sessions.update(case_sess)
            return
        if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                check_expr(stmt.iter, env, sessions, lexical_env, lexical_sessions)
                pre_env, pre_sess = dict(env), set(sessions)
                loop_env, loop_sess = dict(pre_env), set(pre_sess)
                _bind_iter_target(stmt.target, stmt.iter, loop_env, loop_sess, iter_env=pre_env, merge=False)
            else:
                pre_env, pre_sess = dict(env), set(sessions)
                loop_env, loop_sess = dict(pre_env), set(pre_sess)
                check_expr(
                    stmt.test,
                    loop_env,
                    loop_sess,
                    loop_env if lexical_env is env else lexical_env,
                    loop_sess if lexical_sessions is sessions else lexical_sessions,
                )
            loop_lex_env = loop_env if lexical_env is env else lexical_env
            loop_lex_sess = loop_sess if lexical_sessions is sessions else lexical_sessions
            scan_block(stmt.body, loop_env, loop_sess, loop_lex_env, loop_lex_sess)
            after_loop_env = _merge_envs(pre_env, loop_env)
            after_loop_sess = pre_sess | loop_sess
            if stmt.orelse:
                scan_block(
                    stmt.orelse,
                    after_loop_env,
                    after_loop_sess,
                    after_loop_env if lexical_env is env else lexical_env,
                    after_loop_sess if lexical_sessions is sessions else lexical_sessions,
                )
            env.clear()
            env.update(after_loop_env)
            sessions.clear()
            sessions.update(after_loop_sess)
            return
        if isinstance(stmt, (ast.Try, ast.TryStar)):
            pre_try, pre_sess = dict(env), set(sessions)
            try_env, try_sess = dict(pre_try), set(pre_sess)
            scan_block(
                stmt.body,
                try_env,
                try_sess,
                try_env if lexical_env is env else lexical_env,
                try_sess if lexical_sessions is sessions else lexical_sessions,
            )
            handler_base_env = _merge_envs(pre_try, try_env)
            handler_base_sess = pre_sess | try_sess
            h_envs: list[ConstEnv] = []
            h_sess_all: set[str] = set()
            for h in stmt.handlers:
                h_env, h_sess = dict(handler_base_env), set(handler_base_sess)
                h_lex_env = h_env if lexical_env is env else lexical_env
                h_lex_sess = h_sess if lexical_sessions is sessions else lexical_sessions
                check_expr(h.type, h_env, h_sess, h_lex_env, h_lex_sess)
                if h.name:
                    h_env.pop(h.name, None)
                    h_sess.discard(h.name)
                scan_block(h.body, h_env, h_sess, h_lex_env, h_lex_sess)
                h_envs.append(h_env)
                h_sess_all |= h_sess
            else_env, else_sess = dict(try_env), set(try_sess)
            if stmt.orelse:
                scan_block(
                    stmt.orelse,
                    else_env,
                    else_sess,
                    else_env if lexical_env is env else lexical_env,
                    else_sess if lexical_sessions is sessions else lexical_sessions,
                )
            after_env = _merge_envs(*( [pre_try] if stmt.finalbody else [] ), else_env, *h_envs)
            after_sess = (pre_sess if stmt.finalbody else set()) | else_sess | h_sess_all
            if stmt.finalbody:
                scan_block(
                    stmt.finalbody,
                    after_env,
                    after_sess,
                    after_env if lexical_env is env else lexical_env,
                    after_sess if lexical_sessions is sessions else lexical_sessions,
                )
            env.clear()
            env.update(after_env)
            sessions.clear()
            sessions.update(after_sess)
            return
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.stmt):
                scan_stmt(child, env, sessions, lexical_env, lexical_sessions)
            else:
                check_expr(child, env, sessions, lexical_env, lexical_sessions)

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


def test_ast_scope_and_control_flow_cases(tmp_path: Path) -> None:
    def check(code: str) -> list[int]:
        p = tmp_path / "probe.py"
        p.write_text(textwrap.dedent(code), encoding="utf-8")
        return findings(p)

    # 1. match/case blocks catch literal, bound, and session .auth writes, and propagate bindings out
    assert check("""
        import requests
        def f(kind: str, headers: dict[str, str], token: str) -> None:
            match kind:
                case "a":
                    headers["X-API-Token"] = token
                    hdr = "Authorization"
                case _:
                    with requests.Session() as s:
                        s.auth = ("u", token)
                    hdr = "Accept"
            headers[hdr] = token
    """) == [6, 10, 12]

    # 2. Tuple unpacking, AugAssign concatenation, and AugAssign subscript writes
    assert check("""
        import requests
        def f(headers: dict[str, str], token: str) -> None:
            s = requests.session()
            headers["Authorization"], s.auth = f"Bearer {token}", ("u", token)
            hdr = "Author"
            hdr += "ization"
            headers[hdr] += token
    """) == [5, 5, 8]

    # 3. Nested function closure inheritance + parameter shadowing + ClassDef lambda/body vs default-arg scoping
    assert check("""
        import requests
        MODULE_HDR = "Authorization"
        def outer_shadow(MODULE_HDR: str, url: str, token: str) -> None:
            def inner() -> None:
                requests.get(url, headers={MODULE_HDR: token}, timeout=5)
            inner()
        class C:
            CLS_HDR = "Authorization"
            lam = lambda self, url, tok: requests.get(url, headers={CLS_HDR: tok}, timeout=5)
            def m_body(self, url: str, tok: str) -> None:
                requests.get(url, headers={CLS_HDR: tok}, timeout=5)
    """) == []

    assert check("""
        import requests
        class C:
            CLS_HDR = "Authorization"
            def m_default(self, url: str, tok: str, h: str = CLS_HDR, *, s: requests.Session = requests.Session()) -> None:
                requests.get(url, headers={h: tok}, timeout=5)
                s.post(url, auth=("u", tok), timeout=5)
    """) == [6, 7]

    assert check("""
        from requests import sessions
        def outer(url: str, token: str) -> None:
            hdr = "X-API-Key"
            sess = sessions.Session()
            alias = sess
            def inner() -> None:
                alias.get(url, auth=("u", token), timeout=5)
                alias.headers[hdr] = token
            inner()
    """) == [8, 9]

    # 4. try / except-as / else / finally flow propagation
    assert check("""
        import requests
        def f(url: str, headers: dict[str, str], token: str) -> None:
            hdr = "Authorization"
            try:
                s = requests.Session()
                k = "Cookie"
            except RuntimeError as hdr:
                headers[hdr] = "not-a-header"
                k = "Accept"
            else:
                headers[k] = f"sid={token}"
            finally:
                s.get(url, auth=("u", token), timeout=5)
    """) == [12, 14]

    # 5. For-loop & ListComp/SetComp/GeneratorExp target shadowing vs literal constant iteration + walrus session
    assert check("""
        import requests
        def f(url: str, headers: dict[str, str], pairs: list[tuple[str, str]], token: str) -> None:
            k = "Authorization"
            for k, v in pairs:
                headers[k] = v
            _ = [{k: v} for k, v in pairs]
            _ = [requests.get(url, headers={h: token}, timeout=5) for h in ("X-API-Token",)]
            (s := requests.Session()).post(url, auth=("u", token), timeout=5)
            _ = s
    """) == [8, 9]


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
