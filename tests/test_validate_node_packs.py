"""Regression tests for auditor/validate_node.py audit packs."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from auditor import validate_node

needs_npm = pytest.mark.skipif(shutil.which("npm") is None or shutil.which("node") is None,
                               reason="node/npm not installed")


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


@needs_npm
def test_file_names_are_never_node_options(tmp_path: Path) -> None:  # 3608ace407
    _write(tmp_path, {"--x.js": "const a = 1;\n"})
    r = validate_node._syntax_check(tmp_path, ["--x.js"], 30)
    assert r.passed, r.raw_output
    _write(tmp_path, {"--y.js": "function ( {\n"})
    r = validate_node._syntax_check(tmp_path, ["--y.js"], 30)
    assert not r.passed and "SyntaxError" in r.raw_output


# The "test" script prints what a shell prints for a missing binary, but only once the check is
# running and only when src/ holds a line with MISSING: the failure comes from the code under test.
_SPAWN = """
import { readdirSync, readFileSync } from "node:fs";
for (const f of readdirSync("src")) {
  if (readFileSync("src/" + f, "utf8").includes("MISSING")) {
    console.log("sh: 1: helper-tool: not found");
    process.exit(127);
  }
}
"""


def _project(root: Path, src: str) -> None:
    pkg = {"name": "web", "version": "1.0.0", "private": True, "scripts": {"test": "node spawn.mjs"}}
    lock = {"name": "web", "version": "1.0.0", "lockfileVersion": 3, "requires": True,
            "packages": {"": {"name": "web", "version": "1.0.0"}}}
    _write(root, {"package.json": json.dumps(pkg), "package-lock.json": json.dumps(lock),
                  "spawn.mjs": _SPAWN, "src/a.ts": src})


@needs_npm
def test_missing_command_from_inside_a_check_is_a_failure(tmp_path: Path) -> None:  # dec6428e3a
    base, patched = tmp_path / "base", tmp_path / "patched"
    _project(base / "web", "export const a = 1;\n")
    _project(patched / "web", "export const a = 'MISSING';\n")
    out = validate_node.validate_node_projects(patched, ["web/src/a.ts"], cache_dir=tmp_path / "node",
                                               base_tree=lambda: base, timeout_s=60)
    assert out.ran, (out.notes, out.unvalidated)
    (_, res), = out.ran
    assert not res.passed, out.notes
    assert "helper-tool" in res.raw_output

    # The same "not found" on the base tree too: an environment gap, not this patch's failure.
    _project(base / "web", "export const a = 'MISSING';\n")
    out = validate_node.validate_node_projects(patched, ["web/src/a.ts"], cache_dir=tmp_path / "node",
                                               base_tree=lambda: base, timeout_s=60)
    (_, res), = out.ran
    assert res.passed and any("fails on the base branch too" in n for n in out.notes), out.notes


def test_env_gap_only_when_the_scripts_own_command_is_missing(tmp_path: Path) -> None:  # dec6428e3a
    _write(tmp_path, {"package.json": json.dumps({"scripts": {"typecheck": "NODE_ENV=x tsc --noEmit",
                                                              "test": "vitest run"}})})
    cause = validate_node._env_gap_is_the_cause
    assert cause(tmp_path, "typecheck", "sh: 1: tsc: not found\n")
    assert cause(tmp_path, "test", "bash: line 1: vitest: command not found\n")
    assert cause(tmp_path, "test", "env: node: No such file or directory\n")
    # GNU env on a UTF-8 locale quotes the missing command with U+2018/U+2019, not ASCII quotes.
    assert cause(tmp_path, "test", "/usr/bin/env: ‘node’: No such file or directory\n")
    assert cause(tmp_path, "test", "env: ‘node’: No such file or directory\n")
    assert not cause(tmp_path, "test", " FAIL src/a.test.ts\nsh: 1: helper-tool: not found\n")
    assert not cause(tmp_path, "test", "Error: Cannot find module 'x'\nsh: 1: tsc: not found\n")
    assert not cause(tmp_path, "test", " FAIL src/a.test.ts\n  spawn failed: env: node: No such file or directory\n")


def test_symlinked_manifest_is_never_followed(tmp_path: Path, monkeypatch) -> None:  # e2c5a85d21
    secret = tmp_path / "host-secret"
    secret.write_text("TOKEN=hunter2\n", encoding="utf-8")
    calls: list = []
    monkeypatch.setattr(validate_node.subprocess, "run", lambda *a, **k: calls.append(a))
    for name in ("package-lock.json", "package.json"):
        root = tmp_path / f"proj-{name}"
        root.mkdir()
        _write(root, {"package.json": "{}", "package-lock.json": "{}"})
        (root / name).unlink()
        (root / name).symlink_to(secret)
        modules, err = validate_node.ensure_node_modules(root, tmp_path / "cache")
        assert modules is None and "symlink" in err
    assert not calls
    assert not any("hunter2" in p.read_text(errors="ignore")
                   for p in (tmp_path / "cache").rglob("*") if p.is_file())


def test_missing_package_json_is_an_error_not_a_crash(tmp_path: Path) -> None:  # 5d028742da
    _write(tmp_path, {"package-lock.json": "{}"})
    modules, err = validate_node.ensure_node_modules(tmp_path, tmp_path / "cache")
    assert modules is None and "package.json" in err


def test_stale_or_dangling_node_modules_link_is_replaced(tmp_path: Path) -> None:  # 08db2afecb
    root = tmp_path / "proj"
    root.mkdir()
    old, new = tmp_path / "old_modules", tmp_path / "new_modules"
    new.mkdir()
    (root / "node_modules").symlink_to(old)  # dangling: an evicted cache entry
    validate_node._link_modules(root, new)
    assert (root / "node_modules").resolve() == new.resolve()
    old.mkdir()
    (root / "node_modules").unlink()
    (root / "node_modules").symlink_to(old)  # live, but another lockfile's deps
    validate_node._link_modules(root, new)
    assert (root / "node_modules").resolve() == new.resolve()
    validate_node._link_modules(root, new)  # already right: kept
    assert (root / "node_modules").resolve() == new.resolve()


def test_drain_after_kill_is_bounded(tmp_path: Path, monkeypatch) -> None:  # 9f8ac222cf
    class Proc:
        pid = 0
        returncode = -9
        stdout = None

        def communicate(self, timeout=None):
            if timeout is None:
                raise AssertionError("unbounded communicate() would hang on an escaped child")
            raise validate_node.subprocess.TimeoutExpired("npm", timeout)

        def wait(self, timeout=None):
            if timeout is None:  # #1146
                raise AssertionError("unbounded wait() would hang on a child the kill didn't end")
            return -9

    monkeypatch.setattr(validate_node.subprocess, "Popen", lambda *a, **k: Proc())
    monkeypatch.setattr(validate_node.os, "killpg", lambda *a: None)
    r = validate_node._run(["npm", "test"], tmp_path, 1)
    assert not r.passed and r.timed_out and "timed out" in r.errors[0]


def test_error_ids_do_not_depend_on_hash_seed(tmp_path: Path) -> None:  # b8b8e513ac
    import os
    import subprocess
    import sys

    (tmp_path / "repo").mkdir()
    code = ("import json, os; from pathlib import Path; from auditor.validate_node import error_ids; "
            "out = str(Path('repo').resolve()) + os.sep + 'src/a.ts: drift found'; "
            "print(json.dumps(sorted(error_ids('wire:check', out, Path('repo')))))")
    env = {**os.environ, "PYTHONPATH": str(Path(validate_node.__file__).resolve().parents[1])}
    for seed in range(8):
        out = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True,
                             env={**env, "PYTHONHASHSEED": str(seed)}, check=True).stdout
        assert json.loads(out) == ["src/a.ts: drift found"], (seed, out)


@pytest.mark.parametrize("pkg", ["[]", '"x"', "null", '{"scripts": "lint"}', '{"scripts": ["lint", "test"]}',
                                 '{"scripts": {"test": null, "lint": 1}}'])
def test_odd_package_json_shapes_mean_no_checks(tmp_path: Path, pkg: str) -> None:  # f4db7f3399
    _write(tmp_path, {"package.json": pkg})
    assert validate_node.project_checks(tmp_path) == []
    assert validate_node._env_gap_is_the_cause(tmp_path, "test", "sh: 1: vitest: not found") is False


def _gap_project(root: Path, test_cmd: str) -> None:
    pkg = {"name": "web", "version": "1.0.0", "private": True, "scripts": {"lint": "node -e 0", "test": test_cmd}}
    lock = {"name": "web", "version": "1.0.0", "lockfileVersion": 3, "requires": True,
            "packages": {"": {"name": "web", "version": "1.0.0"}}}
    _write(root, {"package.json": json.dumps(pkg), "package-lock.json": json.dumps(lock),
                  "src/a.ts": "export const a = 1;\n"})


@needs_npm
def test_a_check_the_patch_makes_unrunnable_is_a_failure(tmp_path: Path) -> None:  # b654cfe5e2
    base, patched = tmp_path / "base", tmp_path / "patched"
    _gap_project(base / "web", "node -e 0")
    _gap_project(patched / "web", "ai-audit-no-such-tool run")  # "sh: 1: ...: not found" only with the patch
    out = validate_node.validate_node_projects(patched, ["web/src/a.ts"], cache_dir=tmp_path / "node",
                                               base_tree=lambda: base, timeout_s=60)
    (_, res), = out.ran
    assert not res.passed, out.notes
    assert "can't start with this patch" in res.raw_output

    # The base can't start it either: an environment gap, skipped as before.
    _gap_project(base / "web", "ai-audit-no-such-tool run")
    out = validate_node.validate_node_projects(patched, ["web/src/a.ts"], cache_dir=tmp_path / "node",
                                               base_tree=lambda: base, timeout_s=60)
    (_, res), = out.ran
    assert res.passed and any("can't run here, skipped" in n for n in out.notes), out.notes


@needs_npm
@pytest.mark.parametrize("base", ["none", "no_project"])
def test_a_check_that_cannot_start_with_no_base_to_compare_is_unvalidated(tmp_path: Path, base: str) -> None:
    # a62b342984: with nothing to compare, the gap may be the patch's own (a renamed command), so it isn't skipped
    patched = tmp_path / "patched"
    _gap_project(patched / "web", "ai-audit-no-such-tool run")
    (tmp_path / "base").mkdir()
    base_tree = None if base == "none" else (lambda: tmp_path / "base")
    out = validate_node.validate_node_projects(patched, ["web/src/a.ts"], cache_dir=tmp_path / "node",
                                               base_tree=base_tree, timeout_s=60)
    assert any("test can't start here" in u for u in out.unvalidated), (out.unvalidated, out.notes)
    assert not any("can't run here, skipped" in n for n in out.notes), out.notes


def test_the_new_errors_header_survives_a_full_length_output(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-0619bca650: the output is already at the limit when the patch's new errors are named
    above it; the header (what the patch broke) is kept and the old output's head gives way."""
    from collections import Counter

    from auditor.contracts import ValidationResult

    full = "x" * validate_node._OUTPUT_LIMIT
    res = ValidationResult(passed=False, tool=validate_node.TOOL, duration_ms=1, errors=["lint"], raw_output=full)
    base = ValidationResult(passed=False, tool=validate_node.TOOL, duration_ms=1, errors=["lint"], raw_output="b")
    monkeypatch.setattr(validate_node, "_run_on_base", lambda *a: (tmp_path, tmp_path, base))
    monkeypatch.setattr(validate_node, "error_ids",
                        lambda _s, out, *_: Counter({"a.ts TS2322": 1} if out == full else {}))
    got = validate_node._against_base("lint", ["npm", "run", "lint"], tmp_path, tmp_path, lambda: tmp_path,
                                      tmp_path, 30, res, ".", [])
    assert got.raw_output.startswith("new lint errors from this patch: a.ts TS2322\n")
    assert len(got.raw_output) == validate_node._OUTPUT_LIMIT and got.raw_output.endswith("x")


@needs_npm
def test_node_missing_inside_a_running_check_is_not_an_env_gap(tmp_path: Path) -> None:
    # pack-ai-code-auditor-14a63e05a0: the unanchored pattern matched nested env output
    script = (
        'console.log(" FAIL src/a.test.ts\\n  spawn failed: env: node: No such file or directory");\n'
        "process.exit(1);\n"
    )
    pkg = {"name": "web", "version": "1.0.0", "private": True, "scripts": {"test": "node nest.mjs"}}
    lock = {"name": "web", "version": "1.0.0", "lockfileVersion": 3, "requires": True,
            "packages": {"": {"name": "web", "version": "1.0.0"}}}
    _write(tmp_path / "web", {"package.json": json.dumps(pkg), "package-lock.json": json.dumps(lock),
                              "nest.mjs": script, "src/a.ts": "export const a = 1;\n"})
    out = validate_node.validate_node_projects(tmp_path, ["web/src/a.ts"], cache_dir=tmp_path / "node",
                                               timeout_s=60)
    assert out.ran, (out.notes, out.unvalidated)
    (_, res), = out.ran
    assert not res.passed, out.notes
    assert not any("can't start here" in u for u in out.unvalidated)
