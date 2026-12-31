"""validate_patch splits a suite across pytest-xdist workers only for a repo named in ``validate.split_repos`` whose own
CI splits it too (validator.parallel_args), and a failure that comes from the split alone decides nothing."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from auditor import netns, validator, yamlio
from auditor.config import RepoConfig
from auditor.contracts import ValidationResult


@pytest.fixture
def project(tmp_path: Path):
    """The repo ``demo`` under validation, whose CI runs *run*, and a test env with pytest-xdist."""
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
    named = validator.VALIDATED_REPO.set("demo")
    yield make
    validator.VALIDATED_REPO.reset(named)


LISTED = {"validate.test_workers": 6, "validate.split_repos": ["demo"]}


@pytest.mark.parametrize("run", ["pytest -q -n auto", "python -m pytest -n4 tests", "pytest --numprocesses=logical"])
def test_a_suite_ci_splits_is_split_across_our_own_worker_count(project, set_limits, run: str) -> None:
    set_limits(LISTED)
    assert validator.parallel_args(*project(run)) == ["-n", "6"]


@pytest.mark.parametrize("run", ["pytest -q", "pytest --no-header -q", "pytest -n 0", "pytest -q  # not -n auto yet",
                                 "echo -n auto"])
def test_a_suite_ci_runs_in_one_process_stays_in_one(project, set_limits, run: str) -> None:
    set_limits(LISTED)
    assert validator.parallel_args(*project(run)) == []


def test_no_split_without_xdist_in_the_env_or_with_one_worker(project, set_limits) -> None:
    root, python = project("pytest -n auto", xdist=False)
    set_limits(LISTED)
    assert validator.parallel_args(root, python) == []
    (python.parent.parent / "lib" / "python3.12" / "site-packages" / "xdist").mkdir()
    (python.parent.parent / "lib" / "python3.12" / "site-packages" / "xdist" / "__init__.py").touch()
    assert validator.parallel_args(root, python) == ["-n", "6"]
    set_limits({**LISTED, "validate.test_workers": 1})
    assert validator.parallel_args(root, python) == []


def _judge(tmp_path: Path, monkeypatch, args: list[str] | None, patched: dict[str, str], base: dict[str, str],
           timeout_s: int = 120, addopts: str = "", kept=None):
    """validate_patch_tree of the test files *patched* over *base*, its suites run with *args* (None: as the limits
    say, in a repo whose CI splits); the result and each pytest run as (tree, what it was limited to, split or not)."""
    for name, files in (("patched", patched), ("base", base)):
        tree = tmp_path / name
        (tree / "tests").mkdir(parents=True, exist_ok=True)
        (tree / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0'\n[tool.pytest.ini_options]\n"
                                             f"addopts = '{addopts}'\n", encoding="utf-8")
        (tree / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
        (tree / ".github" / "workflows" / "t.yml").write_text("run: pytest -n auto\n", encoding="utf-8")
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
    if args is not None:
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


def test_only_a_listed_repo_is_split(tmp_path: Path, monkeypatch, set_limits) -> None:
    """The name is the validated repo's own (validate_patch_tree). An unlisted one runs in one process, its reruns take
    the failed tests alone, and each run has its whole limit."""
    ok = {"test_a.py": "def test_x(): assert 1\n"}
    fails = {"test_a.py": "def test_x(): assert 0\n"}
    set_limits(LISTED)
    _, seen = _judge(tmp_path / "listed", monkeypatch, None, fails, ok)
    assert seen[:2] == [("patched", [], True), ("base", ["tests/test_a.py"], False)]
    limits: list[float] = []
    real = validator.proc_run
    monkeypatch.setattr(validator, "proc_run", lambda cmd, **kw: (limits.append(kw["timeout"]), real(cmd, **kw))[1])
    for n, names in enumerate((["another"], [])):
        set_limits({**LISTED, "validate.split_repos": names})
        res, seen = _judge(tmp_path / str(n), monkeypatch, None, fails, ok)
        assert not res.passed and seen == [("patched", [], False), ("base", [], False),
                                           ("patched", ["tests/test_a.py::test_x"], False)]
    assert set(limits) == {120}


def test_a_rerun_of_suspects_stays_serial(tmp_path: Path, monkeypatch) -> None:
    """The rerun decides whether a failure is a flake: it must not share the machine with other workers."""
    _, seen = _validate(tmp_path, monkeypatch, ["-n", "2"])
    assert [run[:2] for run in seen if run[2]] == [("patched", [])]
    assert [only for _, only, split in seen if not split] == [["tests/test_s.py"]] * 3


def test_a_split_runs_failures_and_counts_read_like_a_serial_runs(tmp_path: Path, monkeypatch) -> None:
    serial, split = (_validate(tmp_path, monkeypatch, args)[0] for args in ([], ["-n", "2"]))
    assert serial.tests == split.tests and serial.tests["passed"] == 1 and serial.tests["failed"] == 1
    for res in (serial, split):
        assert not res.passed and "new failures from this patch: tests/test_s.py::test_bad" in res.raw_output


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
    assert seen == [("patched", [], True), ("base", [B], False), ("base", [], True), ("patched", [B], False), ("base", [B], False),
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
    timeout_s = 100
    res, _ = _judge(tmp_path, monkeypatch, ["-n", "2"], {"test_b.py": FAILS_SPLIT}, {"test_b.py": LUCKY}, timeout_s=timeout_s)
    assert not res.passed and given == [100, 100, 100, 60, 1, 1, 1]
    assert now[0] <= 3 * timeout_s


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
    assert seen[1:] == [("base", [A], False), ("patched", [A], False), ("base", [A], False)]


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
                                           raw_output="", timed_out=True)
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
                                           raw_output="", timed_out=True)
        return real(root, python, timeout_s, only)
    monkeypatch.setattr(validator, "_run_project_tests", slow)
    x = "def test_x(): assert {}\n"
    base = {"test_a.py": x.format(0), "test_b.py": x.format(1)}
    res, _ = _judge(tmp_path / "good", monkeypatch, ["-n", "2"], base, base)
    assert res.passed and res.base_failures == {".": {"failed": [f"{A}::test_x"]}}, res.raw_output
    res, _ = _judge(tmp_path / "bad", monkeypatch, ["-n", "2"], {**base, "test_b.py": x.format(0)}, base)
    assert not res.passed and f"new failures from this patch: {B}::test_x\n" in res.raw_output


def test_a_base_suite_that_keeps_running_out_of_time_is_not_started_again(tmp_path: Path, monkeypatch) -> None:
    """The verdict is the same without it. More time, a day's wait, or one timeout only: it is started."""
    from auditor import validate_base_cache

    monkeypatch.setattr(validate_base_cache, "env_identity", lambda python: "env")
    kept = validate_base_cache.BaseRuns(tmp_path / "kept", "demo", "a" * 40)
    real = validator._run_project_tests
    whole: list[str] = []

    def slow(root, python, timeout_s, only=None, *, serial=False):
        if serial:
            whole.append(Path(root).name)
            return "ran", ValidationResult(passed=False, tool="pytest", duration_ms=1, errors=["tests timed out after 1s"],
                                           raw_output="", timed_out=True)
        return real(root, python, timeout_s, only)
    monkeypatch.setattr(validator, "_run_project_tests", slow)
    x = "def test_x(): assert {}\n"
    base = {"test_a.py": x.format(0), "test_b.py": x.format(1)}

    def good() -> tuple[int, bool]:
        whole.clear()
        res, _ = _judge(tmp_path / "good", monkeypatch, ["-n", "2"], base, base, kept=kept)
        assert res.passed and res.base_failures == {".": {"failed": [f"{A}::test_x"]}}, res.raw_output
        return whole.count("base"), "lately ran out of time on this commit twice" in f"{res}"
    assert [good() for _ in range(4)] == [(1, False), (1, False), (0, True), (0, True)] and kept.skipped == 2
    res, _ = _judge(tmp_path / "bad", monkeypatch, ["-n", "2"], {**base, "test_b.py": x.format(0)}, base, kept=kept)
    assert not res.passed and f"new failures from this patch: {B}::test_x\n" in res.raw_output
    note = next((tmp_path / "kept").glob("*.timeouts.json"))
    data = json.loads(note.read_text(encoding="utf-8"))
    for change in ({"limit_s": 1}, {"at": int(time.time()) - validate_base_cache.TIMEOUT_AGE_S - 1}):
        note.write_text(json.dumps({**data, "runs": [{**r, **change} for r in data["runs"]]}), encoding="utf-8")
        assert good() == (1, False)


