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
BLOCK_AT_KEY = """jobs:
  test:
    strategy:
      matrix:
        python-version:
        - "3.11"
        - "3.12"
        os: [ubuntu-latest]
"""
FLOW_LINES = """jobs:
  test:
    strategy:
      matrix:
        python-version: [
          "3.11",  # 3.9 dropped at EOL
          "3.12",
        ]
        node: ["3.8"]
"""
FLOW_WRAPPED = """jobs:
  test:
    strategy:
      matrix:
        python-version: ["3.11",
                         "3.12"]
        node: ["3.8"]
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
    (BLOCK_AT_KEY, ["3.11", "3.12"]),  # its items in the key's own column
    (FLOW_LINES, ["3.11", "3.12"]),    # a bracketed list over several lines, up to its bracket
    (FLOW_WRAPPED, ["3.11", "3.12"]),
    (PIN, ["3.13"]),                # a patch-level pin is its minor
    ("on: push\n", []),
], ids=["argus-ci", "matrix", "block-list", "block-at-key", "flow-lines", "flow-wrapped", "pin", "none"])
def test_ci_pythons_reads_every_version_the_workflows_test(tmp_path: Path, text: str, want: list[str]) -> None:
    (tmp_path / ".git").mkdir()
    assert validator.ci_pythons(_workflow(tmp_path, text)) == want


def test_ci_pythons_joins_every_workflow_oldest_first(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    _workflow(tmp_path, ARGUS_CI)
    _workflow(tmp_path, MATRIX, "nightly.yaml")
    assert validator.ci_pythons(tmp_path) == ["3.11", "3.12", "3.13"]


@pytest.mark.parametrize(("text", "want"), [
    ('matrix:\n  python-version:\n    - "3.13"  # 3.9 dropped at EOL\n', ["3.13"]),
    ('matrix:\n  python-version: ["3.12", "pypy3.9", "pypy-3.10"]\n', ["3.12"]),
    ('with:\n  python-version: ">=3.9 <3.13"\n', []),
    ("with:\n  python-version: ${{ inputs.python || '3.11' }}\n", []),
    ('include:\n- python-version: "3.12"\n- node: "3.9"\n', ["3.12"]),
    ("matrix:\n  python-version: [\n    ${{ inputs.python\n    || '3.9' }},\n    '3.12']\n", ["3.12"]),
    ('matrix:\n  python-version: ["3.12",\n  node: "3.9"\n', ["3.12"]),
], ids=["item-comment", "pypy", "range", "expression-default", "next-entry", "expression-over-lines", "never-closed"])
def test_ci_pythons_reads_no_number_ci_does_not_run(tmp_path: Path, text: str, want: list[str]) -> None:
    """A request may pick only what ci_pythons returns, so each of these would let it pick an untested version."""
    (tmp_path / ".git").mkdir()
    assert validator.ci_pythons(_workflow(tmp_path, text)) == want


@pytest.mark.parametrize(("text", "size"), [
    (lambda n: "jobs:\n" + " " * n + "x\n", 20_000),
    (lambda n: "  python-version: " + "${{" * n + "\n", 5_000),
    # one line of unclosed brackets, not a stack of short lines (those finished inside timer noise)
    (lambda n: "  python-version: " + "[" * n + "\n", 20_000),
], ids=["spaces", "open-expressions", "open-lists"])
def test_ci_pythons_reads_a_very_long_line_in_time_that_grows_with_its_length(tmp_path: Path, text, size) -> None:
    """The workflows are read in the API's own process: a line of 100,000 spaces took a quarter of a minute there
    (its length squared), and so did a value of unclosed expressions, and so must not a line of unclosed brackets.
    Two sizes are compared, in CPU time, so a slow or busy machine slows both: four times the text takes about 4
    times as long, and 16 times when it is squared. Below the noise floor a 4x-vs-16x ratio is timer noise, so the
    smaller text is repeated until the reading clears it and only then is the ratio applied."""
    import time

    # A sub-millisecond read is process_time granularity, not the workflow. The ratio is meaningless there.
    floor = 0.02

    def cost(n: int, repeats: int) -> float:
        root = tmp_path / str(n)
        (root / ".git").mkdir(parents=True, exist_ok=True)
        _workflow(root, text(n) + ARGUS_CI)
        started = time.process_time()
        for _ in range(repeats):
            assert validator.ci_pythons(root) == ["3.12", "3.13"]
        return time.process_time() - started

    repeats = 1
    small = min(cost(size, repeats) for _ in range(5))
    while small < floor and repeats < 16_384:
        repeats *= 4
        small = min(cost(size, repeats) for _ in range(5))
    assert small >= floor, f"{repeats} reads of {size} cost {small:.4f}s, under the {floor}s noise floor"
    # one slow reading is noise, so the best of a few counts; same repeat count, so the ratio stays the read's
    assert any(cost(4 * size, repeats) < 8 * small for _ in range(5))


def test_only_the_trees_own_workflows_let_a_request_pick(tmp_path: Path) -> None:
    """The exported tree has no .git, so the workflow search climbs past it: what the directories above hold (the
    temp dir the trees are exported under) must never decide which Python a request may pick."""
    _workflow(tmp_path, ARGUS_CI)  # above the tree, not in it
    root = _proj(tmp_path / "repo", ">=3.12")
    assert validator.ci_pythons(root) == ["3.12", "3.13"]  # the climb, as test_python's CI pin reads a sub-project
    assert "CI doesn't test Python 3.12" in validator.python_choice_error(root, "3.12")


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
        assert validator.other_pythons() == []
        assert validator.test_python(below, "3.13") == ("3.13", "")  # keeps its own pick, never one it rules out
        assert validator.other_pythons() == ["3.13"]  # and the request is told: that run wasn't on its version
    finally:
        validator.reset_requested_python(token)
    assert validator.test_python(root, "3.13") == ("3.13", "")
    assert validator.other_pythons() == []


def test_a_whole_repo_run_is_not_recorded_as_one_on_the_requested_python(tmp_path: Path, monkeypatch) -> None:
    """A patch with no .py or JS file runs the repo's own pytest (validate_repo): no test env is built, so it is the
    image's interpreter whatever the request chose, and the request must be told."""
    from auditor.contracts import ValidationResult

    here = f"{sys.version_info[0]}.{sys.version_info[1]}"
    monkeypatch.setattr(validator, "validate_repo", lambda *a, **kw: ValidationResult(
        passed=True, tool="pytest", duration_ms=1, errors=[], raw_output="1 passed"))
    (tmp_path / "settings.yaml").write_text("a: 1\n")
    token = validator.set_requested_python("3.9")  # never the interpreter these tests run on
    try:
        assert validator.validate_patch_tree(None, tmp_path, ["settings.yaml"]).passed
        assert validator.other_pythons() == [here]
    finally:
        validator.reset_requested_python(token)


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


