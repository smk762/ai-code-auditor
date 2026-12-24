"""validate_patch splits a suite across pytest-xdist workers only where the repo splits it itself, in CI or in `make
test` (validator.parallel_args), and a failure that comes from the split alone decides nothing."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from auditor import validator
from auditor.config import RepoConfig
from auditor.contracts import ValidationResult


@pytest.fixture
def project(tmp_path: Path):
    """A repo whose CI runs *run*, and a test env with pytest-xdist."""
    def make(run: str, xdist: bool = True) -> tuple[Path, Path]:
        root = tmp_path / "repo"
        (root / ".github" / "workflows").mkdir(parents=True)
        (root / ".github" / "workflows" / "tests.yml").write_text(
            f"jobs:\n  t:\n    steps:\n      - name: unit\n        run: {run}\n", encoding="utf-8")
        site = tmp_path / "venv" / "lib" / "python3.12" / "site-packages"
        site.mkdir(parents=True)
        if xdist:
            (site / "xdist").mkdir()
            (site / "xdist" / "__init__.py").touch()
        return root, tmp_path / "venv" / "bin" / "python"
    return make


@pytest.mark.parametrize("run", ["pytest -q -n auto", "python -m pytest -n4 tests", "pytest --numprocesses=logical"])
def test_a_suite_ci_splits_is_split_across_our_own_worker_count(project, set_limits, run: str) -> None:
    set_limits({"validate.test_workers": 6})
    assert validator.parallel_args(*project(run)) == ["-n", "6"]


@pytest.mark.parametrize("run", ["pytest -q", "pytest --no-header -q", "pytest -n 0", "pytest -q  # not -n auto yet",
                                 "echo -n auto"])
def test_a_suite_ci_runs_in_one_process_stays_in_one(project, set_limits, run: str) -> None:
    set_limits({"validate.test_workers": 6})
    assert validator.parallel_args(*project(run)) == []


def test_no_split_without_xdist_in_the_env_or_with_one_worker(project, set_limits) -> None:
    root, python = project("pytest -n auto", xdist=False)
    set_limits({"validate.test_workers": 6})
    assert validator.parallel_args(root, python) == []
    (python.parent.parent / "lib" / "python3.12" / "site-packages" / "xdist").mkdir()
    (python.parent.parent / "lib" / "python3.12" / "site-packages" / "xdist" / "__init__.py").touch()
    assert validator.parallel_args(root, python) == ["-n", "6"]
    set_limits({"validate.test_workers": 1})
    assert validator.parallel_args(root, python) == []


def _judge(tmp_path: Path, monkeypatch, args: list[str], patched: dict[str, str], base: dict[str, str],
           timeout_s: int = 120, addopts: str = "", kept=None):
    """validate_patch_tree of the test files *patched* over *base*, its suites run with *args*; the result and each
    pytest run as (tree, what it was limited to, split or not)."""
    for name, files in (("patched", patched), ("base", base)):
        tree = tmp_path / name
        (tree / "tests").mkdir(parents=True, exist_ok=True)
        (tree / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0'\n[tool.pytest.ini_options]\n"
                                             f"addopts = '{addopts}'\n", encoding="utf-8")
        for f, text in files.items():
            (tree / "tests" / f).write_text(text, encoding="utf-8")
    seen: list[tuple[str, list[str], bool]] = []
    real = validator.proc_run

    def spy(cmd, **kw):
        if "pytest" in cmd:
            seen.append((Path(kw["cwd"]).name, cmd[cmd.index("--") + 1:] if "--" in cmd else [],
                         "-n" in cmd and cmd[cmd.index("-n") + 1] != "0"))
        return real(cmd, **kw)
    monkeypatch.setattr(validator, "proc_run", spy)
    monkeypatch.setattr(validator, "ensure_test_venv", lambda *a, **k: (Path(sys.executable), ""))
    monkeypatch.setattr(validator, "parallel_args", lambda root, python: args)
    res = validator.validate_patch_tree(RepoConfig(name="demo", path=str(tmp_path / "patched")), tmp_path / "patched",
                                        [f"tests/{f}" for f in patched], timeout_s=timeout_s, cache_dir=tmp_path / "cache",
                                        base_tree=lambda: tmp_path / "base", base_runs=kept)
    monkeypatch.setattr(validator, "proc_run", real)
    return res, seen


def _validate(tmp_path: Path, monkeypatch, args: list[str]):
    """A patch that breaks one test and skips another."""
    test = "import pytest\n\ndef test_ok(): pass\n\ndef test_bad(): assert {ok}\n\n@pytest.mark.skip(reason='later')\ndef test_s(): pass\n"
    return _judge(tmp_path, monkeypatch, args, {"test_s.py": test.format(ok=0)}, {"test_s.py": test.format(ok=1)})


def test_a_rerun_of_suspects_stays_serial(tmp_path: Path, monkeypatch) -> None:
    """The rerun decides whether a failure is a flake: it must not share the machine with other workers."""
    _, seen = _validate(tmp_path, monkeypatch, ["-n", "2"])
    assert [run[:2] for run in seen if run[2]] == [("patched", []), ("base", [])]
    assert [only for _, only, split in seen if not split] == [["tests/test_s.py"]] * 2


def test_a_split_runs_failures_and_counts_read_like_a_serial_runs(tmp_path: Path, monkeypatch) -> None:
    serial, split = (_validate(tmp_path, monkeypatch, args)[0] for args in ([], ["-n", "2"]))
    assert serial.tests == split.tests and serial.tests["passed"] == 1 and serial.tests["failed"] == 1
    for res in (serial, split):
        assert not res.passed and "new failures from this patch: tests/test_s.py::test_bad" in res.raw_output


# ── `make test` ─────────────────────────────────────────────────────────────────────────────────────────────

# The suite repos' own (argus-mask's Makefile).
MAKEFILE = """UV ?= uv

