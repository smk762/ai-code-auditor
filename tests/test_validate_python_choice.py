"""#1484: a validate_patch request may run its tests on another Python its repo's CI tests (argus-curator: 3.12 and
3.13, while the image runs 3.13), so a fix for behaviour that only differs on the older one can carry a repro."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import agent_tokens, validator
from tests.test_evidence import FIX, NEW_TEST, _git
from tests.test_test_python import _proj

ARGUS_CI = """jobs:
  python:
    uses: smk762/argus-ci/.github/workflows/python-ci.yml@abc # v1.3.0
    with:
      python-versions: '["3.12", "3.13"]'
"""
MATRIX = """jobs:
  test:
    strategy:
      matrix:
        python-version: ["3.11", "3.12"]
    steps:
      - uses: actions/setup-python@abc
        with:
          python-version: ${{ matrix.python-version }}
"""
BLOCK = """jobs:
  test:
    strategy:
      matrix:
        python-version:
          - "3.10"
          - '3.13'
        os: [ubuntu-latest]
"""
PIN = """steps:
  - uses: actions/setup-python@abc
    with:
      python-version: "3.13.1"  # pinned
"""


def _workflow(root: Path, text: str, name: str = "ci.yml") -> Path:
    wf = root / ".github" / "workflows"
    wf.mkdir(parents=True, exist_ok=True)
    (wf / name).write_text(text)
    return root


@pytest.mark.parametrize(("text", "want"), [
    (ARGUS_CI, ["3.12", "3.13"]),   # argus-ci's list input, a JSON string
    (MATRIX, ["3.11", "3.12"]),     # a matrix list; the step's expression names none
    (BLOCK, ["3.10", "3.13"]),      # a block list, and the next key isn't read as one of its items
    (PIN, ["3.13"]),                # a patch-level pin is its minor
    ("on: push\n", []),
], ids=["argus-ci", "matrix", "block-list", "pin", "none"])
def test_ci_pythons_reads_every_version_the_workflows_test(tmp_path: Path, text: str, want: list[str]) -> None:
    (tmp_path / ".git").mkdir()
    assert validator.ci_pythons(_workflow(tmp_path, text)) == want


def test_ci_pythons_joins_every_workflow_oldest_first(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    _workflow(tmp_path, ARGUS_CI)
    _workflow(tmp_path, MATRIX, "nightly.yaml")
    assert validator.ci_pythons(tmp_path) == ["3.11", "3.12", "3.13"]


@pytest.mark.parametrize(("spec", "minor", "why"), [
    (">=3.12", "3.12", ""),
    (None, "3.13", ""),
    (">=3.12", "3.11", "CI doesn't test Python 3.11"),
    (">=3.13", "3.12", "outside the repo's requires-python"),
    (">=3.12", "3.8", "not one validate_patch can provide"),
])
def test_a_request_may_pick_only_a_python_ci_tests_and_requires_python_allows(tmp_path: Path, spec, minor,
                                                                               why) -> None:
    root = _workflow(_proj(tmp_path, spec), ARGUS_CI)
    (root / ".git").mkdir()
    got = validator.python_choice_error(root, minor)
    assert (why in got and got) if why else got == "", got


def test_a_requested_python_is_every_envs_pick_until_reset(tmp_path: Path) -> None:
    root = _proj(tmp_path / "p", ">=3.12")
    below = _proj(tmp_path / "old", ">=3.13")  # a sub-project the request's version is outside of
    assert validator.test_python(root, "3.13") == ("3.13", "")
    token = validator.set_requested_python("3.12")
    try:
        assert validator.test_python(root, "3.13") == ("3.12", "")
        assert validator.test_python(below, "3.13") == ("3.13", "")  # keeps its own pick, never one it rules out
    finally:
        validator.reset_requested_python(token)
    assert validator.test_python(root, "3.13") == ("3.13", "")


# ── the route ───────────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def picks(mono, monkeypatch) -> list[str]:
    """The Python every test env of a request was built for: the suite's and the repro's."""
    got: list[str] = []

    def fake(root, cache_dir, extra=None):
        got.append(validator.test_python(root)[0])
        return Path(sys.executable), ""

    monkeypatch.setattr(validator, "ensure_test_venv", fake)
    return got


def _commit_ci(mono_out: str, text: str) -> None:
    repo = Path(mono_out).parent / "mono"
    _workflow(repo, text)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "ci")


def _post(python: str, pack: str, patch: str = FIX + NEW_TEST):
    from auditor.audit_api import app

    return TestClient(app).post(
        "/audit/validate_patch", headers={"X-API-Token": agent_tokens.add("cursor", "work")},
        json={"repo": "mono", "patch": patch, "pack_id": pack, "python": python})


def _no_request_left(tmp_path: Path) -> bool:
    """Once a request ends, envs are the default's pick again."""
    return validator.test_python(_proj(tmp_path / "after", ">=3.12"), "3.13") == ("3.13", "")


def test_the_route_runs_suite_and_repro_on_the_requested_python(mono, picks, tmp_path: Path) -> None:
    _commit_ci(mono["out"], ARGUS_CI)
    r = _post("3.12", mono["pack"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["passed"] and body["python"] == "3.12", body
    assert body["evidence"]["kind"] == "repro" and body["evidence"]["python"] == "3.12", body["evidence"]
    assert len(picks) >= 2 and set(picks) == {"3.12"}, picks  # the suite's env and the repro's
    assert _no_request_left(tmp_path)


def test_the_route_refuses_a_python_ci_does_not_test_before_running_anything(mono, picks, tmp_path: Path) -> None:
    _commit_ci(mono["out"], ARGUS_CI)
    r = _post("3.11", mono["pack"])
    assert r.status_code == 400 and "doesn't test Python 3.11" in r.text, r.text
    assert picks == [] and _no_request_left(tmp_path)


def test_a_patch_cannot_add_the_ci_job_that_lets_it_pick_a_python(mono, picks) -> None:
    """The check reads the tree before the patch: a workflow the patch adds names nothing yet."""
    added = ("--- /dev/null\n+++ b/.github/workflows/ci.yml\n@@ -0,0 +1,5 @@\n"
             + "".join(f"+{line}\n" for line in ARGUS_CI.splitlines()))
    r = _post("3.12", mono["pack"], FIX + NEW_TEST + added)
    assert r.status_code == 400 and "doesn't test Python 3.12" in r.text, r.text
    assert picks == []


@pytest.mark.parametrize("value", ["3", "3.12.1", "python3.12", "2.7x"])
def test_the_route_takes_only_a_minor_version(mono, value: str) -> None:
    assert _post(value, mono["pack"]).status_code == 422