def test_a_base_suite_that_finished_is_not_noted_as_timed_out(tmp_path: Path, monkeypatch) -> None:
    """A test of its own says "timed out", and its output can't be read whole."""
    from auditor import validate_base_cache

    monkeypatch.setattr(validate_base_cache, "env_identity", lambda python: "env")
    kept = validate_base_cache.BaseRuns(tmp_path / "kept", "demo", "a" * 40)
    real = validator._run_project_tests

    def cut_off(root, python, timeout_s, only=None, *, serial=False):
        if serial:
            tail = "E  TimeoutError: request timed out"
            return "ran", ValidationResult(passed=False, tool="pytest", duration_ms=1, errors=[tail], raw_output=tail)
        return real(root, python, timeout_s, only)
    monkeypatch.setattr(validator, "_run_project_tests", cut_off)
    base = {"test_a.py": "def test_x(): assert 0\n"}
    for _ in range(3):
        assert _judge(tmp_path / "r", monkeypatch, ["-n", "2"], base, base, kept=kept)[0].passed
    assert kept.skipped == 0 and not list((tmp_path / "kept").glob("*.timeouts.json"))


@pytest.mark.parametrize("limit_s,body", [(3, "import time; time.sleep(60)"),
                                          (60, "raise TimeoutError('timed out after 3s')")], ids=["killed", "says-so"])
