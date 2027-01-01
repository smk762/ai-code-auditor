"""validate_patch on a clean tree, per project: lint the changed files, run each project's tests."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import netns, validator
from auditor.audit_api import app  # imported here: it loads .env, which the conftest then overrides
from auditor.validator import project_root, validate_patch_tree
from tests.toy_env import toy_python


class _Repo:
    name = "mono"
    path = ""


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


@pytest.fixture
def host_python(monkeypatch):
    """Use this interpreter (it has pytest) instead of building per-project venvs."""
    built: list[Path] = []

    def fake(root, cache_dir, extra=None):
        built.append(root)
        return toy_python(), ""

    monkeypatch.setattr(validator, "ensure_test_venv", fake)
    return built


def test_project_root_finds_the_nearest_project(tmp_path: Path) -> None:
    _write(tmp_path, {"svc/requirements.txt": "", "svc/app/x.py": "", "tools/tests/test_t.py": "",
                      "tools/y.py": "", "loose/z.py": ""})
    assert project_root(tmp_path, "svc/app/x.py") == tmp_path / "svc"
    assert project_root(tmp_path, "tools/y.py") == tmp_path / "tools"  # a tests/ dir marks it too
    assert project_root(tmp_path, "loose/z.py").resolve() == tmp_path.resolve()


def test_a_tests_dir_without_python_marks_no_project(tmp_path: Path) -> None:
    # argus-halo: the root tests/ holds shell and Terraform tests, the Python lives in loose scripts/.
    _write(tmp_path, {"tests/check_plan_test.sh": "", "tests/plans/a.tfplan.json": "", "tests/security.tftest.hcl": "",
                      "scripts/check.py": "", "nested/tests/sub/test_n.py": "", "nested/m.py": ""})
    assert not validator._has_project(tmp_path)
    assert project_root(tmp_path, "scripts/check.py").resolve() == tmp_path.resolve()
    assert project_root(tmp_path, "nested/m.py") == tmp_path / "nested"  # Python anywhere under tests/ counts


def test_loose_scripts_beside_a_non_python_tests_dir_get_their_imports(tmp_path: Path, monkeypatch) -> None:
    built: list[tuple[Path, list[str] | None]] = []

    def fake(root, cache_dir, extra=None):
        built.append((root, extra))
        return Path(sys.executable), ""

    monkeypatch.setattr(validator, "ensure_test_venv", fake)
    _write(tmp_path, {**LOOSE_BASE, "scripts/calc.py": "def add(a, b):\n    return a + b\n",
                      "scripts/test_calc.py": "import yaml  # noqa: F401\n" + LOOSE_BASE["scripts/test_calc.py"],
                      "tests/check_plan_test.sh": "#!/bin/sh\n"})
    r = validate_patch_tree(_Repo(), tmp_path, ["scripts/calc.py"])
    assert r.passed and r.tool == "pytest" and "tests passed: scripts" in r.raw_output, r.raw_output
    assert built == [(tmp_path.resolve(), ["pyyaml"])]  # a markerless root: its env gets what the tests import


def test_requirement_lines_inline_includes_and_skip_self_install(tmp_path: Path) -> None:
    _write(tmp_path, {"requirements.txt": "fastapi>=0.1  # web\n-r base.txt\n-e .\n.\n-c constraints.txt\n",
                      "base.txt": "httpx\n# comment\n"})
    assert validator._requirement_lines(tmp_path / "requirements.txt") == ["fastapi>=0.1", "httpx"]


def test_runs_only_the_touched_projects_tests(tmp_path: Path, host_python) -> None:
    _write(tmp_path, {
        "svc/requirements.txt": "",
        "svc/app/calc.py": "def add(a, b):\n    return a + b\n",
        "svc/tests/test_calc.py": "from app.calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        "other/requirements.txt": "",
        "other/tests/test_broken.py": "def test_x():\n    assert False\n",
    })
    r = validate_patch_tree(_Repo(), tmp_path, ["svc/app/calc.py"])
    assert r.passed and r.tool == "pytest"
    assert "tests passed: svc" in r.raw_output
    assert host_python == [tmp_path / "svc"]


def test_failing_tests_fail(tmp_path: Path, host_python) -> None:
    _write(tmp_path, {
        "svc/requirements.txt": "",
        "svc/app/calc.py": "def add(a, b):\n    return a - b\n",
        "svc/tests/test_calc.py": "from app.calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
    })
    r = validate_patch_tree(_Repo(), tmp_path, ["svc/app/calc.py"])
    assert not r.passed and r.tool == "pytest"
    assert "== svc" in r.raw_output and "assert" in r.raw_output


def test_failures_already_on_the_base_branch_dont_count(tmp_path: Path, host_python) -> None:
    files = {
        "svc/requirements.txt": "",
        "svc/app/calc.py": "def add(a, b):\n    return a + b\n",
        "svc/tests/test_calc.py": "from app.calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        "svc/tests/test_flaky.py": "def test_known_broken():\n    assert False\n",
    }
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, files)
    _write(patched, {**files, "svc/app/calc.py": "def add(a, b):\n    \"\"\"Sum.\"\"\"\n    return a + b\n"})
    r = validate_patch_tree(_Repo(), patched, ["svc/app/calc.py"], base_tree=lambda: base)
    assert r.passed and r.tool == "pytest", r.raw_output
    assert "fail on the base branch too" in r.raw_output and "test_known_broken" in r.raw_output

    # a failure the patch introduces still fails, and is named
    _write(patched, {"svc/app/calc.py": "def add(a, b):\n    return a - b\n"})
    r = validate_patch_tree(_Repo(), patched, ["svc/app/calc.py"], base_tree=lambda: base)
    assert not r.passed
    assert "== svc\nnew failures from this patch: tests/test_calc.py::test_add\n" in r.raw_output


def test_a_failure_only_with_the_patch_that_passes_on_a_rerun_is_a_flake(tmp_path: Path, host_python) -> None:
    # #97: argus-mask's mtime-ordered cache test failed once on an unrelated patch, then passed
    marker = tmp_path / "ran_once"
    files = {
        "svc/requirements.txt": "",
        "svc/app/calc.py": "def add(a, b):\n    return a + b\n",
        "svc/tests/test_flaky.py": (f"from pathlib import Path\nM = Path({str(marker)!r})\n\n"
                                    "def test_flaky():\n    first = not M.exists()\n    M.touch()\n"
                                    "    assert not first\n"),
    }
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, files)
    _write(patched, {**files, "svc/app/calc.py": "def add(a, b):\n    \"\"\"Sum.\"\"\"\n    return a + b\n"})
    # the patched run is the first (fails), then the base run and the rerun pass
    r = validate_patch_tree(_Repo(), patched, ["svc/app/calc.py"], base_tree=lambda: base)
    assert r.passed, r.raw_output
    assert "passed on a rerun (flaky)" in r.raw_output and "tests/test_flaky.py::test_flaky" in r.raw_output


def test_errors_on_both_trees_are_reported_apart_from_known_failures(tmp_path: Path, host_python) -> None:
    files = {
        "svc/requirements.txt": "",
        "svc/app/calc.py": "def add(a, b):\n    return a + b\n",
        "svc/tests/test_env.py": ("import pytest\n\n@pytest.fixture\ndef head():\n    raise RuntimeError('no HEAD')\n\n"
                                  "def test_needs_head(head):\n    pass\n"),
        "svc/tests/test_broken.py": "def test_known_broken():\n    assert False\n",
    }
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, files)
    _write(patched, {**files, "svc/app/calc.py": "def add(a, b):\n    \"\"\"Sum.\"\"\"\n    return a + b\n"})
    r = validate_patch_tree(_Repo(), patched, ["svc/app/calc.py"], base_tree=lambda: base)
    assert r.passed, r.raw_output
    assert "1 test(s) error on the base branch too (likely the test env" in r.raw_output
    assert "test_needs_head" in r.raw_output.split("error on the base branch too")[1].split("\n")[0]
    assert "1 test(s) fail on the base branch too, not counted: tests/test_broken.py::test_known_broken" in r.raw_output


def test_file_outside_any_project_gets_lint_only(tmp_path: Path, host_python) -> None:
    # monorepo root without a project; the file's service dir has no marker either
    _write(tmp_path, {"svc/requirements.txt": "", "voice/server.py": "X = 1\n"})
    r = validate_patch_tree(_Repo(), tmp_path, ["voice/server.py"])
    assert r.passed and r.tool == "lint_only" and "no project" in r.raw_output
    assert host_python == []


def test_lint_failure_stops_before_tests(tmp_path: Path, host_python) -> None:
    _write(tmp_path, {"svc/requirements.txt": "", "svc/app/bad.py": "def f(:\n    pass\n"})
    r = validate_patch_tree(_Repo(), tmp_path, ["svc/app/bad.py"])
    assert not r.passed and r.tool == "lint_only"
    assert host_python == []


@pytest.mark.parametrize("files,note,why", [
    ({"svc/app/a.py": "X = 1\n"}, "no tests collected", "svc: no tests collected"),
    ({"svc/app/a.py": "X = 1\n", "svc/tests/test_a.py": "import not_a_real_module_xyz\n\ndef test_a():\n    pass\n"},
     "tests need a module the env lacks", "svc: the env lacks not_a_real_module_xyz"),
])
def test_lint_stands_when_no_tests_can_run(tmp_path: Path, host_python, files, note, why) -> None:
    _write(tmp_path, {"svc/requirements.txt": "", **files})
    r = validate_patch_tree(_Repo(), tmp_path, ["svc/app/a.py"])
    assert r.passed and r.tool == "lint_only"
    assert "lint passed; no tests ran" in r.raw_output and note in r.raw_output
    assert r.lint_only_why == [why]  # goes into public PR comments: the module's name, never a path


def test_a_patch_that_breaks_its_own_imports_is_not_blamed_on_the_env(tmp_path: Path, host_python) -> None:
    uses = "from {} import f\n\ndef test_f():\n    assert f\n"
    _write(tmp_path, {"svc/requirements.txt": "", "svc/app/calc2.py": "def f():\n    pass\n",
                      "svc/tests/test_a.py": uses.format("app.calc"),  # app/calc.py renamed to calc2.py
                      "svc/tests/test_b.py": uses.format("helper"),    # helper.py deleted
                      "svc/tests/test_c.py": uses.format("not_a_real_module_xyz")})
    r = validate_patch_tree(_Repo(), tmp_path, ["svc/app/calc.py", "svc/app/calc2.py", "svc/helper.py"])
    assert r.lint_only_why == ["svc: the env lacks not_a_real_module_xyz; the tests can't load app.calc, helper "
                               "(repo code, by name)"]


@pytest.mark.parametrize("files,missing,why", [
    # alembic not installed, beside the repo's own alembic/: can't tell, so it doesn't call it repo code
    ({"svc/nodep_xyz/env.py": ""}, "nodep_xyz.config", "the tests can't load nodep_xyz.config: either a dependency is "
     "missing, or a file in the repo's folder of that name"),
    ({"svc/pkg/__init__.py": ""}, "pkg.new", "the tests can't load pkg.new (repo code, by name)"),
    ({"other/nodep_xyz/b.py": ""}, "nodep_xyz", "the env lacks nodep_xyz"),  # the patch deletes a.py beside it, below
    ({}, "x" * 300, "the env lacks " + "x" * 80),  # longer than a file name may be
])
def test_a_missing_module_is_placed_by_what_the_repo_holds(tmp_path: Path, host_python, files, missing, why) -> None:
    _write(tmp_path, {"svc/requirements.txt": "", "svc/a.py": "X = 1\n", **files,
                      "svc/tests/test_a.py": f"import {missing}\n\ndef test_a():\n    pass\n"})
    r = validate_patch_tree(_Repo(), tmp_path, ["svc/a.py", "other/nodep_xyz/a.py"])
    assert "svc: " + why in r.lint_only_why


@pytest.mark.parametrize("deleted,imported", [("svc/tests/helpers/new.py", "helpers"),
                                              ("svc/tests/helpers/sub/x.py", "helpers"), ("svc/src/foo.py", "src.foo"),
                                              ("svc/src/foo.py", "foo")])
def test_a_deleted_module_is_the_patchs_doing_wherever_it_lived(tmp_path: Path, host_python, deleted, imported) -> None:
    _write(tmp_path, {"svc/requirements.txt": "", "svc/src/keep.txt": "",
                      "svc/tests/test_a.py": f"import {imported}\n\ndef test_a():\n    pass\n"})
    r = validate_patch_tree(_Repo(), tmp_path, [deleted, "svc/tests/test_a.py"])
    assert r.lint_only_why == [f"svc: the tests can't load {imported} (repo code, by name)"]


def test_a_deleted_folder_of_tests_is_no_module_of_the_repos(tmp_path: Path, host_python) -> None:
    _write(tmp_path, {"svc/requirements.txt": "", "svc/tests/test_a.py": "import zzredis\n\ndef test_a():\n    pass\n"})
    r = validate_patch_tree(_Repo(), tmp_path, ["svc/tests/zzredis/__init__.py", "svc/tests/zzredis/test_c.py",
                                            "svc/tests/test_a.py"])
    assert r.lint_only_why == ["svc: the env lacks zzredis"]


def test_a_sandbox_that_fails_to_start_is_named_without_host_folders(tmp_path: Path, host_python, monkeypatch, caplog) -> None:
    from auditor import awaiting_evidence, netns

    _write(tmp_path, {"svc/requirements.txt": "", "svc/tests/test_a.py": "def test_a():\n    pass\n"})
    real = netns.setup_failed
    monkeypatch.setattr(netns, "setup_failed", lambda code, out: real(
        netns.EXIT_SETUP_FAILED, f"{netns.SENTINEL} mount /home/someone/x: EPERM"))
    r = validate_patch_tree(_Repo(), tmp_path, ["svc/tests/test_a.py"])
    assert r.tool == "skipped" and "/home/someone" not in r.skipped_reason and "/home/someone" not in caplog.text
    assert "mount" in caplog.text and "EPERM" in caplog.text
    body = {"passed": False, "skipped": True, "skipped_reason": r.skipped_reason, "errors": r.errors}
    assert awaiting_evidence.classify(body, ["p"])[0] == "env"  # tried again another night


def test_a_renamed_symbol_is_not_blamed_on_the_env(tmp_path: Path, host_python) -> None:
    _write(tmp_path, {"svc/requirements.txt": "", "svc/app/calc.py": "def g():\n    pass\n",
                      "svc/tests/test_a.py": "from app.calc import f\n\ndef test_f():\n    assert f\n"})
    r = validate_patch_tree(_Repo(), tmp_path, ["svc/app/calc.py"])
    assert r.lint_only_why == ["svc: the tests failed at import, not on a missing module"]


def test_a_run_that_never_started_says_so(tmp_path: Path, host_python, monkeypatch) -> None:
    _write(tmp_path, {"svc/requirements.txt": "", "svc/app/a.py": "X = 1\n"})
    monkeypatch.setattr(validator.validate_cache, "touch_venv", lambda python: False)
    r = validate_patch_tree(_Repo(), tmp_path, ["svc/app/a.py"])
    assert r.lint_only_why == ["svc: the cached test env was evicted mid-run; validate again"]


def test_env_build_failure_falls_back_to_lint(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(validator, "ensure_test_venv", lambda root, cache, extra=None: (None, "No matching distribution"))
    _write(tmp_path, {"svc/requirements.txt": "nope==9", "svc/app/a.py": "X = 1\n"})
    r = validate_patch_tree(_Repo(), tmp_path, ["svc/app/a.py"])
    assert r.passed and r.tool == "lint_only" and "test env did not build" in r.raw_output
    assert r.lint_only_why == ["svc: the test env did not build: a package or version was not found"]  # pip's output stays out: it can name private hosts


def test_non_python_patch_uses_repo_validator(tmp_path: Path, monkeypatch) -> None:
    from auditor.contracts import ValidationResult

    monkeypatch.setattr(validator, "validate_repo", lambda repo, path_override=None, timeout_s=120:
                        ValidationResult(passed=True, tool="npm", duration_ms=1, errors=[], raw_output=""))
    _write(tmp_path, {"README.md": "x"})
    assert validate_patch_tree(_Repo(), tmp_path, ["README.md"]).tool == "npm"


def test_missing_interpreter_is_an_env_gap(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(validator, "ensure_test_venv", lambda root, cache, extra=None: (Path("no/such/python"), ""))
    _write(tmp_path, {"svc/requirements.txt": "", "svc/app/a.py": "X = 1\n", "svc/tests/test_a.py": "def test_a(): pass\n"})
    r = validate_patch_tree(_Repo(), tmp_path, ["svc/app/a.py"])
    assert r.passed and r.tool == "lint_only" and "lacks" in r.raw_output


def test_ensure_test_venv_returns_an_absolute_path(tmp_path: Path, monkeypatch) -> None:
    def fake_run(cmd, **kw):
        if cmd[1:3] == ["-m", "venv"]:
            (Path(cmd[3]) / "bin").mkdir(parents=True)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator.subprocess, "run", fake_run)
    monkeypatch.setattr(validator, "proc_run", fake_run)
    monkeypatch.chdir(tmp_path)
    _write(tmp_path, {"svc/requirements.txt": ""})
    py, _ = validator.ensure_test_venv(tmp_path / "svc", Path("reports/_validate_venvs"))
    assert py.is_absolute()


def test_self_referencing_extras_expand_instead_of_installing_the_published_package(tmp_path: Path) -> None:
    # argus-mask's dev extra is "argus-mask[server,cli]": passed to pip as is, it pulled argus-mask
    # 0.2.0 from PyPI, whose argus-cortex<0.6 pin conflicted with the patched >=0.9 (lint only).
    _write(tmp_path, {"pyproject.toml": (
        '[project]\nname = "Argus_Mask"\ndependencies = ["argus-cortex>=0.9,<0.10"]\n'
        '[project.optional-dependencies]\n'
        'server = ["fastapi>=0.110", "argus-cortex[server]>=0.9,<0.10"]\n'
        'cli = ["typer>=0.12", "argus-mask[server]"]\n'
        'dev = ["argus-mask[server, cli]", "pytest>=8.0", "argus-mask[dev]"]\n')})
    _, specs = validator._declared_deps(tmp_path)
    assert not [s for s in specs if s.lower().startswith(("argus-mask", "argus_mask"))]
    assert specs == ["argus-cortex>=0.9,<0.10", "fastapi>=0.110", "argus-cortex[server]>=0.9,<0.10",
                     "typer>=0.12", "pytest>=8.0"]  # expanded once each, the self-cycle cut


def test_ci_test_extras_are_installed_too(tmp_path: Path) -> None:
    # argus-forge's tests import typer (cli) and fastapi (server); its CI installs
    # ".[dev,server,cli]" via argus-ci's python-ci.yml, but the venv only had dev (lint only).
    _write(tmp_path, {
        "pyproject.toml": ('[project]\nname = "argus-forge"\ndependencies = ["pydantic>=2.7"]\n'
                           '[project.optional-dependencies]\n'
                           'server = ["fastapi>=0.110"]\ncli = ["typer>=0.12"]\ngpu = ["torch"]\n'
                           'dev = ["pytest>=8.0"]\n'),
        ".github/workflows/ci.yml": ("jobs:\n  python:\n    uses: smk762/argus-ci/.github/workflows/python-ci.yml@v1\n"
                                     "    with:\n      test-extras: \"dev,server,cli\"  # tests import typer\n"),
    })
    assert validator.ci_test_extras(tmp_path) == ["dev", "server", "cli"]
    _, specs = validator._declared_deps(tmp_path)
    assert specs == ["pydantic>=2.7", "pytest>=8.0", "fastapi>=0.110", "typer>=0.12"]  # not gpu

    # A subproject finds its repo's workflows; a tree with none gets the default extras only.
    _write(tmp_path, {"svc/pyproject.toml": '[project]\nname = "svc"\n'})
    assert validator.ci_test_extras(tmp_path / "svc") == ["dev", "server", "cli"]
    bare = tmp_path / "bare"
    _write(bare, {".git/HEAD": "", "pyproject.toml": '[project]\nname = "bare"\n'})
    assert validator.ci_test_extras(bare) == []


def test_ci_extras_from_install_steps_and_all_extras(tmp_path: Path) -> None:
    # argus-realms installs ".[server,dev]" in a step; argus-mint syncs --all-extras. Both left
    # the venv without what the tests import (fastapi, typer, PIL), so every patch was lint-only.
    pyproject = ('[project]\nname = "argus-mint"\ndependencies = ["pydantic>=2.7"]\n'
                 '[project.optional-dependencies]\n'
                 'cli = ["typer>=0.12"]\nframes = ["pillow>=11.0"]\nserver = ["fastapi>=0.110", "argus-mint[cli,frames]"]\n'
                 'dev = ["pytest>=8.0"]\n')
    step = tmp_path / "step"
    _write(step, {"pyproject.toml": pyproject,
                  ".github/workflows/ci.yml": ("steps:\n  - run: uv venv && uv pip install -e \".[server,dev]\"\n"
                                                             "  - run: make test\n")})
    assert validator.ci_test_extras(step) == ["server", "dev"]
    assert validator._declared_deps(step)[1] == ["pydantic>=2.7", "pytest>=8.0", "fastapi>=0.110",
                                                 "typer>=0.12", "pillow>=11.0"]
    sync = tmp_path / "sync"
    _write(sync, {"pyproject.toml": pyproject,
                  ".github/workflows/ci.yml": ("steps:\n  - run: uv sync --locked --all-extras --python 3.12\n"
                                                             "  - run: uv run --no-sync pytest -q\n")})
    assert validator.ci_test_extras(sync) == [validator.ALL_EXTRAS]
    assert set(validator._declared_deps(sync)[1]) == {"pydantic>=2.7", "pytest>=8.0", "fastapi>=0.110",
                                                      "typer>=0.12", "pillow>=11.0"}


def test_ci_extras_from_uv_sync_extra_options(tmp_path: Path) -> None:
    # argus-realms moved from ".[server,dev]" to `uv sync --extra server --extra dev`: the venv lost fastapi,
    # its tests stopped collecting and every patch was lint-only.
    _write(tmp_path, {
        ".github/workflows/ci.yml": (
            "jobs:\n  python:\n    steps:\n"
            "      - run: uv sync --locked --python \"$PYTHON\" --extra server --extra=dev --extra-index-url gpu\n"
            "      - run: make test\n"
            "  docs:\n    steps:\n      - run: uv sync --extra docs && make docs\n"),
    })
    assert validator.ci_test_extras(tmp_path) == ["server", "dev"]  # not the docs job's, nor an index URL


def test_venv_build_uses_a_writable_pip_cache_of_its_own(tmp_path: Path, monkeypatch) -> None:
    envs: list[dict] = []

    def fake_run(cmd, **kw):
        if cmd[1:3] == ["-m", "venv"]:
            (Path(cmd[3]) / "bin").mkdir(parents=True)
        elif "pip" in cmd:
            envs.append(kw.get("env") or {})
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator.subprocess, "run", fake_run)
    monkeypatch.setattr(validator, "proc_run", fake_run)
    monkeypatch.setenv("HOME", "/")
    _write(tmp_path, {"svc/requirements.txt": "httpx\n"})
    validator.ensure_test_venv(tmp_path / "svc", tmp_path / "cache")
    # under the cache dir (HOME is unwritable in the image), in the build's scratch directory, gone with it
    cache = Path(envs[0]["PIP_CACHE_DIR"])
    assert (tmp_path / "cache").resolve() in cache.parents and cache.parent.name.endswith(".tmp")
    assert not cache.parent.exists()


def test_ensure_test_venv_builds_once_per_deps(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if cmd[1:3] == ["-m", "venv"]:
            (Path(cmd[3]) / "bin").mkdir(parents=True)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator.subprocess, "run", fake_run)
    monkeypatch.setattr(validator, "proc_run", fake_run)
    monkeypatch.setattr(validator, "_interpreter_starts", lambda python: True)
    proj = tmp_path / "svc"
    _write(proj, {"requirements.txt": "httpx\n-e .\n",
                  "pyproject.toml": '[project]\nname="s"\ndependencies=["fastapi"]\n'
                                    '[project.optional-dependencies]\ntest=["respx"]\ndocs=["mkdocs"]\n'})
    cache = tmp_path / "cache"
    py, err = validator.ensure_test_venv(proj, cache)
    assert err == "" and py.name == "python" and len(calls) == 2
    reqs = Path(calls[1][calls[1].index("-r") + 1]).read_text().split()
    assert reqs == ["pytest", "httpx", "fastapi", "respx"]  # no self-install, no docs extra
    assert validator.ensure_test_venv(proj, cache) == (py, "") and len(calls) == 2  # cached
    _write(proj, {"requirements.txt": "httpx\nrich\n"})
    validator.ensure_test_venv(proj, cache)
    assert len(calls) == 4  # deps changed: new env


# ── endpoint ─────────────────────────────────────────────────────────────────

def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd, check=True,
                   capture_output=True)


def test_endpoint_validates_the_committed_tree_not_the_live_checkout(tmp_path: Path, monkeypatch, host_python) -> None:
    repo = tmp_path / "mono"
    _write(repo, {"svc/requirements.txt": "", "svc/app/calc.py": "def add(a, b):\n    return a + b\n",
                  "svc/tests/test_calc.py": "from app.calc import add\n\ndef test_add():\n    assert add(2, 2) == 4\n"})
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    # uncommitted work in the live checkout that the patch would clash with
    (repo / "svc/app/calc.py").write_text("def add(a, b):\n    return 0  # wip\n", encoding="utf-8")

    class _RepoCfg:
        name = "mono"
        path = str(repo)

    class _Cfg:
        output_dir = str(tmp_path / "reports")
        auth_mode = False
        auth_code_env = "AI_AUDIT_AUTH_CODE"
        repos = [_RepoCfg()]

    monkeypatch.setattr("auditor.audit_api.load_ecosystem_config", lambda: _Cfg())
    monkeypatch.setattr("auditor.repo_resolver.resolve_repo_path", lambda r: Path(r.path))
    patch = ("--- a/svc/app/calc.py\n+++ b/svc/app/calc.py\n@@ -1,2 +1,3 @@\n def add(a, b):\n"
             "+    \"\"\"Sum.\"\"\"\n     return a + b\n")
    resp = TestClient(app).post("/audit/validate_patch", json={"repo": "mono", "patch": patch})
    body = resp.json()
    assert resp.status_code == 200, body
    assert body["patch_applied"] and body["base_ref"] == "HEAD"
    assert body["passed"] and body["tool"] == "pytest", body
    assert host_python == [host_python[0]] and host_python[0].name == "svc"
    assert "wip" in (repo / "svc/app/calc.py").read_text()  # live checkout untouched


def test_endpoint_tests_run_in_a_checkout_whose_head_is_the_base(tmp_path: Path, monkeypatch, host_python) -> None:
    # #97: argus-mask's docs tests call `git rev-parse HEAD`, which errored in a bare archive export
    repo = tmp_path / "mono"
    _write(repo, {"svc/requirements.txt": "", "svc/app/calc.py": "def add(a, b):\n    return a + b\n"})
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "first")
    seen = tmp_path / "seen_head"
    _write(repo, {"svc/tests/test_git.py": (
        "import subprocess\nfrom pathlib import Path\n\n"
        "def git(*a):\n    return subprocess.run(['git', *a], capture_output=True, text=True, check=True).stdout\n\n"
        "def test_head_and_history():\n"
        f"    Path({str(seen)!r}).write_text(git('rev-parse', 'HEAD').strip())\n"
        "    assert len(git('rev-list', 'HEAD').split()) == 2\n"
        "    assert git('diff', '--name-only').split() == ['svc/app/calc.py']\n")})
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "second")
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True,
                          check=True).stdout.strip()

    class _RepoCfg:
        name = "mono"
        path = str(repo)

    class _Cfg:
        output_dir = str(tmp_path / "reports")
        auth_mode = False
        auth_code_env = "AI_AUDIT_AUTH_CODE"
        repos = [_RepoCfg()]

    monkeypatch.setattr("auditor.audit_api.load_ecosystem_config", lambda: _Cfg())
    monkeypatch.setattr("auditor.repo_resolver.resolve_repo_path", lambda r: Path(r.path))
    patch = ("--- a/svc/app/calc.py\n+++ b/svc/app/calc.py\n@@ -1,2 +1,3 @@\n def add(a, b):\n"
             "+    \"\"\"Sum.\"\"\"\n     return a + b\n")
    body = TestClient(app).post("/audit/validate_patch", json={"repo": "mono", "patch": patch}).json()
    assert body["passed"] and body["tool"] == "pytest", body
    assert seen.read_text() == head == body["base_sha"]


def test_hatch_vcs_version_file_is_stubbed(tmp_path: Path, host_python) -> None:
    """A gitignored, build-generated _version.py must not push validation to lint-only."""
    _write(tmp_path, {
        "pyproject.toml": '[project]\nname = "pkg"\n\n[tool.hatch.build.hooks.vcs]\n'
                          'version-file = "src/pkg/_version.py"\n',
        "src/pkg/__init__.py": "from pkg._version import __version__\n",
        "src/pkg/core.py": "def one():\n    return 1\n",
        "tests/test_core.py": "import pkg\nfrom pkg.core import one\n\n"
                              "def test_one():\n    assert one() == 1 and pkg.__version__\n",
    })
    res = validate_patch_tree(_Repo(), tmp_path, ["src/pkg/core.py"], timeout_s=60)
    assert res.passed and res.tool == "pytest", res.raw_output
    assert "stub" in res.raw_output and (tmp_path / "src/pkg/_version.py").exists()


def test_version_stub_never_escapes_the_project(tmp_path: Path) -> None:
    _write(tmp_path, {"proj/pyproject.toml": '[tool.setuptools_scm]\nwrite_to = "../outside.py"\n'})
    assert validator.stub_version_files(tmp_path / "proj") == []
    assert not (tmp_path / "outside.py").exists()


# ── loose tests: no project marker, test_*.py beside the code (argus-ci, #102) ──

LOOSE_BASE = {
    ".git/HEAD": "",
    "data/answer.txt": "5\n",
    "scripts/calc.py": "def add(a, b):\n    return a - b\n",
    "scripts/test_calc.py": ("import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).parent))\n"
                             "from calc import add\n\n"
                             "def test_add():  # reads a path relative to the repo top, as argus-ci's tests do\n"
                             "    assert add(2, 3) == int(Path('data/answer.txt').read_text())\n"),
    "other/test_broken.py": "def test_broken():\n    assert False\n",
}


def test_loose_tests_run_from_the_repo_top_per_directory(tmp_path: Path, host_python) -> None:
    _write(tmp_path, {**LOOSE_BASE, "scripts/calc.py": "def add(a, b):\n    return a + b\n"})
    r = validate_patch_tree(_Repo(), tmp_path, ["scripts/calc.py"])
    assert r.passed and r.tool == "pytest", r.raw_output
    assert "tests passed: scripts" in r.raw_output  # other/ isn't touched, so its failing test never ran
    assert host_python == [tmp_path.resolve()]


def test_loose_test_failing_on_both_trees_does_not_count(tmp_path: Path, host_python) -> None:
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, LOOSE_BASE)
    _write(patched, {**LOOSE_BASE, "scripts/calc.py": "def add(a, b):\n    return a - b  # touched\n"})
    r = validate_patch_tree(_Repo(), patched, ["scripts/calc.py"], base_tree=lambda: base)
    assert r.passed and r.tool == "pytest" and "fail on the base branch too" in r.raw_output


def test_loose_code_with_no_test_beside_it_stays_lint_only(tmp_path: Path, host_python) -> None:
    _write(tmp_path, {"tools/gen.py": "X = 1\n", "scripts/test_calc.py": "def test_x():\n    pass\n"})
    r = validate_patch_tree(_Repo(), tmp_path, ["tools/gen.py"])
    assert r.passed and r.tool == "lint_only" and "no test_*.py beside tools/gen.py" in r.raw_output


def test_loose_test_deps_come_from_ci_and_known_imports(tmp_path: Path) -> None:
    _write(tmp_path, {
        ".git/HEAD": "",
        ".github/workflows/self.yml": (
            "      - run: uv run --no-project --with pyyaml python -m unittest scripts/test_a.py\n"
            "      - run: pip install ruff==0.5.0 -r requirements-ci.txt -e .\n"
            "      - run: uv pip install -e \".[${{ inputs.test-extras }}]\"\n"
            "      - run: if [ -n \"$X\" ]; then uv pip install -e \".[${X}]\"; else uv pip install -e .; fi\n"),
        "scripts/test_a.py": "import yaml\nimport requests\nfrom json import loads\n",
    })
    assert validator.ci_tool_deps(tmp_path) == ["pyyaml", "ruff==0.5.0"]
    # yaml is already covered by CI's pyyaml; requests comes from the fixed import map
    assert validator.loose_test_deps(tmp_path, ["scripts/test_a.py"]) == ["pyyaml", "ruff==0.5.0", "requests"]
    assert validator.loose_tests(tmp_path, ["scripts/a.py", "nowhere/b.py"]) == {"scripts": ["scripts/test_a.py"]}


def test_only_extras_a_job_that_runs_tests_installs_count(tmp_path: Path) -> None:
    # argus-proof: score-imports installs ".[score]" (torch, transformers) only to import it. With it in
    # the venv, the scorers thought they could run and downloaded models: 24 tests failed only here.
    _write(tmp_path, {
        "pyproject.toml": ('[project]\nname = "argus-proof"\n[project.optional-dependencies]\n'
                           'score = ["torch"]\nserver = ["fastapi"]\ndev = ["pytest"]\n'),
        ".github/workflows/ci.yml": (
            "name: CI\non:\n  push:\njobs:\n"
            "  ci:\n    uses: smk762/argus-ci/.github/workflows/python-ci.yml@v1\n"
            "    with:\n      test-extras: \"dev,server\"\n\n"
            "  score-imports:\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: uv pip install --torch-backend cpu \".[score]\"\n"
            "      - run: uv run --no-sync python scripts/check_scorers.py\n"
            "  test:\n    steps:\n      - run: uv sync --all-extras\n      # pytest is in the comment only\n"
            "  lint:\n    steps:\n      - run: uv sync --all-extras && make lint\n"),
    })
    assert validator.ci_test_extras(tmp_path) == ["dev", "server", validator.ALL_EXTRAS]
    _write(tmp_path, {".github/workflows/ci.yml": "jobs:\n  lint:\n    steps:\n      - run: uv sync --all-extras\n"})
    assert validator.ci_test_extras(tmp_path) == []


def test_the_project_gets_installed_metadata(tmp_path: Path) -> None:
    # argus-cortex's health body reads its own installed version: CI installs the project, the venv doesn't.
    import importlib.metadata as md

    _write(tmp_path, {"pyproject.toml": ('[project]\nname = "argus-stub.thing"\ndynamic = ["version"]\n'
                                         '[project.scripts]\nthing = "pkg.cli:app"\n'
                                         '[project.entry-points."thing.plugins"]\nfile = "pkg.file:Plugin"\n')})
    assert validator.stub_version_files(tmp_path) == ["argus_stub_thing-0.0.0+validate.dist-info"]
    dist = next(md.distributions(path=[str(tmp_path)]))
    assert dist.metadata["Name"] == "argus-stub.thing" and dist.version == "0.0.0+validate"
    assert {(e.group, e.name, e.value) for e in dist.entry_points} == {
        ("console_scripts", "thing", "pkg.cli:app"), ("thing.plugins", "file", "pkg.file:Plugin")}
    assert validator.stub_version_files(tmp_path) == []  # once only

    pinned = tmp_path / "pinned"
    _write(pinned, {"pyproject.toml": '[project]\nname = "p"\nversion = "1.2.3"\n'})
    assert validator.stub_version_files(pinned) == ["p-1.2.3.dist-info"]
    odd = tmp_path / "odd"
    _write(odd, {"pyproject.toml": '[project]\nname = "../escape"\n'})
    assert validator.stub_version_files(odd) == []


def test_a_validator_stub_is_rewritten_when_the_version_changes(tmp_path: Path) -> None:
    import importlib.metadata as md

    _write(tmp_path, {"pyproject.toml": '[project]\nname = "p"\nversion = "1.0.0"\n'})
    assert validator.stub_version_files(tmp_path) == ["p-1.0.0.dist-info"]
    _write(tmp_path, {"pyproject.toml": '[project]\nname = "p"\nversion = "2.0.0"\n'
                                        '[project.scripts]\nrun = "p.cli:main"\n'})
    assert validator.stub_version_files(tmp_path) == ["p-2.0.0.dist-info"]
    assert not (tmp_path / "p-1.0.0.dist-info").exists()
    dist = next(md.distributions(path=[str(tmp_path)]))
    assert dist.version == "2.0.0"
    assert ("console_scripts", "run", "p.cli:main") in {(e.group, e.name, e.value) for e in dist.entry_points}


def test_a_shipped_dist_info_is_not_replaced(tmp_path: Path) -> None:
    shipped = tmp_path / "p-9.9.9.dist-info"
    shipped.mkdir()
    (shipped / "METADATA").write_text("Metadata-Version: 2.1\nName: p\nVersion: 9.9.9\n", encoding="utf-8")
    (shipped / "WHEEL").write_text("Wheel-Version: 1.0\n", encoding="utf-8")
    _write(tmp_path, {"pyproject.toml": '[project]\nname = "p"\nversion = "1.0.0"\n'})
    assert validator.stub_version_files(tmp_path) == []
    assert "Version: 9.9.9" in (shipped / "METADATA").read_text(encoding="utf-8")


def test_an_empty_or_unreadable_installer_is_not_our_stub(tmp_path: Path) -> None:
    # stub_version_files deletes a dist-info it classifies as its own. A tree that ships INSTALLER
    # must be left alone even when that file is empty or cannot be decoded; only a missing INSTALLER
    # may fall back to the METADATA-only stub.
    meta = "Metadata-Version: 2.1\nName: p\nVersion: 9.9.9\n"
    pyproject = '[project]\nname = "p"\nversion = "1.0.0"\n'

    def foreign(root: Path, write_installer) -> Path:
        info = root / "p-9.9.9.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(meta, encoding="utf-8")
        write_installer(info / "INSTALLER")
        _write(root, {"pyproject.toml": pyproject})
        return info

    empty = foreign(tmp_path / "empty", lambda p: p.write_text("", encoding="utf-8"))
    assert validator.stub_version_files(empty.parent) == []
    assert empty.joinpath("INSTALLER").read_text(encoding="utf-8") == ""
    assert empty.joinpath("METADATA").read_text(encoding="utf-8") == meta
    assert not (empty.parent / "p-1.0.0.dist-info").exists()

    binary = foreign(tmp_path / "binary", lambda p: p.write_bytes(b"\xff\xfe"))
    assert validator.stub_version_files(binary.parent) == []
    assert binary.joinpath("INSTALLER").read_bytes() == b"\xff\xfe"
    assert not (binary.parent / "p-1.0.0.dist-info").exists()

    blocked = foreign(tmp_path / "blocked", lambda p: p.mkdir())
    assert validator.stub_version_files(blocked.parent) == []
    assert blocked.joinpath("INSTALLER").is_dir()
    assert not (blocked.parent / "p-1.0.0.dist-info").exists()

    legacy = tmp_path / "legacy"
    old = legacy / "p-1.0.0.dist-info"
    old.mkdir(parents=True)
    (old / "METADATA").write_text("Metadata-Version: 2.1\nName: p\nVersion: 1.0.0\n", encoding="utf-8")
    _write(legacy, {"pyproject.toml": pyproject})
    assert validator.stub_version_files(legacy) == ["p-1.0.0.dist-info"]
    assert (old / "INSTALLER").read_text(encoding="utf-8") == "ai-code-auditor-validate\n"


def test_python_m_pytest_does_not_import_a_pytest_from_the_patch_tree(tmp_path: Path, monkeypatch) -> None:
    import shutil

    from auditor.config import RepoConfig

    (tmp_path / "pyproject.toml").write_text('[project]\nname = "p"\nversion = "1"\n', encoding="utf-8")
    (tmp_path / "pytest.py").write_text("import sys\nprint('shadowed')\nsys.exit(0)\n", encoding="utf-8")
    real = shutil.which

    def which(cmd: str, *args, **kwargs):
        if cmd == "pytest":
            return None
        if cmd in ("python3", "python"):
            return sys.executable
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(validator.shutil, "which", which)
    result = validator.validate_repo(RepoConfig(name="p", path=str(tmp_path)), path_override=tmp_path, timeout_s=60)
    assert "shadowed" not in result.raw_output


def test_loose_test_deps_follow_the_modules_beside_the_test(tmp_path: Path) -> None:
    # argus-cull: the test imports make_fixture (beside it), which imports PIL. Pillow was never installed.
    _write(tmp_path, {
        ".git/HEAD": "",
        "scripts/test_make.py": "import sys\nimport make_fixture\n",
        "scripts/make_fixture.py": "from PIL import Image\nimport helper\n",
        "scripts/helper.py": "import numpy as np\nimport make_fixture\n",  # a loop is read once
    })
    assert validator.loose_test_deps(tmp_path, ["scripts/test_make.py"]) == ["pillow", "numpy"]


def test_loose_test_deps_follow_root_modules_and_packages(tmp_path: Path) -> None:
    # Sibling ``mod.py`` was the only local hit. A root module (pytest puts the root on sys.path),
    # a package (``mod/__init__.py``, beside the test or at the root) and a package path
    # (``auditor.x``) were never scanned, so their third-party imports were never installed.
    # A root ``yaml.py`` is that module, not PyYAML.
    _write(tmp_path, {
        ".git/HEAD": "",
        "scripts/test_scan.py": (
            "import rootmod\n"
            "import helper\n"
            "import tools\n"
            "from auditor.x import run\n"
            "import yaml\n"
        ),
        "rootmod.py": "import httpx\n",
        "scripts/helper/__init__.py": "import numpy\n",
        "tools/__init__.py": "import requests\n",
        "auditor/__init__.py": "import toml\n",
        "auditor/x.py": "from PIL import Image\n",
        "yaml.py": "VALUE = 1\n",
    })
    assert validator.loose_test_deps(tmp_path, ["scripts/test_scan.py"]) == [
        "pillow", "toml", "requests", "numpy", "httpx"]


# argus-ci's shape (#839): a root that is a project only by its tests/ dir, with a check.py and a test_check.py
# importing it by that name in each tool's directory, and a sample project's test among its fixtures.
TESTS_ONLY = {
    ".git/HEAD": "",
    **{f"{d}/check.py": f"NAME = {d!r}\n" for d in ("adr", "typecheck")},
    **{f"{d}/test_check.py": ("import sys\nfrom pathlib import Path\n\nsys.path.insert(0, str(Path(__file__).parent))\n"
                              f"import check  # noqa: E402\n\n\ndef test_name():\n    assert check.NAME == {d!r}\n")
       for d in ("adr", "typecheck")},
    "tests/properties/test_props.py": "def test_p():\n    pass\n",
    "suite/fixtures/sample/tests/test_cli.py": "import widget  # noqa: F401\n",
}


def test_a_tests_only_root_runs_each_directory_on_its_own(tmp_path: Path, host_python) -> None:
    # In one pytest run the two test_check.py clash ("import file mismatch"), the first `check` imported wins, and
    # the fixture's missing widget module stops collection: every argus-ci patch validated on lint alone.
    _write(tmp_path, TESTS_ONLY)
    assert validator.tests_only_project(tmp_path)
    assert validator.project_test_groups(tmp_path) == {
        "adr": ["adr/test_check.py"], "tests/properties": ["tests/properties/test_props.py"],
        "typecheck": ["typecheck/test_check.py"]}
    r = validate_patch_tree(_Repo(), tmp_path, ["adr/check.py"])
    assert r.passed and r.tool == "pytest", r.raw_output
    assert r.tests["passed"] == 3 and "lint only" not in r.raw_output
    # a directory whose test_*.py holds no tests lost no coverage: the result stays pytest, not pytest+lint_only
    _write(tmp_path, {"helpers/test_utils.py": "def helper():\n    return 1\n"})
    r = validate_patch_tree(_Repo(), tmp_path, ["adr/check.py"])
    assert r.passed and r.tool == "pytest", r.raw_output
    assert "helpers: no tests collected from helpers/test_utils.py" in r.raw_output


def test_a_root_with_its_own_pytest_config_runs_its_tests_together(tmp_path: Path) -> None:
    _write(tmp_path, {**TESTS_ONLY, "conftest.py": ""})
    assert project_root(tmp_path, "adr/check.py") == tmp_path and not validator.tests_only_project(tmp_path)
    # a nested project's tests stay its own: argus-halo's scripts/ has a requirements.txt
    _write(tmp_path / "halo", {"tests/test_t.py": "", "scripts/requirements.txt": "", "scripts/test_s.py": ""})
    assert validator.project_test_groups(tmp_path / "halo") == {"tests": ["tests/test_t.py"]}


def _venv_requirements(root: Path, cache: Path, monkeypatch) -> list[str]:
    """What ensure_test_venv gives pip for *root*, with no venv built."""
    seen: list[str] = []

    def fake_run(cmd, **kw):
        if cmd[1:3] == ["-m", "venv"]:
            (Path(cmd[3]) / "bin").mkdir(parents=True)
        elif "-r" in cmd:
            seen.extend(Path(cmd[cmd.index("-r") + 1]).read_text().split())
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator.subprocess, "run", fake_run)
    monkeypatch.setattr(validator, "proc_run", fake_run)
    monkeypatch.setattr(validator.netns, "install_wrap", lambda cmd, **kw: (cmd, ""))
    python, err = validator.ensure_test_venv(root, cache)
    assert python is not None, err
    return seen


def test_a_project_declaring_nothing_gets_what_its_ci_installs(tmp_path: Path, monkeypatch) -> None:
    # argus-ci installs hypothesis and pyyaml by --with, argus-halo pyyaml by -r scripts/requirements.txt.
    repo = tmp_path / "repo"
    _write(repo, {
        ".git/HEAD": "",
        ".github/workflows/ci.yml": (
            "      # The runner cannot write /usr/local, so `uv pip install --system` is permission denied.\n"
            "      - name: pip install deps and run tests\n"
            "      - run: uv run --no-project --with hypothesis==6.1 --with pyyaml python -m unittest t.py\n"
            "      - run: python3 -m pip install --quiet pytest -r scripts/requirements.txt -r ../out.txt\n"
            "      - run: pip install -r/etc/passwd --requirement=ci/req.txt\n"
            "      - run: pip install -r \"$REQS\" -r scripts/never.txt\n"),  # an expression: the command is unknown
        "scripts/requirements.txt": "pyyaml==6.0\n",
        "ci/req.txt": "httpx\n",
        "scripts/never.txt": "never\n",
        "tests/test_w.py": "",
    })
    _write(tmp_path, {"out.txt": "outside\n"})
    assert [f.resolve() for f in validator.ci_requirement_files(repo)] == [
        (repo / "scripts/requirements.txt").resolve(), (repo / "ci/req.txt").resolve()]
    assert validator.ci_tool_deps(repo) == ["hypothesis==6.1", "pyyaml", "pytest"]  # nothing from the comment
    assert _venv_requirements(repo, tmp_path / "c1", monkeypatch) == [
        "pytest", "pyyaml==6.0", "httpx", "hypothesis==6.1", "pyyaml", "pytest"]
    # a project that declares its own dependencies keeps them alone
    _write(repo, {"requirements.txt": "fastapi\n"})
    assert _venv_requirements(repo, tmp_path / "c2", monkeypatch) == ["pytest", "fastapi"]
    # and one with a marker that declares nothing (Poetry, setup.py alone) keeps its env: every job's installs,
    # release and docs jobs included, are no guide to what its tests need
    (repo / "requirements.txt").unlink()
    _write(repo, {"pyproject.toml": "[tool.poetry]\nname = 'p'\n"})
    assert _venv_requirements(repo, tmp_path / "c3", monkeypatch) == ["pytest"]


# A repo whose suite is already red, with a data file its other tests read: the patch changes no .py or JS file.
RED_REPO = {"pyproject.toml": '[project]\nname = "p"\nversion = "0"\n', "limit.txt": "3\n", "README.md": "old\n",
            "tests/test_a_known.py": "def test_known_broken():\n    assert False\n",
            "tests/test_b_limit.py": "from pathlib import Path\n\ndef test_limit():\n"
                                     "    assert int(Path('limit.txt').read_text()) == 3\n"}


@pytest.fixture
def pytest_on_path(tmp_path: Path, monkeypatch) -> None:
    """A host with pytest installed: without one, validate_repo lints. Some hosts that run this suite have none."""
    _write(tmp_path / "host_bin", {"pytest": f'#!/bin/sh\nexec "{toy_python()}" -P -m pytest "$@"\n'})
    (tmp_path / "host_bin" / "pytest").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'host_bin'}{os.pathsep}{os.environ['PATH']}")


def test_a_docs_patch_through_the_route_is_not_failed_for_the_repos_old_failures(
        tmp_path: Path, monkeypatch, pytest_on_path) -> None:
    repo = tmp_path / "mono"
    _write(repo, RED_REPO)
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")

    class _RepoCfg:
        name = "mono"
        path = str(repo)

    class _Cfg:
        output_dir = str(tmp_path / "reports")
        auth_mode = False
        auth_code_env = "AI_AUDIT_AUTH_CODE"
        repos = [_RepoCfg()]

    monkeypatch.setattr("auditor.audit_api.load_ecosystem_config", lambda: _Cfg())
    monkeypatch.setattr("auditor.repo_resolver.resolve_repo_path", lambda r: Path(r.path))
    patch = "--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n-old\n+new\n"
    body = TestClient(app).post("/audit/validate_patch", json={"repo": "mono", "patch": patch}).json()
    assert body["patch_applied"] and body["passed"] and body["tool"] == "pytest", body
    assert body["base_failures"] == {".": {"failed": ["tests/test_a_known.py::test_known_broken"]}}


def test_a_non_code_patch_is_still_failed_for_what_it_breaks_behind_an_old_failure(tmp_path: Path, pytest_on_path) -> None:
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, RED_REPO)
    _write(patched, {**RED_REPO, "limit.txt": "4\n"})
    r = validate_patch_tree(_Repo(), patched, ["limit.txt"], base_tree=lambda: base)
    assert not r.passed and "new failures from this patch: tests/test_b_limit.py::test_limit\n" in r.raw_output
    # with no base tree to compare with, the old failure stands
    assert not validate_patch_tree(_Repo(), patched, ["limit.txt"], base_tree=lambda: None).passed


@pytest.mark.parametrize("tool,marker,old,new", [
    ("go", "go.mod", "--- FAIL: TestOld (0.00s)\nFAIL\nFAIL\tm/a\t0.1s", "FAIL\tm/a [build failed]"),
    ("cargo", "Cargo.toml", "test old ... FAILED\nerror: 1 target failed:\n    `--lib`",
     "test new ... FAILED\nerror: 1 target failed:\n    `--test it`"),
])
def test_go_and_cargo_failures_are_compared_with_the_base_too(tmp_path: Path, monkeypatch, tool: str, marker: str,
                                                              old: str, new: str) -> None:
    monkeypatch.setenv(netns.MODE_ENV, netns.ALLOW)  # go and cargo run only with isolation off
    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ALLOW)
    base, patched, tools = tmp_path / "base", tmp_path / "patched", tmp_path / "bin"
    _write(base, {marker: "", "out.txt": old})
    _write(patched, {marker: "", "out.txt": old})
    _write(tools, {tool: "#!/bin/sh\ncat out.txt\nexit 1\n"})  # a stand-in: prints the tree's own result
    (tools / tool).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    r = validate_patch_tree(_Repo(), patched, ["out.txt"], base_tree=lambda: base)
    assert r.passed and r.tool == f"{tool}_test" and r.base_failures["."]["failed"], r.raw_output
    for text in (f"{old}\n{new}\n", "it broke before any test\n", f"{old}\npanic: boom\n"):
        _write(patched, {"out.txt": text})
        assert not validate_patch_tree(_Repo(), patched, ["out.txt"], base_tree=lambda: base).passed, text
