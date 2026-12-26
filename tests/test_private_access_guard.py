"""Tests reach first-party code through its public surface; private access never grows.

A test that imports, calls or patches a ``_private`` name breaks when that code is refactored even though nothing a
user, route or CLI sees changed, and it proves less than a test through the entry point would. This check counts
every private access under ``tests/`` (conftest and helpers too, fixtures aside), by file and symbol, and fails when
a count rises above ``tests/private_access_baseline.json``. The baseline is a ceiling: a change that removes private
access passes as it is (validate_patch runs this on dev plus the patch, so a pack's patch needn't carry a baseline
edit), and ``python -m tests.test_private_access_guard --lower`` tightens it, never raising a count or adding one.

What counts, read from the AST (an aliased import is the same name), for a name in a first-party package (the
``packages.find`` include list in ``pyproject.toml``, plus ``scripts``):

* ``from auditor.x import _y``;
* ``x._y`` where ``x`` names a first-party module or object (``from auditor import x``, ``import auditor.x as x``,
  ``from auditor.x import Cls`` then ``Cls._y``), read, called or assigned, and ``getattr(x, "_y")``;
* a patch: ``monkeypatch.setattr("auditor.x._y", ...)``, ``monkeypatch.setattr(x, "_y", ...)``,
  ``mock.patch("auditor.x._y")``, ``mock.patch.object(x, "_y")``, ``patch.dict``, ``patch.multiple(x, _y=...)``,
  positional or by keyword; a string target counts up to its first private name (``"auditor.x._y.z"`` is
  ``auditor.x._y``).

Dunders don't count, nor do a test file's own private names. ``importlib`` and ``getattr`` with a computed name are
not followed: review catches those.

Seams are the exception: private functions that run an outside program, git, the network or a paid model, found from
the source (:func:`seams`: a function whose own body calls an ``_OUTSIDE_PREFIXES`` name), plus ``EXTRA_SEAMS``,
thin wrappers around one. Patching one is how a test fakes the outside world, so a patch of a seam
doesn't count, nor does reading it in a file that patches it (a spy calling through to the real one). Calling one
directly still counts.

When this fails on a new test: reach the code through a route (``TestClient``), the CLI, a public function or a
config env var (``AI_AUDIT_OUTPUT_DIR`` rather than patching ``audit_api._output_dir``). Renaming a private
function public only to pass this check is not a fix, nor is adding to the baseline or to ``EXTRA_SEAMS`` a function
that runs nothing outside. Renaming or splitting a test file is the one hand edit: move its entries to the new name in
the JSON, so no symbol's total across files rises.
"""
from __future__ import annotations

import ast
import functools
import json
import sys
import tomllib
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TESTS = REPO / "tests"
BASELINE = TESTS / "private_access_baseline.json"
FIXTURES = TESTS / "fixtures" / "private_access_guard"

# Thin wrappers the source rule doesn't find (it counts only a direct call: following calls further also exempts
# orchestrators full of logic), each with what it stands in for. Only add a wrapper whose job is the outside call;
# an entry the rule finds, or that is gone, public or no longer patched, fails.
EXTRA_SEAMS: dict[str, str] = {
    "auditor.validator._run_project_tests": "runs the project's test suite, through _exec",
    "auditor.validator._exec": "runs a validator command, through auditor.proc",
    "auditor.static_tools._run_semgrep": "semgrep, through _run_tool",
    "auditor.static_tools._run_bandit": "bandit, through _run_tool",
    "auditor.validate_node._syntax_check": "node --check, through _run",
    "auditor.merge_hook._git_rev": "git rev-parse, through validate_base._verify",
    "auditor.merge_hook._is_ancestor": "git merge-base, through validate_base._git",
    "auditor.evidence._vitest": "runs vitest, through _run",
    "auditor.evidence._pytest": "runs pytest, through _pytest_run",
    "wiki.ask._anthropic": "Anthropic Messages call for the ask box, through auditor.llm_client.anthropic_create",
}

# A private function is a seam when it calls one of these itself.
_OUTSIDE_PREFIXES = ("subprocess.", "requests.", "httpx.", "urllib.request.", "socket.", "anthropic.", "openai.",
                     "litellm.", "google.genai.", "google.generativeai.", "os.system", "os.popen", "os.exec",
                     "os.spawn", "shutil.which")