.PHONY: help install lint test ci build clean

help:  ## Show this help
\t@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "%s\\n", $$1}'

lint:  ## Ruff
\t$(UV) run --no-sync ruff check .

# pytest processes; TEST_WORKERS=0 runs one, for a debugger
TEST_WORKERS ?= 4
test:  ## Run the test suite
\t$(UV) run --no-sync pytest --tb=short -q -n $(TEST_WORKERS)

ci: lint test  ## What CI runs

clean:  ## Remove build output
\trm -rf dist build .venv *.egg-info .pytest_cache .ruff_cache src/argus_mask/_version.py
"""
COMMAND = "$(UV) run --no-sync pytest --tb=short -q -n $(TEST_WORKERS)"
CI = "make test"


@pytest.mark.parametrize("old,new", [
    ("", ""),                                             # as the suite repos have it
    ("UV ?= uv", "UV := uv"),
    ("-n $(TEST_WORKERS)", "-n ${TEST_WORKERS}"),
    ("-n $(TEST_WORKERS)", "-n 4"),
    ("-n $(TEST_WORKERS)", "-nauto"),
    ("-n $(TEST_WORKERS)", "--numprocesses=$(TEST_WORKERS)"),
    ("-n $(TEST_WORKERS)", "--numprocesses logical"),
    ("-n $(TEST_WORKERS)", "\\\n\t\t-n $(TEST_WORKERS)"),   # a continued line
    ("?= 4", "?= 1"),
    ("?= 4", "= auto  # one a core"),
    ("?= 4", ":= logical"),
    ("$(UV) run --no-sync pytest", "@python -m pytest"),
    (COMMAND, COMMAND + "\n\t@echo pytest passed"),
    ("test:  ## Run", "test: lint  ## Run"),               # a target it needs that runs no tests
])
def test_a_makefile_whose_test_target_splits_is_split(project, set_limits, old: str, new: str) -> None:
    set_limits({"validate.test_workers": 6})
    root, python = project(CI)
    assert validator.parallel_args(root, python) == []
    assert old in MAKEFILE
    (root / "Makefile").write_text(MAKEFILE.replace(old, new) if old else MAKEFILE, encoding="utf-8")
    assert validator.parallel_args(root, python) == ["-n", "6"]  # our count, not the repo's


@pytest.mark.parametrize("old,new", [
    ("?= 4", "?= 0"),
    ("-n $(TEST_WORKERS)", "-n 0"),
    ("-n $(TEST_WORKERS)", ""),
    ("-n $(TEST_WORKERS)", " # -n $(TEST_WORKERS)"),
    ("\t" + COMMAND, "\t# " + COMMAND + "\n\t$(UV) run pytest"),
    ("TEST_WORKERS ?= 4", "# TEST_WORKERS ?= 4"),
    ("TEST_WORKERS ?= 4", ""),                             # set nowhere in the file
    ("TEST_WORKERS ?= 4", "TEST_WORKERS ?= $(shell nproc)"),
    ("TEST_WORKERS ?= 4", "TEST_WORKERS != nproc"),
    ("TEST_WORKERS ?= 4", "TEST_WORKERS ?= $(CORES)"),
    ("TEST_WORKERS ?= 4", "ifdef CI\nTEST_WORKERS = 4\nendif"),
    ("TEST_WORKERS ?= 4", "TEST_WORKERS ?= 0\nTEST_WORKERS ?= 4"),    # the first default holds
    ("TEST_WORKERS ?= 4", "TEST_WORKERS ?= 4\ntest: TEST_WORKERS = 0"),
    ("TEST_WORKERS ?= 4", "define TEST_WORKERS\n4\nendef"),
    ("test:  ## Run", "test-fast:  ## Run"),                # another target's recipe
    ("clean:  ##", "test:\n\tpytest -q\n\nclean:  ##"),     # make runs the last recipe
    (COMMAND, COMMAND + "\n\tpytest -q -m serial"),        # some of its tests can't share the machine
    ("\t" + COMMAND, "ifdef CI\n\t" + COMMAND + "\nelse\n\tpytest -q\nendif"),
    (COMMAND, "@echo " + COMMAND),
    (COMMAND, "$(MAKE) unit"),
    (COMMAND, COMMAND + "\n\t$(MAKE) test-serial"),          # what that make runs isn't in this recipe
    (COMMAND, "cd web && " + COMMAND),                       # another suite's
    (COMMAND, "(cd web; " + COMMAND + ")"),
    ("test:  ## Run", "unit:\n\tpytest -q -m serial\n\ntest: unit  ## Run"),       # a target it needs runs first
    ("test:  ## Run", "test::\n\tpytest -q -m serial\n\ntest::  ## Run"),        # make runs every `test::`
    ("test:  ## Run", "test: " + " ".join(f"t{n}" for n in range(20)) + "  ## Run"),  # more than we follow
])
def test_a_makefile_that_does_not_settle_it_is_no_split(project, set_limits, old: str, new: str) -> None:
    set_limits({"validate.test_workers": 6})
    root, python = project(CI)
    assert old in MAKEFILE
    (root / "Makefile").write_text(MAKEFILE.replace(old, new), encoding="utf-8")
    assert validator.parallel_args(root, python) == []


def test_a_makefile_is_read_bounded_as_a_plain_file_and_never_run(project, set_limits, monkeypatch) -> None:
    import os
    import time

    set_limits({"validate.test_workers": 6})
    root, python = project(CI)
    ran = root / "ran"
    monkeypatch.setattr(validator, "proc_run", lambda *a, **k: pytest.fail("a command ran"))
    make = root / "Makefile"
    make.write_text(f"X := $(shell touch {ran})\n" + MAKEFILE, encoding="utf-8")
    assert validator.parallel_args(root, python) == ["-n", "6"] and not ran.exists()

    make.write_text(MAKEFILE + "#" * validator.MAKEFILE_MAX_BYTES, encoding="utf-8")
    assert validator.parallel_args(root, python) == []

    make.rename(root / "elsewhere")
    (root / "elsewhere").write_text(MAKEFILE, encoding="utf-8")
    make.symlink_to(root / "elsewhere")
    assert validator.parallel_args(root, python) == []
    make.unlink()
    os.mkfifo(make)  # opened without O_NONBLOCK, this waits for a writer for ever
    assert validator.parallel_args(root, python) == []
    make.unlink()
    make.mkdir()
    fds = len(os.listdir("/proc/self/fd"))
    assert validator.parallel_args(root, python) == []
    assert len(os.listdir("/proc/self/fd")) == fds
    make.rmdir()

    fill = validator.MAKEFILE_MAX_BYTES - 200
    for text in ("export " * (fill // 7), "a" * fill, "test:\n\t" + "pytest -n " * (fill // 10),
                 f"A = {'x' * 100}\ntest:\n" + ("\t" + "$(A)" * 900 + "\n") * (fill // 3602), "test:" * (fill // 5),
                 "test:\n\t" + "$(" * (fill // 2), "a " * (fill // 2) + ":"):
        make.write_text(text, encoding="utf-8")
        t0 = time.monotonic()
        assert validator.parallel_args(root, python) == []
        assert time.monotonic() - t0 < 2, text[:40]


# ── `test-workers` passed to a reusable workflow ────────────────────────────────────────────────────────────

CALLER = """name: CI
on: [push]
jobs:
  python:
    uses: smk762/argus-ci/.github/workflows/python-ci.yml@v1.5.0
    with:
      test-extras: dev
      test-workers: 4
