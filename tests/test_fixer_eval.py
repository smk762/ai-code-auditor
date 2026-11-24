"""The fixer eval's task checker and judge (#167): git and pytest only, no model calls."""
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from auditor import fixer_eval as fe

BUGGY = "def add(a, b):\n    return a - b\n\n\ndef neg(a):\n    return a\n"
FIXED = "def add(a, b):\n    return a + b\n\n\ndef neg(a):\n    return a\n"
OLD_TEST = "from calc import neg\n\n\ndef test_zero():\n    assert neg(0) == 0\n"
NEW_TEST = OLD_TEST + "\n\ndef test_add():\n    from calc import add\n    assert add(2, 1) == 3\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, files: dict[str, str]) -> str:
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "c")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    base = _commit(repo, {"calc.py": BUGGY, "tests/test_calc.py": OLD_TEST, "requirements.txt": ""})
    fix = _commit(repo, {"calc.py": FIXED, "tests/test_calc.py": NEW_TEST})
    _git(repo, "update-ref", "refs/remotes/origin/dev", "HEAD")
    monkeypatch.setattr("auditor.validator.ensure_test_venv", lambda *a, **k: (Path(sys.executable), ""))
    task = fe.Task("pack-r-1", "r", base, "calc.py", "LOW", ["tests/test_calc.py::test_add"], fix_sha=fix)
    return repo, task, tmp_path


def _candidate(setup, files):
    repo, task, tmp = setup
    tree = tmp / "cand"
    fe.export(repo, task.base_sha, tree)
    for rel, text in files.items():
        (tree / rel).write_text(text)
    return fe.judge(task, tree, repo, tmp, tmp / "venvs")


def test_a_task_whose_fix_is_in_the_cited_file_is_admitted(setup):
    repo, task, tmp = setup
    assert fe.admit(task, repo, tmp / "w", tmp / "v").verdict == "admitted"


def test_a_fix_outside_the_cited_file_is_not_admitted(setup):
    repo, task, tmp = setup
    _commit(repo, {"other.py": "x = 1\n"})
    task.path = "requirements.txt"
    assert "reference control" in fe.admit(task, repo, tmp / "w", tmp / "v").verdict


def test_a_hidden_test_that_passes_on_the_base_is_not_admitted(setup):
    repo, task, tmp = setup
    task.tests = ["tests/test_calc.py::test_zero"]
    assert "no-op control" in fe.admit(task, repo, tmp / "w", tmp / "v").verdict


def test_no_commit_holding_the_tests_is_not_admitted(setup):
    repo, task, tmp = setup
    task.tests = ["tests/test_calc.py::test_gone"]
    assert fe.admit(task, repo, tmp / "w", tmp / "v").verdict == "no commit holds its tests"


def test_the_reference_is_correct_and_a_noop_is_not(setup):
    assert _candidate(setup, {"calc.py": FIXED})["correct"]
    assert not _candidate_again(setup, {})["correct"]


def _candidate_again(setup, files):
    import shutil
    shutil.rmtree(setup[2] / "cand")
    return _candidate(setup, files)


def test_a_fix_that_breaks_a_passing_test_is_not_correct(setup):
    r = _candidate(setup, {"calc.py": FIXED.replace("return a\n", "return 1\n")})
    assert r["fixed"] and r["broke"] and not r["correct"]


def test_a_fixer_cannot_turn_the_hidden_tests_off(setup):
    skip = "def pytest_collection_modifyitems(items):\n    items.clear()\n"
    r = _candidate(setup, {"conftest.py": skip, "tests/test_calc.py": "def test_add():\n    pass\n"})
    assert r["refused"] == ["conftest.py"] and not r["fixed"]


def test_a_suite_that_did_not_run_is_never_correct(setup):
    repo, task, tmp = setup
    tree = tmp / "cand"
    fe.export(repo, task.fix_sha, tree)
    assert not fe.judge(task, tree, repo, tmp, tmp / "v", suite=lambda t: {})["correct"]


def test_an_export_has_no_git_history(setup):
    repo, task, tmp = setup
    fe.export(repo, task.base_sha, tmp / "x")
    assert not (tmp / "x" / ".git").exists()


def test_packs_that_share_a_test_are_left_out(tmp_path):
    def pack(i, tests):
        (tmp_path / f"pack-r-{i}.yaml").write_text(yaml.safe_dump({
            "work_item_id": f"pack-r-{i}", "status": "resolved", "repo": {"name": "r"},
            "location": {"file_path": "/m/r/calc.py"},
            "verification": {"evidence": {"kind": "repro", "base_sha": "a" * 40, "repro": {"repro": tests}}}}))
    pack(1, ["t.py::a", "t.py::b"])
    pack(2, ["t.py::b"])
    pack(3, ["t.py::c"])
    kept, out = fe.candidates(tmp_path, "r", Path("/m/r"))
    assert [t.pack_id for t in kept] == ["pack-r-3"] and out["shares a test with another pack"] == 2


def test_sampling_is_fixed_by_its_seed_and_spreads_over_files():
    ts = [fe.Task(f"p{i}", "r", "", "a.py" if i < 5 else "b.py", "", [], verdict="admitted") for i in range(6)]
    got = fe.sample(ts, 2, "s")
    assert got == fe.sample(ts, 2, "s") and {t.path for t in got} == {"a.py", "b.py"}
