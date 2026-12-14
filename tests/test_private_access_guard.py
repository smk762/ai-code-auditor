"""Tests reach first-party code through its public surface; private access only shrinks.

A test that imports, calls or patches a ``_private`` name breaks when that code is refactored even though nothing a
user, route or CLI sees changed, and it proves less than a test through the entry point would. This check counts
every private access under ``tests/`` (conftest and helpers too, fixtures aside), by file and symbol, and fails when
a count rises above ``tests/private_access_baseline.json`` (the state when the check landed) or a baselined use is
gone without the baseline coming down with it, so the baseline only shrinks.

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

``SEAMS`` are the exception: private functions that run an outside program, git, the network or a paid model.
Patching one is how a test fakes the outside world, so a patch of a seam doesn't count (calling one directly still
does). Each entry says what it stands in for; an entry that is gone, public or no longer patched fails.

When this fails on a new test: reach the code through a route (``TestClient``), the CLI, a public function or a
config env var (``AI_AUDIT_OUTPUT_DIR`` rather than patching ``audit_api._output_dir``). Renaming a private
function public only to pass this check is not a fix. When it fails because you removed private access, lower the
baseline with ``python -m tests.test_private_access_guard --lower``; that command never raises a count or adds one.
Renaming or splitting a test file is the one hand edit: move its entries to the new name in the JSON, so no symbol's
total across files rises.
"""
from __future__ import annotations

import ast
import json
import sys
import tomllib
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TESTS = REPO / "tests"
BASELINE = TESTS / "private_access_baseline.json"
FIXTURES = TESTS / "fixtures" / "private_access_guard"

# Private functions a test may patch: each runs something outside the process. Only remove an entry, or add one
# that wraps an outside program, git, the network or a model call, saying which.
SEAMS: dict[str, str] = {
    "auditor.validator._run_project_tests": "runs the project's test suite in a subprocess",
    "auditor.validator._exec": "runs a validator command in a subprocess",
    "auditor.validator._find_python_runner": "probes interpreters in a subprocess",
    "auditor.pack_loop._run_group": "runs an agent session's process group",
    "auditor.pack_loop._git": "git",
    "auditor.static_tools._run_tool": "runs a scanner binary",
    "auditor.static_tools._run_semgrep": "semgrep, through _run_tool",
    "auditor.static_tools._run_bandit": "bandit, through _run_tool",
    "auditor.validate_node._run": "runs node tooling in a subprocess",
    "auditor.validate_node._syntax_check": "node --check, through _run",
    "auditor.validate_base._git": "git",
    "auditor.git_ops._git": "git",
    "auditor.merge_hook._git_rev": "git",
    "auditor.merge_hook._is_ancestor": "git",
    "auditor.stranded._dirty": "git status in a subprocess",
    "auditor.introduced_labels._git": "git",
    "auditor.repo_resolver._run_git": "git",
    "auditor.repo_resolver._clone_with_branch_fallback": "git clone over the network",
    "auditor.test_env_readiness._in_api_image": "docker",
    "auditor.evidence._vitest": "runs vitest",
    "auditor.evidence._pytest": "runs pytest in a subprocess",
    "auditor.suite_rules._run": "runs a suite rule's command in a subprocess",
    "conductor.draft_pr._gh_available": "the gh CLI",
    "conductor.draft_pr._git_out": "git",
    "conductor.scanners._run_in_group": "runs a scanner's process group",
    "conductor.mirrors._git": "git",
    "conductor.llm._requests_completion": "an HTTP model call",
    "conductor.webhook._post": "an HTTP post",
    "patterns.extraction_candidate_builder._count_git_changes": "git",
    "patterns.extraction_candidate_builder._git_contributors": "git",
    "wiki.ask._anthropic": "a paid Anthropic call",
}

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
    ours = lambda mod: (mod or "").split(".")[0] in packages  # noqa: E731
    names: dict[str, str] = {}
    found: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and ours(node.module):
            for a in node.names:
                if _private(a.name):
                    found.append(("import", f"{node.module}.{a.name}"))
                else:
                    names[a.asname or a.name] = f"{node.module}.{a.name}"
        elif isinstance(node, ast.Import):
            for a in node.names:
                if ours(a.name):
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
            if sym := _private_prefix(target_node.value, packages):
                found.append(("patch", sym))
            elif fname == "multiple" and ours(target_node.value):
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
    """The accesses that count against the baseline: everything but a patch of a seam."""
    return Counter(sym for kind, sym in accesses(source, packages) if not (kind == "patch" and sym in SEAMS))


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
        "function or a config env var; a patch of an outside-program wrapper belongs in SEAMS with a reason.\n  "
        + "\n  ".join(new))


def test_the_baseline_only_shrinks() -> None:
    now = current()
    stale = [f"{f}: {sym} baseline {n}, now {now.get(f, {}).get(sym, 0)}"
             for f, syms in _baseline().items() for sym, n in syms.items() if now.get(f, {}).get(sym, 0) < n]
    assert not stale, ("Private access went down: lower the baseline with "
                       "`python -m tests.test_private_access_guard --lower`.\n  " + "\n  ".join(stale))


def test_every_seam_exists_and_is_private() -> None:
    import importlib

    for sym, why in SEAMS.items():
        mod, _, name = sym.rpartition(".")
        assert _private(name) and why, sym
        assert callable(getattr(importlib.import_module(mod), name, None)), f"{sym} is gone: drop it from SEAMS"


def test_every_seam_is_still_patched_somewhere() -> None:
    packages = first_party()
    patched = {sym for p in scanned() for kind, sym in accesses(p.read_text(encoding="utf-8"), packages)
               if kind == "patch"}
    unused = sorted(set(SEAMS) - patched)
    assert not unused, f"No test patches these any more: drop them from SEAMS: {unused}"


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
