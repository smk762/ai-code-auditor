"""How a repro test reaches the code it proves, recorded beside a repro resolution and read by nothing that decides (#696).

A repro test can call the cited function with an input no caller sends: it proves a defect in the function, not a
bug anyone can hit. #696 asked for the repro's way in to be recorded. Two things are kept on the evidence (``reach``):

- ``claim``: the agent's own statement of where the failing input comes from (``validate_patch``'s ``way_in``), and
  the code that lets it through. Free text from the agent, unchecked.
- ``test``: the test's shape, read statically from the patched tree. ``entry`` goes through a client, a CLI runner
  or ``main``; ``seam`` feeds its input by faking or patching an outside producer (a URL opener, a subprocess, the
  environment, a ``Fake*`` client); ``function`` calls code directly; ``unknown`` is anything not read (not Python,
  not found, not parsed). A resolution takes the strongest of its repro tests' shapes (entry > seam > function).

**Record only.** On #634's labelled sample (2026-12-17, #696 comment) the shape barely separated reachable from
latent: 50% of "function" packs were latent or false against a 45% base rate, and a fake producer (``seam``) can
invent an input the real one never sends. So no status, evidence kind, gate, trust metric, retention set or merge
decision reads ``reach``; it is there for a person's labelling and a later, better check.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

SHAPES = ("entry", "seam", "function", "unknown")  # strongest first
MAX_CLAIM_CHARS = 1000
MAX_TESTS = 20       # repro tests read per resolution
MAX_FILE_BYTES = 512_000
_FOLLOW = 12         # helper functions and fixtures followed from one test

_ENTRY_CALLS = re.compile(r"^(TestClient|AsyncClient|CliRunner|create_app|make_app|build_app|ASGITransport|"
                          r"WSGITransport)$")
_CLIENTISH = re.compile(r"(^|_)(client|api|app|server|runner|cli)$", re.IGNORECASE)
_HTTP_VERBS = frozenset({"get", "post", "put", "patch", "delete", "head", "options", "request", "invoke",
                         "websocket_connect", "stream"})
_IO_SEAM = re.compile(r"(urlopen|opener|requests|httpx|session|subprocess|Popen|check_output|check_call|socket|"
                      r"create_connection|getaddrinfo|environ|getenv|argv|stdin|fetch|download|transport|connection|"
                      r"client|boto|redis|psycopg|sqlite)", re.IGNORECASE)
_PATCHERS = frozenset({"setattr", "patch", "object"})


def _test_shape(fn: ast.FunctionDef | ast.AsyncFunctionDef, mod: ast.Module) -> str:
    """entry, seam or function for one test function, following its module's helpers and fixtures."""
    helpers = {n.name: n for n in mod.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    fixtures = {k: v for k, v in helpers.items() if any("fixture" in ast.unparse(d) for d in v.decorator_list)}
    params = {a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)}
    nodes: list[ast.AST] = [fn, *(fixtures[p] for p in sorted(params) if p in fixtures)]
    seen = {fn.name}
    i = 0
    while i < len(nodes) and len(nodes) <= _FOLLOW:
        for c in ast.walk(nodes[i]):
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id in helpers \
                    and c.func.id not in seen:
                seen.add(c.func.id)
                nodes.append(helpers[c.func.id])
        i += 1
    seam = False
    for node in nodes:
        for c in ast.walk(node):
            if not isinstance(c, ast.Call):
                continue
            name = ast.unparse(c.func)
            last = name.rsplit(".", 1)[-1]
            if _ENTRY_CALLS.match(last) or last == "main":
                return "entry"
            if isinstance(c.func, ast.Attribute) and last in _HTTP_VERBS and \
                    _CLIENTISH.search(ast.unparse(c.func.value).rsplit(".", 1)[-1]):
                return "entry"
            if last in {"run", "check_output", "Popen"} and "sys.executable" in ast.unparse(c):
                return "entry"
            if (last in _PATCHERS or last == "setenv") and (
                    last == "setenv" or _IO_SEAM.search(" ".join(ast.unparse(a) for a in c.args[:3]))) or last.lstrip("_").startswith(("Fake", "Stub")):
                seam = True
    return "seam" if seam else "function"


def _function(source: str, name: str) -> tuple[ast.Module, ast.FunctionDef | ast.AsyncFunctionDef] | None:
    try:
        mod = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return None
    for n in ast.walk(mod):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name:
            return mod, n
    return None


def shapes_of(tree: Path, test_ids: list[str]) -> dict[str, str]:
    """Each repro test id's shape, read from *tree* (the patched tree). Paths come from an untrusted patch: one
    outside *tree* is ``unknown``, never read."""
    root = tree.resolve()
    out: dict[str, str] = {}
    sources: dict[str, str | None] = {}
    for tid in test_ids[:MAX_TESTS]:
        path, _, rest = tid.partition("::")
        name = rest.rsplit("::", 1)[-1].split("[", 1)[0]
        if not path.endswith(".py") or not name or Path(path).is_absolute() or ".." in Path(path).parts:
            out[tid] = "unknown"
            continue
        if path not in sources:
            try:
                p = (tree / path).resolve()
                ok = p.is_relative_to(root) and p.is_file() and p.stat().st_size <= MAX_FILE_BYTES
                sources[path] = p.read_text(encoding="utf-8", errors="replace") if ok else None
            except (OSError, RuntimeError, ValueError):
                sources[path] = None
        src = sources[path]
        found = _function(src, name) if src is not None else None
        out[tid] = _test_shape(found[1], found[0]) if found else "unknown"
    return out


def record(tree: Path, repro_ids: list[str], claim: str) -> dict[str, Any]:
    """The ``reach`` kept on a repro resolution: the strongest test shape, each test's, and the agent's claim."""
    shapes = shapes_of(tree, sorted(repro_ids))
    test = next((s for s in SHAPES if s in shapes.values()), "unknown")
    return {"test": test, "tests": shapes, "claim": claim.strip()[:MAX_CLAIM_CHARS]}