def test_only_a_run_killed_at_its_limit_is_marked_timed_out(tmp_path: Path, monkeypatch, limit_s: int, body: str) -> None:
    (tmp_path / "test_a.py").write_text(f"def test_x():\n    {body}\n", encoding="utf-8")
    killed = limit_s == 3
    # Both runs under the same policy: set before the first one, not between the two.
    monkeypatch.setenv(netns.MODE_ENV, netns.ALLOW)
    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ALLOW)
    _, res = validator._run_project_tests(tmp_path, Path(sys.executable), limit_s)
    mod, tools = tmp_path / "mod", tmp_path / "bin"  # a Go module, tested by a stand-in for go
    mod.mkdir()
    tools.mkdir()
    (mod / "go.mod").write_text("module m\n", encoding="utf-8")
    (tools / "go").write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    (tools / "go").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    ran = validator.validate_repo(RepoConfig(name="m", path=str(mod)), path_override=mod, timeout_s=limit_s)
    assert ran.tool == "go_test"
    for got in (res, ran):
        assert not got.passed and "timed out after 3s" in got.errors[0] and got.timed_out is killed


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


def test_a_skip_reason_naming_an_import_error_does_not_stop_the_one_process_rerun(tmp_path: Path, monkeypatch) -> None:
    """The skip summary is in the split run's output: read as a missing module, it left the run at the workers'
    disagreement, with no test run."""
    test = ("import os, pytest\n\n@pytest.mark.parametrize('w', [os.environ.get('PYTEST_XDIST_WORKER', 'main')])\n"
            "def test_w(w): assert {}\n")
    skips = "import pytest\npytest.skip('optional backend: ImportError', allow_module_level=True)\n"
    res, seen = _judge(tmp_path, monkeypatch, ["-n", "2"], {"test_a.py": test.format(1), "test_s.py": skips},
                       {"test_a.py": test.format(1), "test_s.py": skips})
    assert res.passed and res.tests["passed"] == 1, res.raw_output
    assert seen == [("patched", [], True), ("patched", [], False)]


def test_workers_that_disagree_where_a_module_is_missing_are_an_env_gap(tmp_path: Path, monkeypatch) -> None:
    """In one process that file stops the run, and the project gets lint only. Run on past it, the patch passed."""
    files = {"test_a.py": "import a_module_the_env_lacks\n",
             "test_b.py": "import os, pytest\n\n@pytest.mark.parametrize('w', [os.environ.get('PYTEST_XDIST_WORKER')])\n"
                          "def test_w(w): pass\n"}
    for name, args in (("split", ["-n", "2"]), ("one", [])):
        res, seen = _judge(tmp_path / name, monkeypatch, args, files, files)
        assert res.tool == "lint_only" and len(seen) == 1, res.raw_output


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


def test_the_base_suite_is_not_run_when_the_base_passes_the_files_the_patch_fails(tmp_path: Path, monkeypatch) -> None:
    ok, bad = "def test_x(): assert 1\n", "def test_x(): assert 0\n"
    res, seen = _judge(tmp_path, monkeypatch, ["-n", "2"], {"test_a.py": bad, "test_b.py": ok},
                       {"test_a.py": ok, "test_b.py": ok})
    assert not res.passed and "new failures from this patch: tests/test_a.py::test_x" in res.raw_output
    assert ("base", [A], False) in seen and all(set(only) <= {A} for tree, only, _ in seen if tree == "base")