def _resolve(func: ast.AST, mod: str, cls: str | None, defs: set[str], names: dict[str, str]) -> str | None:
    """The dotted name a call's function resolves to, as far as imports and ``self``/``cls`` say."""
    chain: list[str] = []
    while isinstance(func, ast.Attribute):
        chain.insert(0, func.attr)
        func = func.value
    if not isinstance(func, ast.Name):
        return None
    head = func.id
    if head in {"self", "cls"} and cls and chain:
        return ".".join([mod, cls, *chain])
    if head in names:
        return ".".join([names[head], *chain])
    if head in defs:
        return ".".join([mod, head, *chain])
    return None


@functools.cache
def seams() -> frozenset[str]:
    """Private first-party functions that call an outside program, git, the network or a model themselves: a call
    to an ``_OUTSIDE_PREFIXES`` name in the function's own body (nested functions included)."""
    calls: dict[str, set[str]] = {}
    for top in sorted(first_party()):
        root = REPO / top
        files = [root.with_suffix(".py")] if root.with_suffix(".py").is_file() else sorted(root.rglob("*.py"))
        for path in files:
            if "__pycache__" in path.parts or not path.is_file():
                continue
            rel = path.relative_to(REPO).with_suffix("")
            mod = ".".join(rel.parts[:-1] if rel.name == "__init__" else rel.parts)
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError):
                continue
            names: dict[str, str] = {}
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for a in node.names:
                        names[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
                elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                    for a in node.names:
                        names[a.asname or a.name] = f"{node.module}.{a.name}"
            defs = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
            units: list[tuple[str, str | None, ast.AST]] = []
            for n in tree.body:
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    units.append((f"{mod}.{n.name}", None, n))
                elif isinstance(n, ast.ClassDef):
                    units += [(f"{mod}.{n.name}.{m.name}", n.name, m) for m in n.body
                              if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
            for qual, cls, fn in units:
                calls[qual] = {t for c in ast.walk(fn) if isinstance(c, ast.Call)
                               if (t := _resolve(c.func, mod, cls, defs, names))}
    outside = {q for q, ts in calls.items() if any(t.startswith(_OUTSIDE_PREFIXES) for t in ts)}
    return frozenset(q for q in outside if _private(q.rsplit(".", 1)[1]))


def is_seam(sym: str) -> bool:
    return sym in EXTRA_SEAMS or sym in seams()


_PATCH_CALLS = {"setattr", "delattr", "patch", "object", "dict", "multiple"}


def _is_str(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _private_prefix(dotted: str, packages: set[str]) -> str | None:
    """``auditor.x._y.z`` -> ``auditor.x._y``: the path up to its first private name, for a first-party path."""
    parts = dotted.split(".")
    if parts[0] not in packages:
        return None
    for i, part in enumerate(parts[1:], 1):
        if _private(part):
            return ".".join(parts[: i + 1])
    return None


def first_party() -> set[str]:
    include = tomllib.loads((REPO / "pyproject.toml").read_text())["tool"]["setuptools"]["packages"]["find"]
    return {p.rstrip("*") for p in include["include"]} | {"scripts"}


def _private(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _dotted(node: ast.AST, names: dict[str, str]) -> str | None:
    """``a.b.c`` as the first-party path it names, or None."""
    chain: list[str] = []
    while isinstance(node, ast.Attribute):
        chain.insert(0, node.attr)
        node = node.value
    if isinstance(node, ast.Name) and node.id in names:
        return ".".join([names[node.id], *chain])
    return None


def accesses(source: str, packages: set[str]) -> list[tuple[str, str]]:
    """Every private access in ``source`` as ``(kind, symbol)``; kind is ``import``, ``read`` or ``patch``."""
    tree = ast.parse(source)
    ours = lambda mod: (mod or "").split(".")[0] in packages
    names: dict[str, str] = {}
    found: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and ours(node.module):
            if sym := _private_prefix(node.module, packages):
                found.append(("import", sym))
            for a in node.names:
                if _private(a.name):
                    found.append(("import", f"{node.module}.{a.name}"))
                else:
                    names[a.asname or a.name] = f"{node.module}.{a.name}"
        elif isinstance(node, ast.Import):
            for a in node.names:
                if ours(a.name):
                    if sym := _private_prefix(a.name, packages):
                        found.append(("import", sym))
                    if a.asname:
                        names[a.asname] = a.name
                    else:
                        names[a.name.split(".")[0]] = a.name.split(".")[0]
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        fname = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
        kw = {k.arg: k.value for k in node.keywords if k.arg}
        target_node = node.args[0] if node.args else kw.get("target", kw.get("in_dict"))
        attr_node = node.args[1] if len(node.args) >= 2 else kw.get("attribute", kw.get("name"))
        if target_node is None:
            continue
        if fname in _PATCH_CALLS and _is_str(target_node):
            # A private target and private keywords are separate findings: patch.multiple("pkg._mod", _attr=...)
            # must record both, not only the target prefix.
            if sym := _private_prefix(target_node.value, packages):
                found.append(("patch", sym))
            if fname == "multiple" and ours(target_node.value):
                found += [("patch", f"{target_node.value}.{k}") for k in kw if _private(k)]
            continue
        if (target := _dotted(target_node, names)) is None:
            continue
        if fname == "multiple":
            found += [("patch", f"{target}.{k}") for k in kw if _private(k)]
        elif attr_node is not None and _is_str(attr_node) and _private(attr_node.value):
            if fname in _PATCH_CALLS:
                found.append(("patch", f"{target}.{attr_node.value}"))
            elif fname in {"getattr", "hasattr"}:
                found.append(("read", f"{target}.{attr_node.value}"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and _private(node.attr):
            if (target := _dotted(node.value, names)) is not None:
                found.append(("read", f"{target}.{node.attr}"))
    return found


def counted(source: str, packages: set[str]) -> Counter[str]:
    """The accesses that count against the baseline: everything but a patch of a seam, and a read of a seam the
    same file patches (a spy keeps the real one to call through to)."""
    found = accesses(source, packages)
    patched = {sym for kind, sym in found if kind == "patch" and is_seam(sym)}
    return Counter(sym for kind, sym in found if sym not in patched)


def scanned() -> list[Path]:
    """Every Python file under ``tests/`` (conftest and helpers too, so a fixture can't hide access), but fixtures."""
    return sorted(p for p in TESTS.rglob("*.py")
                  if not {"fixtures", "__pycache__"} & set(p.relative_to(TESTS).parts))


def current() -> dict[str, dict[str, int]]:
    packages = first_party()
    out: dict[str, dict[str, int]] = {}
    for path in scanned():
        if c := counted(path.read_text(encoding="utf-8"), packages):
            out[path.relative_to(TESTS).as_posix()] = dict(sorted(c.items()))
    return out


def _baseline() -> dict[str, dict[str, int]]:
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def test_no_test_adds_private_access() -> None:
    base = _baseline()
    new = [f"{f}: {sym} x{n} (baseline {base.get(f, {}).get(sym, 0)})"
           for f, syms in current().items() for sym, n in syms.items() if n > base.get(f, {}).get(sym, 0)]
    assert not new, (
        "New private access in tests (see this module's docstring): reach it through a route, the CLI, a public "
        "function or a config env var. A patched wrapper of an outside program the source rules miss belongs in "
        "EXTRA_SEAMS with a reason.\n  "
        + "\n  ".join(new))


def test_seams_are_found_from_the_source() -> None:
    found = seams()
    assert {"auditor.fix_loop._git", "auditor.static_tools._run_tool", "auditor.validate_node._run",
            "conductor.webhook._post", "conductor.llm._requests_completion"} <= found
    # pure functions, and orchestrators that reach the outside only through other functions, are not seams
    assert not {"auditor.validator._is_boilerplate", "auditor.audit_api._output_dir", "auditor.evidence._owner_has",
                "auditor.validator._test_python_projects", "auditor.ui_topology._build"} & found
    assert all(_private(q.rsplit(".", 1)[1]) for q in found)


def test_every_extra_seam_is_needed_and_still_patched() -> None:
    import importlib

    packages = first_party()
    patched = {sym for p in scanned() for kind, sym in accesses(p.read_text(encoding="utf-8"), packages)
               if kind == "patch"}
    for sym, why in EXTRA_SEAMS.items():
        mod, _, name = sym.rpartition(".")
        assert _private(name) and why, sym
        assert callable(getattr(importlib.import_module(mod), name, None)), f"{sym} is gone: drop it"
        assert sym not in seams(), f"{sym} is found from the source: drop it from EXTRA_SEAMS"
        assert sym in patched, f"No test patches {sym} any more: drop it from EXTRA_SEAMS"


def test_a_spy_on_a_seam_counts_nothing_and_a_direct_call_still_counts() -> None:
    spy = ("from auditor import fix_loop\n"
           "def test_x(monkeypatch):\n"
           "    real = fix_loop._git\n"
           "    monkeypatch.setattr(fix_loop, '_git', lambda *a, **k: real(*a, **k))\n")
    assert counted(spy, first_party()) == Counter()
    direct = "from auditor import fix_loop\ndef test_x():\n    fix_loop._git('.', 'status')\n"
    assert counted(direct, first_party()) == Counter({"auditor.fix_loop._git": 1})


def test_patch_multiple_with_a_private_string_target_keeps_private_keywords() -> None:
    source = 'from unittest import mock\nmock.patch.multiple("auditor._limits", _ttl=1, public=2)\n'
    assert sorted(accesses(source, first_party())) == [
        ("patch", "auditor._limits"),
        ("patch", "auditor._limits._ttl"),
    ]


def test_private_module_imports() -> None:
    source_from = 'from auditor._internal import helper\n'
    assert accesses(source_from, first_party()) == [("import", "auditor._internal")]

    source_import = 'import auditor._internal\n'
    assert accesses(source_import, first_party()) == [("import", "auditor._internal")]

    source_import_as = 'import auditor._internal as m\n'
    assert accesses(source_import_as, first_party()) == [("import", "auditor._internal")]


def test_the_flagged_fixture_is_caught_in_every_form() -> None:
    found = accesses((FIXTURES / "flagged.py").read_text(encoding="utf-8"), first_party())
    assert sorted(found) == sorted([
        ("import", "auditor.validator._is_boilerplate"),
        ("read", "auditor.audit_api._output_dir"),
        ("read", "auditor.evidence._owner_has"),
        ("read", "auditor.audit_api._cancel_event"),
        ("read", "auditor.config.EcosystemConfig._hidden"),
        ("read", "auditor.netns._SELF"),
        ("patch", "auditor.audit_api._output_dir"),
        ("patch", "auditor.limits._cache"),
        ("patch", "auditor.work._handoff"),
        ("patch", "auditor.validator._run_project_tests"),
        ("patch", "auditor.audit_api._cancel_event"),
        ("patch", "auditor.work._handoff"),
        ("patch", "auditor.work._rate"),
        ("patch", "auditor.limits._defaults"),
        ("patch", "auditor.limits._warned"),
        ("patch", "auditor.limits._ttl"),
    ])
    # The seam patch is found but doesn't count; calling the seam would.
    assert "auditor.validator._run_project_tests" not in counted(
        (FIXTURES / "flagged.py").read_text(encoding="utf-8"), first_party())


def test_the_clean_fixture_has_no_private_access() -> None:
    assert accesses((FIXTURES / "clean.py").read_text(encoding="utf-8"), first_party()) == []


def lower() -> int:
    """Lower each baseline count to today's; never raise one or add one."""
    now, base = current(), _baseline()
    lowered = {f: kept for f, syms in base.items()
               if (kept := {s: min(n, now.get(f, {}).get(s, 0)) for s, n in syms.items()
                            if now.get(f, {}).get(s, 0) > 0})}
    BASELINE.write_text(json.dumps(lowered, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"baseline: {sum(map(sum, (s.values() for s in base.values())))} -> "
          f"{sum(map(sum, (s.values() for s in lowered.values())))} accesses")
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--lower"]:
        sys.exit(lower())
    sys.exit("usage: python -m tests.test_private_access_guard --lower")
