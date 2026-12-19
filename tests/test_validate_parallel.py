"""validate_patch splits a suite across pytest-xdist workers only where the repo's own CI does (validator.parallel_args)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from auditor import validator
from auditor.config import RepoConfig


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


def _validate(tmp_path: Path, monkeypatch, args: list[str]):
    """validate_patch_tree of a patch that breaks one test and skips another, its suite run with *args*; the result
    and every pytest command it ran (patched run, base run, rerun of the new failure)."""
    test = "import pytest\n\ndef test_ok(): pass\n\ndef test_bad(): assert {ok}\n\n@pytest.mark.skip(reason='later')\ndef test_s(): pass\n"
    for name, ok in (("patched", 0), ("base", 1)):
        tree = tmp_path / name
        (tree / "tests").mkdir(parents=True, exist_ok=True)
        (tree / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0'\n", encoding="utf-8")
        (tree / "tests" / "test_s.py").write_text(test.format(ok=ok), encoding="utf-8")
    seen: list[list[str]] = []
    real = validator.proc_run

    def spy(cmd, **kw):
        if "pytest" in cmd:
            seen.append(cmd)
        return real(cmd, **kw)
    monkeypatch.setattr(validator, "proc_run", spy)
    monkeypatch.setattr(validator, "ensure_test_venv", lambda *a, **k: (Path(sys.executable), ""))
    monkeypatch.setattr(validator, "parallel_args", lambda root, python: args)
    res = validator.validate_patch_tree(RepoConfig(name="demo", path=str(tmp_path / "patched")), tmp_path / "patched",
                                        ["tests/test_s.py"], timeout_s=120, cache_dir=tmp_path / "cache",
                                        base_tree=lambda: tmp_path / "base")
    return res, seen


def test_a_rerun_of_suspects_stays_serial(tmp_path: Path, monkeypatch) -> None:
    """The rerun decides whether a failure is a flake: it must not share the machine with other workers."""
    _, seen = _validate(tmp_path, monkeypatch, ["-n", "2"])
    whole, reruns = [c for c in seen if "--" not in c], [c for c in seen if "--" in c]
    assert whole and all(c[-2:] == ["-n", "2"] for c in whole)
    assert reruns and all("-n" not in c for c in reruns)


def test_a_split_runs_failures_and_counts_read_like_a_serial_runs(tmp_path: Path, monkeypatch) -> None:
    serial, split = (_validate(tmp_path, monkeypatch, args)[0] for args in ([], ["-n", "2"]))
    assert serial.tests == split.tests and serial.tests["passed"] == 1 and serial.tests["failed"] == 1
    for res in (serial, split):
        assert not res.passed and "new failures from this patch: tests/test_s.py::test_bad" in res.raw_output