"""


def _workflow(root: Path, text: str) -> None:
    (root / ".github" / "workflows" / "tests.yml").write_text(text, encoding="utf-8")


@pytest.mark.parametrize("old,new", [("", ""), ("workers: 4", "workers: '4'  # a runner has 4 cores"),
                                     ("@v1.5.0", "@v1.5.0  # pinned"), ("smk762/argus-ci/", "./"),
                                     ("test-workers: 4\n", "test-workers: 1\n    secrets: inherit\n")])
def test_test_workers_passed_to_a_reusable_workflow_is_a_split(project, set_limits, old: str, new: str) -> None:
    set_limits({"validate.test_workers": 6})
    root, python = project(CI)
    _workflow(root, CALLER.replace(old, new) if old else CALLER)
    assert validator.parallel_args(root, python) == ["-n", "6"]


@pytest.mark.parametrize("text", [
    CALLER.replace("workers: 4", "workers: 0"),
    CALLER.replace("test-workers", "# test-workers"),
    CALLER.replace("workers: 4", "workers: ${{ vars.WORKERS }}"),
    CALLER.replace("    with:", "    env:"),
    # the reusable workflow itself: it declares the input, and its own default is off
    "on:\n  workflow_call:\n    inputs:\n      test-workers:\n        type: number\n        default: 0\n"
    "jobs:\n  t:\n    steps:\n      - run: uv run pytest \"$@\"\n",
    # a step's input to an action, not a job's to a workflow
    "jobs:\n  t:\n    steps:\n      - uses: actions/some-action@v1\n        with:\n          test-workers: 4\n",
])
def test_test_workers_of_zero_or_passed_to_no_workflow_is_no_split(project, set_limits, text: str) -> None:
    set_limits({"validate.test_workers": 6})
    root, python = project(CI)
    _workflow(root, text)
    assert validator.parallel_args(root, python) == []


# ── a failure that comes from the split alone ───────────────────────────────────────────────────────────────

SPLIT = "bool(os.environ.get('PYTEST_XDIST_WORKER'))"
# Its leftovers reach no other test in a split run, as when the two land on different workers.
LEAVES = f"import os\n\ndef test_leaves():\n    if not {SPLIT}:\n        os.environ['LEFT'] = '1'\n"
NEEDS = "import os\n\ndef test_needs(): assert ({ok}) and ({lucky} or os.environ.get('LEFT'))\n"
FAILS_SPLIT, LUCKY = NEEDS.format(ok=1, lucky=0), NEEDS.format(ok=1, lucky=SPLIT)
A, B = "tests/test_a.py", "tests/test_b.py"


def test_a_test_leaning_on_another_file_is_not_charged_to_a_good_patch(tmp_path: Path, monkeypatch) -> None:
    """Split, it passed on the base tree by luck of the draw and failed with the patch. In its file alone it fails on
    both, so only the whole suite in one process tells."""
    res, seen = _judge(tmp_path, monkeypatch, ["-n", "2"], {"test_a.py": LEAVES, "test_b.py": FAILS_SPLIT},
                       {"test_a.py": LEAVES, "test_b.py": LUCKY})
    assert res.passed, res.raw_output
    assert res.base_failures == {".": {"flaky": [f"{B}::test_needs"]}}
    assert seen == [("patched", [], True), ("base", [], True), ("patched", [B], False), ("base", [B], False),
                    ("patched", [f"{B}::test_needs"], False), ("patched", [], False)]


def test_a_test_its_own_file_spoils_is_not_charged_to_a_good_patch(tmp_path: Path, monkeypatch) -> None:
    """Split, the two landed on different workers on the base tree and on one with the patch. In one process the file
    fails on both trees, and so does the whole suite: only the test by itself tells."""
    test = ("import os\n\ndef test_spoils():\n    if {together} or not " + SPLIT + ":\n        os.environ['DIRTY'] = '1'\n\n"
            "def test_clean(): assert not os.environ.get('DIRTY')\n")
    res, seen = _judge(tmp_path, monkeypatch, ["-n", "1"], {"test_a.py": test.format(together=1)},
                       {"test_a.py": test.format(together=0)})
    assert res.passed and res.base_failures == {".": {"flaky": [f"{A}::test_clean"]}}, res.raw_output
    assert seen[-1] == ("patched", [f"{A}::test_clean"], False) and ("patched", [], False) not in seen


def test_judging_a_split_runs_failures_takes_no_longer_than_two_runs(tmp_path: Path, monkeypatch) -> None:
    """With the patched run that is three, which is as long as a client waits (validate_client.request_timeout_s)."""
    now, given = [0.0], []
    out = f"FAILED {B}::test_needs - x\n1 failed, 9 passed in 9.0s\n"

    def run(root, python, timeout_s, only=None, *, serial=False):
        given.append(timeout_s)
        now[0] += min(timeout_s, 70)
        passed = Path(root).name == "base" and not only
        return "ran", ValidationResult(passed=passed, tool="pytest", duration_ms=1, errors=[],
                                       raw_output="10 passed in 9.0s\n" if passed else out)

    monkeypatch.setattr(validator, "_run_project_tests", run)
    monkeypatch.setattr(validator, "time", SimpleNamespace(monotonic=lambda: now[0]))
    res, _ = _judge(tmp_path, monkeypatch, ["-n", "2"], {"test_b.py": FAILS_SPLIT}, {"test_b.py": LUCKY}, timeout_s=100)
    assert not res.passed and given == [100, 100, 100, 60, 1, 1]


def test_a_test_leaning_on_its_own_file_is_cleared_without_a_whole_run(tmp_path: Path, monkeypatch) -> None:
    """A new test file, so the base tree has nothing to say about it."""
    res, seen = _judge(tmp_path, monkeypatch, ["-n", "2"], {"test_a.py": LEAVES + FAILS_SPLIT},
                       {"test_c.py": "def test_c(): pass\n"})
    assert res.passed and res.base_failures == {".": {"flaky": [f"{A}::test_needs"]}}, res.raw_output
    assert ("patched", [A], False) in seen and ("patched", [], False) not in seen


def test_a_failure_the_patch_causes_still_fails_without_a_whole_run(tmp_path: Path, monkeypatch) -> None:
    ok = "def test_x(): assert {}\n"
    res, seen = _judge(tmp_path, monkeypatch, ["-n", "2"], {"test_a.py": ok.format(0)}, {"test_a.py": ok.format(1)})
    assert not res.passed and f"new failures from this patch: {A}::test_x" in res.raw_output
    assert seen[2:] == [("patched", [A], False), ("base", [A], False)]


def test_a_base_failure_the_split_caused_excuses_nothing(tmp_path: Path, monkeypatch) -> None:
    """The split fails the test on the base tree, where it passes in one process; the patch really breaks it."""
    base = {"test_a.py": LEAVES + FAILS_SPLIT}
    broken = {"test_a.py": LEAVES + NEEDS.format(ok=0, lucky=0)}
    res, _ = _judge(tmp_path, monkeypatch, ["-n", "2"], broken, base)
    assert not res.passed and f"new failures from this patch: {A}::test_needs" in res.raw_output
    res, _ = _judge(tmp_path, monkeypatch, ["-n", "2"], base, base)
    assert res.passed, res.raw_output  # the same failure, and nothing broken


def test_a_base_failure_only_its_file_alone_shows_excuses_nothing(tmp_path: Path, monkeypatch) -> None:
    """It leans on another file, so split or in its own file it fails on the base tree whatever the patch does. The
    whole base suite in one process passes it, and is run once for a base commit."""
    from auditor import validate_base_cache

    monkeypatch.setattr(validate_base_cache, "env_identity", lambda python: "env")
    kept = validate_base_cache.BaseRuns(tmp_path / "kept", "demo", "a" * 40)
    base = {"test_a.py": LEAVES, "test_b.py": FAILS_SPLIT}
    broken = {"test_a.py": LEAVES, "test_b.py": NEEDS.format(ok=0, lucky=0)}
    res, seen = _judge(tmp_path, monkeypatch, ["-n", "2"], broken, base, kept=kept)
    assert not res.passed and f"new failures from this patch: {B}::test_needs" in res.raw_output
    assert seen.count(("base", [], False)) == 1
    res, seen = _judge(tmp_path, monkeypatch, ["-n", "2"], base, base, kept=kept)
    assert res.passed, res.raw_output  # the split's failure, and nothing broken
    assert not any(tree == "base" and not only for tree, only, _ in seen)
    fails = {"test_a.py": "def test_x(): assert 0\n"}
    res, seen = _judge(tmp_path / "fails", monkeypatch, ["-n", "2"], fails, fails)
    assert res.passed and res.base_failures == {".": {"failed": [f"{A}::test_x"]}}, res.raw_output


@pytest.mark.parametrize("other", [A, B])
def test_a_repo_that_stops_at_its_first_failure_hides_no_break(tmp_path: Path, monkeypatch, other: str) -> None:
    """``-x`` in the repo's own options: the run that judges a break must get past the failure the base tree has."""
    old, x = "def test_old(): assert 0\n", "def test_x(): assert {}\n"
    real = validator._run_project_tests

    def whole(root, python, timeout_s, only=None, *, serial=False):
        # which failures the split runs reach before they stop is luck: here, all of them
        ini = Path(root) / "pyproject.toml"
        text = ini.read_text(encoding="utf-8")
        ini.write_text(text if only or serial else text.replace("-x", ""), encoding="utf-8")
        try:
            return real(root, python, timeout_s, only, serial=serial)
        finally:
            ini.write_text(text, encoding="utf-8")
    monkeypatch.setattr(validator, "_run_project_tests", whole)
    name = Path(other).name

    def files(ok: int) -> dict[str, str]:
        return {"test_a.py": old + x.format(ok)} if other == A else {"test_a.py": old, name: x.format(ok)}
    res, _ = _judge(tmp_path / "bad", monkeypatch, ["-n", "2"], files(0), files(1), addopts="-x")
    assert not res.passed and f"new failures from this patch: {other}::test_x\n" in res.raw_output
    res, _ = _judge(tmp_path / "good", monkeypatch, ["-n", "2"], files(0), files(0), addopts="-x")
    assert res.passed and res.base_failures == {".": {"failed": sorted([f"{A}::test_old", f"{other}::test_x"])}}