def test_a_patch_that_rules_the_requested_python_out_is_not_recorded_as_run_on_it(mono, picks) -> None:
    """The choice is checked before the patch, the env is picked after it: a patch raising requires-python past the
    requested version runs on another, and neither the response nor the evidence may call that a run on 3.12."""
    _commit_ci(mono["out"], ARGUS_CI)
    raised = ('--- /dev/null\n+++ b/svc/pyproject.toml\n@@ -0,0 +1,4 @@\n+[project]\n+name = "svc"\n'
              '+version = "0"\n+requires-python = ">=3.13"\n')
    r = _post("3.12", mono["pack"], FIX + NEW_TEST + raised)
    assert r.status_code == 200, r.text
    body = r.json()
    assert picks and "3.12" not in picks, picks
    assert body["python"] == "3.12" and body["python_other"] == sorted(set(picks)), body
    assert body["evidence"]["python_other"] == body["python_other"], body["evidence"]


def test_a_run_on_a_requested_python_never_moves_the_commits_timeout_circuit(mono, picks, monkeypatch) -> None:
    """The circuit is per (repo, commit): a suite slow on the requested version alone must not refuse the commit
    to every request on the default one, and a quick run there must not reset the default's count."""
    from auditor import validate_circuit

    counted: list[bool] = []
    monkeypatch.setattr(validate_circuit, "record", lambda *a, **kw: counted.append(kw["timed_out_run"]) or False)
    _commit_ci(mono["out"], ARGUS_CI)
    assert _post("3.12", mono["pack"]).status_code == 200
    assert counted == []
    from auditor.audit_api import app

    r = TestClient(app).post("/audit/validate_patch", headers={"X-API-Token": agent_tokens.add("cursor", "work")},
                             json={"repo": "mono", "patch": FIX + NEW_TEST, "pack_id": mono["pack"]})
    assert r.status_code == 200 and counted == [False], (r.text, counted)


@pytest.mark.parametrize("value", ["3", "3.12.1", "python3.12", "2.7x"])
def test_the_route_takes_only_a_minor_version(mono, value: str) -> None:
    assert _post(value, mono["pack"]).status_code == 422