def test_a_failure_the_base_shares_still_gets_the_whole_base_suite(tmp_path: Path, monkeypatch) -> None:
    ok, bad = "def test_x(): assert 1\n", "def test_x(): assert 0\n"
    res, seen = _judge(tmp_path, monkeypatch, ["-n", "2"], {"test_a.py": bad, "test_b.py": ok},
                       {"test_a.py": bad, "test_b.py": ok})
    assert res.passed and ("base", [], True) in seen


def test_a_test_new_in_the_patch_needs_no_base_run(tmp_path: Path, monkeypatch) -> None:
    ok, bad = "def test_x(): assert 1\n", "def test_x(): assert 0\n"
    res, seen = _judge(tmp_path, monkeypatch, ["-n", "2"], {"test_a.py": ok, "test_b.py": bad}, {"test_a.py": ok})
    assert not res.passed and not [run for run in seen if run[0] == "base"]


# ── the files that run before the whole suite (validate.first_tests) ────────────────────────────────────────

FIRST = {"validate.first_tests": ["demo:tests/test_a.py", "another:tests/test_b.py", "demo:tests/test_gone.py"]}
PASSES, BREAKS = "def test_x(): assert 1\n", "def test_x(): assert 0\n"


def test_a_patch_that_breaks_a_first_test_never_runs_the_whole_suite(tmp_path: Path, monkeypatch, set_limits) -> None:
    set_limits(FIRST)
    res, seen = _judge(tmp_path, monkeypatch, [], {"test_a.py": BREAKS, "test_b.py": PASSES},
                       {"test_a.py": PASSES, "test_b.py": PASSES})
    assert not res.passed and "new failures from this patch: tests/test_a.py::test_x" in res.raw_output
    assert seen and all(only for _, only, _ in seen), "the whole suite ran"
    assert res.stopped_first
    assert any("the rest of the suite was not run" in e for e in res.errors)  # the agent must see it


@pytest.mark.parametrize("first, base_first", [
    (BREAKS, "import time\n\ndef test_x():\n    time.sleep(30)\n    assert 0\n"),  # red on the base, too slow to show it
    ("import pathlib, time\n\ndef test_x():\n    f = pathlib.Path(__file__).with_suffix('.ran')\n    if f.exists():\n"
     "        time.sleep(30)\n    f.touch()\n    assert 0\n", PASSES),  # the second run never finishes
])
def test_a_first_test_run_cut_short_runs_the_whole_suite(tmp_path: Path, monkeypatch, set_limits, first: str,
                                                         base_first: str) -> None:
    set_limits(FIRST)
    res, seen = _judge(tmp_path, monkeypatch, [], {"test_a.py": first}, {"test_a.py": base_first}, timeout_s=5)
    assert ("patched", [], False) in seen and not res.stopped_first


@pytest.mark.parametrize("first, base_first", [
    (PASSES, PASSES),  # the patch keeps it green
    (BREAKS, BREAKS),  # it is red without the patch too: not the patch's
    ("import pathlib\n\ndef test_x():\n    f = pathlib.Path(__file__).with_suffix('.ran')\n    ran = f.exists()\n"
     "    f.touch()\n    assert ran\n", PASSES),  # a flake: it passes on the second run
])
def test_any_other_first_answer_runs_the_whole_suite(tmp_path: Path, monkeypatch, set_limits, first: str,
                                                     base_first: str) -> None:
    """A first run can only refuse: what it can't pin on the patch is left to the whole suite, which still fails the
    patch for what it breaks elsewhere."""
    set_limits(FIRST)
    res, seen = _judge(tmp_path, monkeypatch, [], {"test_a.py": first, "test_b.py": BREAKS},
                       {"test_a.py": base_first, "test_b.py": PASSES})
    assert ("patched", [], False) in seen
    assert not res.passed and "new failures from this patch: tests/test_b.py::test_x" in res.raw_output


def test_the_first_tests_named_in_our_limits_exist() -> None:
    repo = Path(__file__).resolve().parents[1]
    named = yamlio.safe_load((repo / "config" / "limits.yaml").read_text(encoding="utf-8"))["validate"]["first_tests"]
    ours = [entry.partition(":")[2] for entry in named if entry.startswith("ai-code-auditor:")]
    assert ours and all((repo / f).is_file() for f in ours)