def test_a_test_with_a_new_id_each_run_is_not_cleared_by_failing_under_another(tmp_path: Path, monkeypatch) -> None:
    test = ("import os, pytest, random\n\n@pytest.mark.parametrize('n', [random.randint(1, 10**9)])\n"
            "def test_n(n): assert {}\n")
    # one worker, so the workers agree on what they collected
    res, _ = _judge(tmp_path / "bad", monkeypatch, ["-n", "1"], {"test_a.py": test.format(0)}, {"test_a.py": test.format(1)})
    assert not res.passed and f"new failures from this patch: {A}::test_n[" in res.raw_output
    lucky = test.format(f"not {SPLIT}")  # fails only where split, and passes in one process
    res, _ = _judge(tmp_path / "good", monkeypatch, ["-n", "1"], {"test_a.py": lucky}, {"test_a.py": test.format(1)})
    assert res.passed, res.raw_output


@pytest.mark.parametrize("keep", [False, True])
def test_base_failures_too_slow_to_run_again_in_one_process_are_not_charged(tmp_path: Path, monkeypatch, keep: bool) -> None:
    from auditor import validate_base_cache

    monkeypatch.setattr(validate_base_cache, "env_identity", lambda python: "env")
    kept = validate_base_cache.BaseRuns(tmp_path / "kept", "demo", "a" * 40) if keep else None
    real = validator._run_project_tests

    def slow(root, python, timeout_s, only=None, *, serial=False):
        if serial or only and Path(root).name == "base":
            return "ran", ValidationResult(passed=False, tool="pytest", duration_ms=1, errors=["tests timed out after 1s"],
                                           raw_output="")
        return real(root, python, timeout_s, only)
    monkeypatch.setattr(validator, "_run_project_tests", slow)
    x = "def test_x(): assert {}\n"
    base = {"test_a.py": x.format(0), "test_b.py": x.format(1)}
    for _ in range(2):  # the second reads the kept base run
        res, _ = _judge(tmp_path / "good", monkeypatch, ["-n", "2"], base, base, kept=kept)
        assert res.passed and res.base_failures == {".": {"failed": [f"{A}::test_x"]}}, res.raw_output
    res, _ = _judge(tmp_path / "bad", monkeypatch, ["-n", "2"], {**base, "test_b.py": x.format(0)}, base, kept=kept)
    assert not res.passed and f"new failures from this patch: {B}::test_x\n" in res.raw_output


def test_a_base_suite_too_slow_for_one_process_still_sets_its_failures_aside(tmp_path: Path, monkeypatch) -> None:
    real = validator._run_project_tests

    def slow(root, python, timeout_s, only=None, *, serial=False):
        if serial:
            return "ran", ValidationResult(passed=False, tool="pytest", duration_ms=1, errors=["tests timed out after 1s"],
                                           raw_output="")
        return real(root, python, timeout_s, only)
    monkeypatch.setattr(validator, "_run_project_tests", slow)
    x = "def test_x(): assert {}\n"
    base = {"test_a.py": x.format(0), "test_b.py": x.format(1)}
    res, _ = _judge(tmp_path / "good", monkeypatch, ["-n", "2"], base, base)
    assert res.passed and res.base_failures == {".": {"failed": [f"{A}::test_x"]}}, res.raw_output
    res, _ = _judge(tmp_path / "bad", monkeypatch, ["-n", "2"], {**base, "test_b.py": x.format(0)}, base)
    assert not res.passed and f"new failures from this patch: {B}::test_x\n" in res.raw_output


@pytest.mark.parametrize("unloadable", ["import a_module_the_env_lacks\n", "raise RuntimeError\n"])
def test_a_file_no_tree_can_load_is_not_charged_and_hides_no_other_failure(tmp_path: Path, monkeypatch, unloadable: str) -> None:
    """A split run goes on past it, so the runs in one process that judge its failures must too."""
    x = "def test_x(): assert {}\n"
    base = {"test_a.py": unloadable, "test_b.py": x.format(0), "test_c.py": x.format(1)}
    res, _ = _judge(tmp_path / "good", monkeypatch, ["-n", "2"], base, base)
    assert res.passed and res.base_failures == {".": {"errored": [A], "failed": [f"{B}::test_x"]}}, res.raw_output
    res, _ = _judge(tmp_path / "bad", monkeypatch, ["-n", "2"], {**base, "test_c.py": x.format(0)}, base)
    assert not res.passed and "new failures from this patch: tests/test_c.py::test_x\n" in res.raw_output


def test_workers_that_collect_different_tests_fall_back_to_one_process(tmp_path: Path, monkeypatch) -> None:
    """xdist then runs no test and reports a worker (``ERROR gw0``) as the failure, on both trees: read as a failure
    the base has too, it passed a patch none of whose tests ran."""
    test = ("import os, pytest\n\n@pytest.mark.parametrize('w', [os.environ.get('PYTEST_XDIST_WORKER', 'main')])\n"
            "def test_w(w): assert {}\n")
    res, _ = _judge(tmp_path, monkeypatch, ["-n", "2"], {"test_a.py": test.format(0)}, {"test_a.py": test.format(1)})
    assert not res.passed and f"new failures from this patch: {A}::test_w[main]" in res.raw_output
    res, seen = _judge(tmp_path, monkeypatch, ["-n", "2"], {"test_a.py": test.format(1)}, {"test_a.py": test.format(1)})
    assert res.passed and res.tests["passed"] == 1 and seen == [("patched", [], True), ("patched", [], False)]


def test_a_run_in_one_process_is_one_where_the_repos_own_pytest_options_split(tmp_path: Path, monkeypatch) -> None:
    """``addopts = -n 2``: a run given no ``-n`` splits too, so it neither ran a suite whose workers disagree nor
    cleared a test that needs its file in one process."""
    test = ("import os, pytest\n\n@pytest.mark.parametrize('w', [os.environ.get('PYTEST_XDIST_WORKER', 'main')])\n"
            "def test_w(w): assert {}\n")
    for n, (ok, passed) in enumerate(((1, True), (0, False))):
        res, _ = _judge(tmp_path / str(n), monkeypatch, ["-n", "2"], {"test_a.py": test.format(ok)},
                        {"test_a.py": test.format(1)}, addopts="-n 2")
        assert res.passed is passed and res.tests["passed"] == ok, res.raw_output
    res, _ = _judge(tmp_path / "leans", monkeypatch, ["-n", "2"], {"test_a.py": LEAVES + FAILS_SPLIT},
                    {"test_a.py": LEAVES + LUCKY}, addopts="-n 2")
    assert res.passed, res.raw_output
