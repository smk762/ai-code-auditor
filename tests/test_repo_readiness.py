"""Agent readiness per repo (#164): every check has a passing and a failing fixture, anything unreadable is
unknown, the mirror is only read, and nothing that resolves, closes, gates or decides autonomy reads it."""
from __future__ import annotations

import ast
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from auditor import repo_readiness as rr
from auditor import trust_metrics as tm
from auditor.repo_readiness import FAIL, PASS, UNKNOWN, DictTree, Mirrors

PY_CI = "jobs:\n  t:\n    runs-on: x\n    steps:\n      - run: pytest -q\n      - run: ruff check .\n"
SUITE_CI = "jobs:\n  s:\n    uses: smk762/argus-ci/.github/workflows/suite-rules.yml@v1\n"
REUSABLE = ("jobs:\n  ci:\n    uses: smk762/argus-ci/.github/workflows/python-ci.yml@v1\n"
            "    with:\n      ruff-version: '0.15'\n")
ARGUS_CI = DictTree({".github/workflows/python-ci.yml": "on: workflow_call\njobs:\n  l:\n    steps:\n"
                     "      - run: uvx ruff check\n      - run: uv run pytest -q\n",
                     ".github/workflows/suite-rules.yml": "jobs:\n  s:\n    steps:\n"
                     "      - run: python3 .argus-ci/suite-rules/check.py check --root .\n"})
CORTEX = DictTree({"SUITE.md": "# suite\n"})
TEST_ENV_READY = {"repos": {"demo": {"projects": [{"project": ".", "kind": "python", "status": "ready"}]}},
                  "stale_interpreter": ""}
TEST_ENV_BAD = {"repos": {"demo": {"projects": [{"project": ".", "kind": "python", "status": "import_errors"}]}},
                "stale_interpreter": ""}
# The ci_green fixtures say what GitHub's rollup reads (the fake below); the test-env report is the same.
CI_GREEN, CI_RED = {**TEST_ENV_READY, "_ci": "SUCCESS"}, {**TEST_ENV_READY, "_ci": "FAILURE"}


def _rollup(state: str | None, failed: tuple[str, ...] = ()) -> rr.CiStatus:
    nodes = [{"__typename": "CheckRun", "name": n, "conclusion": "FAILURE"} for n in failed]
    obj = {"statusCheckRollup": None if state is None else {"state": state, "contexts": {"nodes": nodes}}}
    return lambda repo, sha: rr.rollup_result(obj, sha)


def ctx(test_env=TEST_ENV_READY, trees=None) -> rr.Ctx:
    trees = {"argus-ci": ARGUS_CI, "argus-cortex": CORTEX} if trees is None else trees
    state = (test_env or {}).get("_ci")
    return rr.Ctx("demo", Mirrors({}, {"argus-core": "argus-cortex"}, trees), test_env,
                  ci_status=_rollup(state, ("tests",)) if state else None)


# (check id, passing tree, failing tree, test-env report for each)
FIXTURES = [
    ("readme", {"README.md": "x"}, {"docs/README.md": "x"}, None),
    ("test_env", {"a.py": ""}, {"a.py": ""}, (TEST_ENV_READY, TEST_ENV_BAD)),
    ("tests", {"tests/test_a.py": ""}, {"src/a.py": "", "tests/fixtures/x.py": ""}, None),
    ("linter", {"pyproject.toml": "[tool.ruff]\nline-length = 1\n"}, {"pyproject.toml": "[project]\n"}, None),
    ("type_checker", {"web/tsconfig.json": "{}"}, {"pyproject.toml": "[tool.ruff]\n"}, None),
    ("ci_tests", {".github/workflows/ci.yml": REUSABLE},
     {".github/workflows/ci.yml": "jobs:\n  b:\n    steps:\n      - run: echo build\n"}, None),
    ("ci_lint", {".github/workflows/ci.yml": "jobs:\n  b:\n    steps:\n      - run: make check\n",
                 "Makefile": "check: lint\n\techo ok\nlint:\n\tnpx eslint .\n"},
     {".github/workflows/ci.yml": "jobs:\n  b:\n    steps:\n      - run: pytest  # ruff later\n"}, None),
    ("agent_doc", {"CLAUDE.md": "x"}, {"README.md": "x"}, None),
    ("doc_imports", {"CLAUDE.md": "@../argus-core/SUITE.md\n@docs/setup.md\n", "docs/setup.md": "x"},
     {"CLAUDE.md": "See @docs/gone.md for setup.\n"}, None),
    ("setup_command", {"AGENTS.md": "Run `uv sync` first.\n"}, {"AGENTS.md": "Be careful.\n"}, None),
    ("test_command", {"CLAUDE.md": "@docs/dev.md\n", "docs/dev.md": "```\nmake test\n```\n"},
     {"CLAUDE.md": "Run the app with `make run`.\n"}, None),
    ("doc_refs", {"AGENTS.md": "Hand-offs are in `auditor/work.py`.\n", "auditor/work.py": ""},
     {"AGENTS.md": "Hand-offs are in `auditor/work.py`.\n", "auditor/other.py": ""}, None),
    ("suite_rules_ci", {".github/workflows/suite.yml": SUITE_CI}, {".github/workflows/ci.yml": PY_CI}, None),
    ("deps_pinned", {"pyproject.toml": "", "uv.lock": "", "web/package.json": "{}", "web/package-lock.json": "{}",
                     "tools/requirements.txt": "ruff==0.15\n--hash=sha256:x\n"},
     {"pyproject.toml": "", "uv.lock": "", "web/package.json": "{}", "tools/requirements.txt": "ruff>=0.15\n"}, None),
    ("branch_rules", {".github/workflows/x.yml": "name: Branch rules\njobs: {}\n"}, {".github/workflows/ci.yml": PY_CI},
     None),
    ("ci_green", {".github/workflows/ci.yml": PY_CI}, {".github/workflows/ci.yml": PY_CI}, (CI_GREEN, CI_RED)),
    ("ci_type_check", {"app/a.py": "", ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n"
                       "      - run: pip install mypy && mypy app\n"},
     {"app/a.py": "", ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n      - run: pip install mypy\n"
      "      - run: pytest  # mypy later\n"}, None),
    ("coverage_threshold", {"app/a.py": "", "pyproject.toml": "[tool.coverage.report]\nfail_under = 80\n",
                            ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n      - run: pytest --cov=app\n"},
     {"app/a.py": "", "pyproject.toml": "[tool.coverage.report]\nfail_under = 80\n",
      ".github/workflows/ci.yml": PY_CI}, None),
]


def _run_one(check_id: str, files: dict, test_env) -> rr.Result:
    check = next(c for c in rr.CHECKS if c.id == check_id)
    return check.fn(DictTree(files), ctx(test_env))


def test_a_job_that_calls_the_shared_branch_rules_workflow_checks_them() -> None:
    """argus-cull#225 added argus-ci's documented job, and the check still failed: its pack could never resolve."""
    job = "jobs:\n  rules:\n    uses: smk762/argus-ci/.github/workflows/{}.yml@abc # v1.3.0\n"
    for called, want in (("branch-rules", rr.PASS), ("suite-rules", rr.FAIL)):
        assert _run_one("branch_rules", {".github/workflows/ci.yml": job.format(called)}, TEST_ENV_READY).status == want


@pytest.mark.parametrize("check_id, passing, failing, envs", FIXTURES, ids=[f[0] for f in FIXTURES])
def test_each_check_has_a_passing_and_a_failing_fixture(check_id, passing, failing, envs) -> None:
    ok_env, bad_env = envs or (TEST_ENV_READY, TEST_ENV_READY)
    ok = _run_one(check_id, passing, ok_env)
    assert ok.status == PASS, ok.detail
    bad = _run_one(check_id, failing, bad_env)
    assert bad.status == FAIL, bad.detail


def test_every_check_is_in_the_fixture_table() -> None:
    assert [f[0] for f in FIXTURES] == [c.id for c in rr.CHECKS]
    assert {c.level for c in rr.CHECKS} == {1, 2, 3, 4}


# ── unreadable is unknown ────────────────────────────────────────────────────

@pytest.mark.parametrize("check_id, files, test_env, why", [
    ("test_env", {"a.py": ""}, None, "no test-env report"),
    ("test_env", {"a.py": ""}, {**TEST_ENV_READY, "stale_interpreter": "built on Python 3.10"}, "stale"),
    ("test_env", {"a.py": ""}, {"repos": {}, "stale_interpreter": ""}, "hasn't checked"),
    ("test_env", {"a.py": ""}, {"repos": {"demo": {"error": "boom", "projects": []}}}, "check failed"),
    ("test_env", {"tests/test_a.py": ""}, {"repos": {"demo": {"projects": []}}}, "no project"),
    ("linter", {"pyproject.toml": None}, TEST_ENV_READY, "can't be read"),
    ("ci_tests", {".github/workflows/ci.yml": None}, TEST_ENV_READY, "can't be read"),
    ("ci_tests", {".github/workflows/ci.yml": "jobs:\n  c:\n    uses: smk762/argus-gone/.github/workflows/a.yml@v1\n"},
     TEST_ENV_READY, "argus-gone"),
    ("doc_imports", {"CLAUDE.md": "@../argus-gone/SUITE.md\n"}, TEST_ENV_READY, "argus-gone"),
    ("doc_imports", {"CLAUDE.md": "@~/notes.md\n"}, TEST_ENV_READY, "host path"),
    ("setup_command", {"CLAUDE.md": None}, TEST_ENV_READY, "can't be read"),
    ("deps_pinned", {"requirements.txt": None}, TEST_ENV_READY, "can't be read"),
])
def test_anything_unreadable_is_unknown_never_pass_or_fail(check_id, files, test_env, why) -> None:
    trees = {"argus-ci": ARGUS_CI, "argus-cortex": CORTEX, "argus-gone": rr.Unreadable("no mirror for this repo")}
    check = next(c for c in rr.CHECKS if c.id == check_id)
    r = check.fn(DictTree(files), rr.Ctx("demo", Mirrors({}, {}, trees), test_env))
    assert r.status == UNKNOWN and why in r.detail


def test_an_unknown_that_could_flip_a_level_leaves_the_level_unknown() -> None:
    def checks(statuses: dict[int, list[str]]) -> list[dict]:
        return [{"id": f"c{lv}{i}", "level": lv, "status": s, "detail": "why"} for lv, ss in statuses.items()
                for i, s in enumerate(ss)]

    full = {1: [PASS, PASS], 2: [PASS] * 5, 3: [PASS] * 4, 4: [PASS] * 3}
    assert rr.level_of(checks(full))["level"] == 4
    # 4 of 5 is 80%: Checked holds with one failure, and an unknown there is then harmless
    assert rr.level_of(checks({**full, 2: [PASS] * 4 + [FAIL]}))["level"] == 4
    assert rr.level_of(checks({**full, 2: [PASS] * 4 + [UNKNOWN]}))["level"] == 4
    # two short of 80%, however the unknown reads: the level stops below
    lv = rr.level_of(checks({**full, 2: [PASS] * 2 + [FAIL] * 2 + [UNKNOWN]}))
    assert lv["level"] == 1 and lv["name"] == "Runs"
    # an unknown that decides it: unknown, with how far it got and why
    lv = rr.level_of(checks({**full, 2: [PASS] * 3 + [FAIL, UNKNOWN]}))
    assert lv["level"] is None and lv["name"] == "unknown" and lv["at_least"] == 1 and "Checked" in lv["reason"]
    # a level needs the one before it
    assert rr.level_of(checks({**full, 1: [PASS, FAIL]}))["level"] == 0


def test_a_check_that_crashes_is_unknown(monkeypatch) -> None:
    def boom(tree, c):
        raise RuntimeError("bad")

    monkeypatch.setattr(rr, "CHECKS", (rr.Check("readme", 1, "README", boom),))
    (row,) = rr.run_checks(DictTree({}), ctx())
    assert row["status"] == UNKNOWN and "crashed" in row["detail"]


# ── CI as a guard (#545) ─────────────────────────────────────────────────────

def _ci_green(tree: dict, status) -> rr.Result:
    c = rr.Ctx("demo", Mirrors({}, {}, {}), TEST_ENV_READY, ci_status=status)
    return rr.check_ci_green(DictTree(tree, sha="a" * 40), c)


def test_ci_state_that_cant_be_read_is_unknown_never_green() -> None:
    wf = {".github/workflows/ci.yml": PY_CI}

    def boom(repo, sha):
        raise OSError("GitHub unreachable")

    for status in (None, boom, _rollup(None), _rollup("PENDING"), _rollup("EXPECTED"), lambda r, s: "green"):
        got = _ci_green(wf, status)
        assert got.status == UNKNOWN, got
    assert rr.rollup_result(None, "a" * 40).status == UNKNOWN  # GitHub doesn't have the commit
    red = _ci_green(wf, _rollup("FAILURE", ("bake", "lint")))
    assert red.status == FAIL and "bake, lint" in red.detail
    assert _ci_green(wf, _rollup("SUCCESS")).status == PASS
    assert _ci_green({"README.md": "x"}, _rollup("SUCCESS")).status == FAIL  # no CI at all is red, not green


def test_github_ci_status_reads_the_rollup_and_without_a_token_or_remote_is_unknown(monkeypatch) -> None:
    from auditor import merge_poll

    monkeypatch.setattr(merge_poll, "list_poll_targets", lambda path=None: [("demo", "o/demo")])
    asked = []

    def graphql(query, variables):
        asked.append(variables)
        return {"repository": {"object": {"statusCheckRollup": {"state": "SUCCESS", "contexts": {"nodes": []}}}}}

    got = rr.github_ci_status(token="t", graphql=graphql)("demo", "b" * 40)
    assert got.status == PASS and asked == [{"owner": "o", "name": "demo", "sha": "b" * 40}]
    assert rr.github_ci_status(token="t", graphql=graphql)("other", "b" * 40).status == UNKNOWN
    assert rr.github_ci_status(token="")("demo", "b" * 40).status == UNKNOWN
    assert len(asked) == 1  # neither unknown asked GitHub

    def down(query, variables):
        asked.append(variables)
        raise TimeoutError("timed out")

    status = rr.github_ci_status(token="t", graphql=down)
    got = [status("demo", "b" * 40) for _ in range(5)]
    assert all(g.status == UNKNOWN for g in got) and "timed out" in got[-1].detail
    assert len(asked) == 1 + 3  # after 3 failures the run stops asking


def test_github_ci_status_counts_malformed_rollup_responses_as_failures(monkeypatch) -> None:
    from auditor import merge_poll

    monkeypatch.setattr(merge_poll, "list_poll_targets", lambda path=None: [("demo", "o/demo")])
    asked = []

    def malformed(query, variables):
        asked.append(variables)
        return {"repository": ["bad"]}  # an unexpected GraphQL shape must not crash readiness

    status = rr.github_ci_status(token="t", graphql=malformed)
    got = [status("demo", "b" * 40) for _ in range(4)]
    assert all(result.status == UNKNOWN for result in got)
    assert "AttributeError" in got[0].detail
    assert len(asked) == 3  # malformed responses trip the same breaker as call failures


def test_type_check_and_coverage_need_code_to_guard_and_a_ci_step_that_runs() -> None:
    def run(cid: str, files: dict) -> rr.Result:
        return _run_one(cid, files, TEST_ENV_READY)

    # nothing for them to guard
    assert run("ci_type_check", {"main.tf": "", ".github/workflows/ci.yml": PY_CI}).status == PASS
    assert run("coverage_threshold", {"README.md": "x"}).status == PASS
    # an npm script that runs tsc counts, a comment or an install doesn't
    npm = {"web/a.ts": "", "package.json": json.dumps({"scripts": {"check": "tsc --noEmit"}}),
           ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n      - run: npm ci && npm run check\n"}
    assert run("ci_type_check", npm).status == PASS
    assert run("ci_type_check", {"a.py": "", ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n"
                                 "      - run: uv pip install pyright\n"}).status == FAIL
    # a threshold on the command line; a pytest addopts threshold that CI's pytest runs; one no run measures
    flag = {"a.py": "", ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n"
                                                    "      - run: pytest --cov=a --cov-fail-under=70\n"}
    assert run("coverage_threshold", flag).status == PASS
    addopts = {"a.py": "", "pytest.ini": "[pytest]\naddopts = --cov=a --cov-fail-under=60\n",
               ".github/workflows/ci.yml": PY_CI}
    assert run("coverage_threshold", addopts).status == PASS
    jest = {"a.ts": "", "package.json": json.dumps({"jest": {"coverageThreshold": {"global": {"lines": 80}}}}),
            ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n      - run: npx jest\n"}
    assert run("coverage_threshold", jest).status == FAIL  # jest without --coverage measures nothing
    assert run("coverage_threshold", {**jest, ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n"
                                      "      - run: npx jest --coverage\n"}).status == PASS
    zero = {"a.py": "", "pyproject.toml": "[tool.coverage.report]\nfail_under = 0\n",
            ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n      - run: pytest --cov\n"}
    assert run("coverage_threshold", zero).status == FAIL
    for other, status in (("coverage: { thresholds: { lines: 80 }, enabled: true }", PASS),
                          ("coverage: { thresholds: { lines: 80 } }, typecheck: { enabled: true }", FAIL)):
        vitest = {"a.ts": "", "vitest.config.ts": f"export default {{ test: {{ {other} }} }}\n",
                  ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n      - run: npx vitest run\n"}
        assert run("coverage_threshold", vitest).status == status, other
    # an unreadable config or workflow with no hit is unknown
    assert run("coverage_threshold", {"a.py": "", "pyproject.toml": None,
                                      ".github/workflows/ci.yml": PY_CI}).status == UNKNOWN
    assert run("ci_type_check", {"a.py": "", ".github/workflows/ci.yml": None}).status == UNKNOWN


def _report(tmp_path: Path, checks: dict[str, str], *, at: str | None = None) -> Path:
    from datetime import UTC, datetime

    rows = [{"id": cid, "level": 2, "label": cid, "status": st, "detail": f"{cid} detail"} for cid, st in checks.items()]
    rep = {"generated_at": at or datetime.now(UTC).isoformat(),
           "repos": {"demo": {"dev_sha": "c" * 40, "checks": rows}}}
    (tmp_path / rr.REPORT_NAME).write_text(json.dumps(rep))
    return tmp_path


def test_ci_counts_as_a_merge_signal_only_when_it_runs_the_tests_green_on_a_fresh_report(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    assert not rr.ci_merge_signal("demo", tmp_path) and "no readiness report" in rr.ci_merge_signal("demo", tmp_path).reason
    out = _report(tmp_path, {"ci_tests": PASS, "ci_green": PASS})
    yes = rr.ci_merge_signal("demo", out)
    assert yes and yes.dev_sha == "c" * 40
    assert not rr.ci_merge_signal("other", out)  # a repo the report doesn't have
    later = datetime.now(UTC) + timedelta(hours=37)
    stale = rr.ci_merge_signal("demo", out, now=later)
    assert not stale and "old" in stale.reason
    for checks in ({"ci_tests": PASS, "ci_green": UNKNOWN}, {"ci_tests": PASS, "ci_green": FAIL},
                   {"ci_tests": FAIL, "ci_green": PASS}, {"ci_tests": PASS}):
        no = rr.ci_merge_signal("demo", _report(tmp_path, checks))
        assert not no and no.reason, checks


def test_a_future_dated_readiness_report_is_not_a_merge_signal(tmp_path: Path) -> None:
    """A generated_at ahead of now beyond clock skew is unreadable: age would stay negative, so the
    max-age check would never fire and the report would count as a merge signal indefinitely."""
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 6, 1, 12, tzinfo=UTC)
    checks = {"ci_tests": PASS, "ci_green": PASS}
    ahead = rr.ci_merge_signal("demo", _report(tmp_path, checks, at=(now + timedelta(hours=2)).isoformat()), now=now)
    assert not ahead and "ahead" in ahead.reason
    # within the skew tolerance a slightly fast clock still counts
    skew = rr.ci_merge_signal("demo", _report(tmp_path, checks, at=(now + timedelta(minutes=30)).isoformat()), now=now)
    assert skew and skew.dev_sha == "c" * 40


def test_a_naive_now_is_read_as_utc_and_never_raises(tmp_path: Path) -> None:
    """The report's generated_at is coerced to UTC when naive; an injected naive ``now`` must be too,
    or the subtraction raises TypeError and a merge gate crashes instead of getting a no."""
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 6, 1, 12)  # naive
    checks = {"ci_tests": PASS, "ci_green": PASS}
    fresh = rr.ci_merge_signal("demo", _report(tmp_path, checks, at=now.replace(tzinfo=UTC).isoformat()), now=now)
    assert fresh and fresh.dev_sha == "c" * 40
    stale = rr.ci_merge_signal("demo", _report(tmp_path, checks, at=(now - timedelta(hours=37)).replace(tzinfo=UTC).isoformat()), now=now)
    assert not stale and "old" in stale.reason


# ── the mirror ───────────────────────────────────────────────────────────────

def _git(cwd: Path, *a: str) -> str:
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


def _mirror(tmp: Path, files: dict[str, str]) -> tuple[Path, Path]:
    repo = tmp / "demo"
    for p, t in files.items():
        (repo / p).parent.mkdir(parents=True, exist_ok=True)
        (repo / p).write_text(t)
    _git(tmp, "init", "-q", "-b", "dev", str(repo))
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "x")
    _git(repo, "update-ref", "refs/remotes/origin/dev", "HEAD")
    cfg = tmp / "mirrors.yaml"
    cfg.write_text(f"mirrors:\n  - name: demo\n    path: {repo}\n  - name: gone\n    path: {tmp}/nope\n")
    return repo, cfg


def _snapshot(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_run_reads_origin_dev_and_never_writes_the_mirror(tmp_path: Path) -> None:
    repo, cfg = _mirror(tmp_path, {"README.md": "x", "tests/test_a.py": "", ".github/workflows/ci.yml": PY_CI})
    (repo / "CLAUDE.md").write_text("uv sync; pytest\n")  # the working tree is not what is read
    before = _snapshot(repo)
    r = rr.run(tmp_path / "out", mirrors_path=cfg)
    assert _snapshot(repo) == before
    demo = {c["id"]: c["status"] for c in r["repos"]["demo"]["checks"]}
    assert demo["readme"] == demo["tests"] == demo["ci_tests"] == PASS and demo["agent_doc"] == FAIL
    assert r["repos"]["demo"]["dev_sha"] == _git(repo, "rev-parse", "origin/dev").strip()
    # no test-env report: Runs can't be told, so the level is unknown with the reason
    assert r["repos"]["demo"]["level"] is None and "test-env" in r["repos"]["demo"]["reason"]
    assert rr.load_report(tmp_path / "out") == json.loads(json.dumps(r))


def test_every_scanned_repo_has_a_level_or_unknown_with_a_reason(tmp_path: Path) -> None:
    repo, cfg = _mirror(tmp_path, {"README.md": "x"})
    r = rr.run(tmp_path / "out", mirrors_path=cfg)["repos"]
    assert set(r) == {"demo", "gone"}
    assert r["gone"]["level"] is None and r["gone"]["name"] == "unknown" and "no mirror" in r["gone"]["reason"]
    _git(repo, "update-ref", "-d", "refs/remotes/origin/dev")
    r = rr.run(tmp_path / "out", mirrors_path=cfg)["repos"]
    assert r["demo"]["level"] is None and "origin/dev" in r["demo"]["reason"]
    for row in r.values():
        assert row["level"] is not None or row["reason"]


def test_one_repo_keeps_the_others_results_and_a_typo_is_refused(tmp_path: Path) -> None:
    _, cfg = _mirror(tmp_path, {"README.md": "x"})
    rr.run(tmp_path / "out", mirrors_path=cfg)
    assert set(rr.run(tmp_path / "out", mirrors_path=cfg, repos=["demo"])["repos"]) == {"demo", "gone"}
    with pytest.raises(ValueError, match="typo"):
        rr.run(tmp_path / "out", mirrors_path=cfg, repos=["typo"])


# ── report-only ──────────────────────────────────────────────────────────────

def _pack(pid: str, status: str, note: str, repo: str = "demo") -> dict:
    return {"work_item_id": pid, "kind": "nightly", "status": status, "repo": {"name": repo},
            "location": {"file_path": "app.py", "line": 1}, "narrative": {"title": f"Bug {pid}"},
            "status_history": [{"status": status, "at": "2026-11-20T00:00:00+00:00", "note": note}]}


def test_a_run_writes_only_its_report_and_moves_no_pack(tmp_path: Path) -> None:
    _, cfg = _mirror(tmp_path, {"README.md": "x"})
    out = tmp_path / "out"
    (out / "agent_packs").mkdir(parents=True)
    import yaml

    (out / "agent_packs" / "p1.yaml").write_text(yaml.safe_dump(_pack("p1", "unverified", "")))
    (out / "trust.json").write_text("{}")
    (out / "autonomy_state.json").write_text("{}")
    before = _snapshot(out)
    rr.run(out, mirrors_path=cfg)
    after = _snapshot(out)
    assert set(after) - set(before) == {rr.REPORT_NAME} and {k: after[k] for k in before} == before


def _readiness_guard_sources(root: Path) -> list[tuple[Path, str]]:
    """Return every auditor source that the report-only guard must inspect."""
    allowed = {root / name for name in (
        "repo_readiness.py", "audit_api.py", "prose_rules.py", "readiness_packs.py", "readiness_shown.py",
        "repo_tree.py", "secret_screen.py", "server_merge.py", "server_tag.py", "ui_repos.py",
        "protected_paths.py",
    )}
    return [(f, f.read_text(encoding="utf-8").replace('"auditor/repo_readiness.py"', ""))
            for f in root.rglob("*.py") if f not in allowed]


def test_a_new_auditor_module_is_included_in_the_report_only_guard(tmp_path: Path) -> None:
    new_module = tmp_path / "new_auditor_module.py"
    new_module.write_text("from auditor import repo_readiness\n")
    with pytest.raises(AssertionError, match="new_auditor_module.py"):
        for f, src in _readiness_guard_sources(tmp_path):
            assert "repo_readiness" not in src, f"{f.name} reads repo readiness"


def test_nothing_that_resolves_closes_gates_or_decides_autonomy_reads_it() -> None:
    root = Path(rr.__file__).resolve().parent
    for f, src in _readiness_guard_sources(root):
        # autonomy's POLICY_PATHS names the file as a glob a PR may touch (#546 task 5): a path, not a read
        assert "repo_readiness" not in src, f"{f.name} reads repo readiness: it is report-only until it predicts outcomes"
    for f in (root.parent / "conductor").rglob("*.py"):
        assert "repo_readiness" not in f.read_text(encoding="utf-8"), f"{f.name} reads repo readiness"
    # the API only serves it: every mention is inside the readiness GET, not merely near its decorator
    api = (root / "audit_api.py").read_text(encoding="utf-8")
    refs = _repo_readiness_ref_routes(api)
    assert refs and {route for _, route in refs} == {"/audit/readiness.json"}, refs


def _has_readiness_get(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True when *fn* is decorated with ``@app.get("/audit/readiness.json")``."""
    for dec in fn.decorator_list:
        if not isinstance(dec, ast.Call) or not dec.args or not isinstance(dec.args[0], ast.Constant):
            continue
        func = dec.func
        if (dec.args[0].value == "/audit/readiness.json" and isinstance(func, ast.Attribute)
                and func.attr == "get" and isinstance(func.value, ast.Name) and func.value.id in ("app", "router")):
            return True
    return False


def _repo_readiness_ref_routes(src: str) -> list[tuple[int, str]]:
    """Each line that mentions ``repo_readiness``, and the route of the function that contains it.

    The route is ``/audit/readiness.json`` only for a line inside a function decorated with
    ``@app.get("/audit/readiness.json")``; otherwise ``""``. An 8-line look-back cannot say this.
    """
    tree = ast.parse(src)
    spans = [(fn.lineno, fn.end_lineno or fn.lineno) for fn in ast.walk(tree)
             if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) and _has_readiness_get(fn)]
    out = []
    for lineno, line in enumerate(src.splitlines(), start=1):
        if "repo_readiness" not in line:
            continue
        route = "/audit/readiness.json" if any(start <= lineno <= end for start, end in spans) else ""
        out.append((lineno, route))
    return out


def _eight_line_window_passes(src: str) -> bool:
    """The old check: every mention has the readiness decorator in the 8 lines before it."""
    lines = src.splitlines()
    uses = [i for i, line in enumerate(lines) if "repo_readiness" in line]
    return bool(uses) and all(
        '@app.get("/audit/readiness.json")' in "\n".join(lines[i - 8:i]) for i in uses)


def test_readiness_references_are_judged_by_the_handler_not_an_eight_line_window() -> None:
    """A fixed look-back false-passes a nearby use and false-fails a real one.

    The next route's body, and a module-level import, still see ``@app.get("/audit/readiness.json")``
    in the 8 lines before them. A use more than 8 lines into the handler does not. A use near the top
    of a longer file gets an empty window, because ``lines[i - 8:i]`` starts at a negative index.
    """
    next_route = "\n".join([
        '@app.get("/audit/readiness.json")',
        "def get_readiness_json():",
        "    return {}",
        "",
        '@app.get("/audit/other.json")',
        "def get_other():",
        "    a = 1",
        "    b = 2",
        "    from auditor.repo_readiness import load_report",
        "    return load_report()",
    ])
    module_level = "\n".join([
        '@app.get("/audit/readiness.json")',
        "def get_readiness_json():",
        "    return {}",
        "a = 1",
        "b = 2",
        "c = 3",
        "d = 4",
        "e = 5",
        "from auditor.repo_readiness import load_report",
    ])
    deep = "\n".join([
        '@app.get("/audit/readiness.json")',
        "def get_readiness_json():",
        *[f"    step_{n} = {n}" for n in range(10)],
        "    from auditor.repo_readiness import load_report",
        "    return load_report()",
    ])
    near_top = "\n".join([
        '@app.get("/audit/readiness.json")',
        "def get_readiness_json():",
        "    from auditor.repo_readiness import load_report",
        "    return load_report()",
        *[f"x{n} = {n}" for n in range(20)],
    ])

    assert _eight_line_window_passes(next_route)
    assert {route for _, route in _repo_readiness_ref_routes(next_route)} == {""}
    assert _eight_line_window_passes(module_level)
    assert {route for _, route in _repo_readiness_ref_routes(module_level)} == {""}
    assert not _eight_line_window_passes(deep)
    assert {route for _, route in _repo_readiness_ref_routes(deep)} == {"/audit/readiness.json"}
    assert not _eight_line_window_passes(near_top)
    assert {route for _, route in _repo_readiness_ref_routes(near_top)} == {"/audit/readiness.json"}


# ── level against outcomes ───────────────────────────────────────────────────

def test_out_of_range_levels_stay_in_the_comparison(tmp_path: Path) -> None:
    """A stored level outside 0–4 must not vanish when a named-repo run keeps the others' last result.

    ``ai-audit readiness --repo`` (and the nightly named-repo path) reloads ``repo_readiness.json`` and
    passes those levels straight to ``compare``. A 5, a -1, a float 2.0, a non-integral float and a
    non-numeric string used to be grouped and then omitted from ``by_level``, counts included.
    """
    import yaml

    out = tmp_path / "out"
    (out / "agent_packs").mkdir(parents=True)
    stored = {
        "high": {"level": 5, "name": "?", "checks": [], "failing": [], "next_level": []},
        "neg": {"level": -1, "name": "?", "checks": [], "failing": [], "next_level": []},
        "floaty": {"level": 2.0, "name": "Checked", "checks": [], "failing": [], "next_level": []},
        "fractional": {"level": 2.5, "name": "?", "checks": [], "failing": [], "next_level": []},
        "weird": {"level": "ready", "name": "ready", "checks": [], "failing": [], "next_level": []},
        "textnum": {"level": "2", "name": "Checked", "checks": [], "failing": [], "next_level": []},
        "known": {"level": 2, "name": "Checked", "checks": [], "failing": [], "next_level": []},
    }
    (out / rr.REPORT_NAME).write_text(json.dumps({"repos": stored}))
    notes = {
        "high": ("resolved", "validate_patch passed tool=pytest evidence=repro"),
        "neg": ("unverified", ""),
        "floaty": ("resolved", "validate_patch passed tool=pytest evidence=repro"),
        "fractional": ("unverified", ""),
        "weird": ("unverified", ""),
        "textnum": ("unverified", ""),
        "known": ("resolved", "validate_patch passed tool=pytest evidence=waiver"),
    }
    for name, (status, note) in notes.items():
        (out / "agent_packs" / f"{name}.yaml").write_text(
            yaml.safe_dump(_pack(name, status, note, repo=name)))
    cfg = tmp_path / "mirrors.yaml"
    cfg.write_text("mirrors:\n" + "".join(
        f"  - name: {name}\n    path: {tmp_path / 'nope' / name}\n" for name in (*stored, "fresh")))
    rep = rr.run(out, mirrors_path=cfg, repos=["fresh"], ci_status=lambda repo, sha: rr.Result(UNKNOWN, "skip"))
    by = {g["level"]: g for g in rep["comparison"]["by_level"]}
    seen = sorted(name for g in rep["comparison"]["by_level"] for name in g["repos"])
    assert seen == ["floaty", "fractional", "fresh", "high", "known", "neg", "textnum", "weird"]
    assert by["2"]["repos"] == ["floaty", "known", "textnum"]
    assert by["2"]["resolved"] == 2 and by["2"]["waived"] == 1 and by["2"]["unverified"] == 1
    assert by["2"]["name"] == "Checked"
    assert set(by["unknown"]["repos"]) == {"fractional", "fresh", "high", "neg", "weird"}
    assert by["unknown"]["resolved"] == 1 and by["unknown"]["waived"] == 0 and by["unknown"]["unverified"] == 3
    assert by["unknown"]["name"] == "unknown"
    assert set(by) <= {"0", "1", "2", "3", "4", "unknown"}


def test_the_report_compares_level_with_waived_and_unverified_rates_with_sample_sizes(tmp_path: Path) -> None:
    packs = [tm.pack_view(_pack("a", "resolved", "validate_patch passed tool=pytest evidence=repro")),
             tm.pack_view(_pack("b", "resolved", "validate_patch passed tool=pytest evidence=waiver")),
             tm.pack_view(_pack("c", "unverified", "")),
             tm.pack_view(_pack("d", "resolved", "manual override: a person checked this one by hand")),
             tm.pack_view(_pack("e", "resolved", "validate_patch passed tool=pytest evidence=repro", repo="other"))]
    o = rr.outcomes_by_repo(packs)
    assert o["demo"] == {"resolved": 2, "waived": 1, "unverified": 1, "waived_rate": 0.5, "waived_n": 2,
                         "unverified_rate": round(1 / 3, 4), "unverified_n": 3, "insufficient": True}
    cmp = rr.compare({"demo": {"level": 2}, "other": {"level": 2}, "x": {"level": None}}, o)
    two = next(g for g in cmp["by_level"] if g["level"] == "2")
    assert two["repos"] == ["demo", "other"] and two["resolved"] == 3 and two["waived_n"] == 3
    assert two["unverified_n"] == 4 and two["insufficient"] is True
    assert next(g for g in cmp["by_level"] if g["level"] == "unknown")["unverified_n"] == 0
    assert cmp["min_sample"] == rr.MIN_SAMPLE


def test_the_pipeline_step_never_fails_the_run(monkeypatch) -> None:
    monkeypatch.setattr(rr, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert rr.run_quietly("x") == {"error": "boom"}
    src = (Path(rr.__file__).resolve().parents[1] / "pipelines" / "nightly_repo_audit.py").read_text(encoding="utf-8")
    assert src.index("test_env_readiness import run_quietly") < src.index("repo_readiness import run_quietly") \
        < src.index("structure import run_quietly")


def test_imports_skip_code_and_mentions() -> None:
    text = "@SUITE.md\nRun `@types/node`.\n```\n@docs/x.md\n```\nPing @someone, see @docs/a.md.\n"
    assert rr.doc_imports(text) == ["SUITE.md", "docs/a.md"]


def test_a_cross_repo_import_cannot_climb_out_of_its_mirror() -> None:
    """A '..' after the target repo's name is resolved inside that repo, never above it (pack 1dcf456c62)."""
    c, home = ctx(), DictTree({"CLAUDE.md": "x"})
    src, path = rr._resolve_import("../argus-core/docs/../SUITE.md", "CLAUDE.md", home, c)
    assert src is CORTEX and path == "SUITE.md"
    for target in ("../argus-core/../../etc/passwd", "../argus-core/x/../../argus-ci/y.md"):
        with pytest.raises(rr.Unreadable, match="outside the scanned repos"):
            rr._resolve_import(target, "CLAUDE.md", home, c)


def test_the_api_serves_it_and_the_repos_page_shows_it(client, tmp_path: Path) -> None:
    from auditor import ui_repos

    assert client.get("/audit/readiness.json").status_code == 404
    _, cfg = _mirror(tmp_path, {"README.md": "x"})
    rep = rr.run(tmp_path, mirrors_path=cfg)
    assert client.get("/audit/readiness.json").json()["repos"].keys() == rep["repos"].keys()
    shown = ui_repos._readiness_by_repo(tmp_path)
    assert shown["by_repo"]["gone"]["level"] is None and "no mirror" in shown["by_repo"]["gone"]["reason"]
    assert shown["comparison"] == rep["comparison"]


@pytest.mark.parametrize("text,pinned", [
    ("pkg@ https://example.com/pkg-1.0.tar.gz\n", True),  # pack-ai-code-auditor-472626ae0a: PEP 508 needs no spaces
    ("pkg[extra] @https://example.com/pkg.whl\n", True),
    ("ruff==0.15 ; python_version >= '3.11'\n", True),
    ('requests>=2.0; python_version == "3.11"\n', False),  # pack-ai-code-auditor-a4e56300bb: '==' in the marker
    ('numpy; sys_platform == "linux"\n', False),
    ("git+https://git@example.com/x.git\n", False),
])
def test_requirements_pins_read_the_requirement_not_its_marker(text: str, pinned: bool) -> None:
    assert rr._requirements_pinned(text) is pinned


@pytest.mark.parametrize("text", [  # pack-ai-code-auditor-1609772503: '==' with a wildcard or a sibling specifier is not a pin
    "pkg==1.*\n",
    "pkg==1.2.*\n",
    "pkg>=1.0,==1.*\n",
    "pkg>=1.0,==1.2.3\n",
    "pkg===1.*\n",
    "flask==3.0.0\nrequests==2.*\n",
    "pkg==1.* ; python_version == \"3.11\"\n",
])
def test_wildcard_equality_is_not_a_pin(text: str) -> None:
    r = rr.check_deps_pinned(DictTree({"requirements.txt": text}),
                              rr.Ctx("demo", Mirrors({}, {}, {}), TEST_ENV_READY))
    assert r.status == FAIL, r.detail


@pytest.mark.parametrize("text", [
    "pkg===1.2.3\n",
    "pkg[extra]==1.2.3\n",
    "pkg==1.2.3+local\n",
    "pkg==1.2.3 --hash=sha256:abc\n",
    "pkg==1.2.3 \\\n    --hash=sha256:abc\n",
    "pkg @ https://example.com/pkg-1.2.3.tar.gz\n",
])
def test_exact_equality_and_direct_urls_stay_pinned(text: str) -> None:
    r = rr.check_deps_pinned(DictTree({"requirements.txt": text}),
                              rr.Ctx("demo", Mirrors({}, {}, {}), TEST_ENV_READY))
    assert r.status == PASS, r.detail


@pytest.mark.parametrize("files,status", [  # pack-ai-code-auditor-656d82e724: '-r' pulls requirements in
    ({"requirements.txt": "flask==3.0.0\n-r base.txt\n", "base.txt": "requests>=2\n"}, FAIL),
    ({"requirements.txt": "flask==3.0.0\n--requirement=base.txt\n", "base.txt": "requests>=2\n"}, FAIL),
    ({"app/requirements.txt": "-r ../shared/base.txt\n", "shared/base.txt": "requests\n"}, FAIL),
    ({"requirements.txt": "flask==3.0.0\n-r missing.txt\n"}, FAIL),
    ({"requirements.txt": "flask==3.0.0\n-r ../../outside.txt\n"}, FAIL),
    ({"requirements.txt": "flask==3.0.0\n-r base.txt\n", "base.txt": "requests==2.32.0\n-r requirements.txt\n"},
     PASS),
    ({"requirements-dev.txt": "-rrequirements.txt\npytest==8.0\n", "requirements.txt": "flask==3.0.0\n"}, PASS),
])
def test_included_requirement_files_are_checked_too(files: dict, status: str) -> None:
    r = rr.check_deps_pinned(DictTree(files), rr.Ctx("demo", Mirrors({}, {}, {}), TEST_ENV_READY))
    assert r.status == status, r.detail


@pytest.mark.parametrize("files,status", [  # pack-ai-code-auditor-0119222af0: a lock covers its own root only
    ({"prod/main.tf": "", "prod/.terraform.lock.hcl": "", "staging/main.tf": ""}, FAIL),
    ({"prod/main.tf": "", "prod/.terraform.lock.hcl": "", "staging/main.tf": "",
      "staging/.terraform.lock.hcl": ""}, PASS),
    ({"main.tf": "", ".terraform.lock.hcl": "", "modules/vpc/main.tf": ""}, PASS),
    ({"envs/prod/main.tf": "", "envs/prod/.terraform.lock.hcl": "", "modules/vpc/main.tf": ""}, PASS),
    ({"main.tf": ""}, FAIL),
])
def test_each_terraform_root_needs_its_own_lock(files: dict, status: str) -> None:
    r = rr.check_deps_pinned(DictTree(files), rr.Ctx("demo", Mirrors({}, {}, {}), TEST_ENV_READY))
    assert r.status == status, r.detail


@pytest.mark.parametrize("lock, status", [
    ({"uv.lock": '[[package]]\nname = "demo"\nsource = { editable = "." }\n'}, FAIL),   # the root's own packages
    ({"uv.lock": '[[package]]\nname = "fn"\nsource = { editable = "deploy/fn" }\n'}, PASS),   # a workspace member
    ({"pdm.lock": '[[package]]\nname = "fn"\npath = "./deploy/fn"\n'}, PASS),
    ({"uv.lock": '[[package]]\nname = "x"\nsource = { editable = "deploy/fn2" }\n'}, FAIL),
    ({"uv.lock": "", "deploy/fn/uv.lock": ""}, PASS),
    ({"uv.lock": None}, UNKNOWN),   # can't be read, so it can't be said whether it names the project
])
def test_a_python_lock_above_a_project_covers_only_what_it_names(lock: dict, status: str) -> None:
    files = {"pyproject.toml": "", "uv.lock": "", "deploy/fn/requirements.txt": "functions-framework>=3.8,<4\n", **lock}
    r = rr.check_deps_pinned(DictTree(files), rr.Ctx("demo", Mirrors({}, {}, {}), TEST_ENV_READY))
    assert r.status == status, r.detail
    pinned = {**files, "deploy/fn/requirements.txt": "functions-framework==3.8.0\n"}
    if status == FAIL:
        assert "deploy/fn/ (python)" in r.detail
        assert rr.check_deps_pinned(DictTree(pinned), rr.Ctx("demo", Mirrors({}, {}, {}), TEST_ENV_READY)).status == PASS


@pytest.mark.parametrize("lock", [
    '[package.metadata]\nprovides-extras = ["docs"]\n',
    '[[package]]\nname = "docs"\nsource = { registry = "https://pypi.org/simple" }\n',
    '[[package]]\nname = "x"\ngroups = ["main", "docs"]\n',
])
def test_a_lock_that_uses_a_folders_name_for_something_else_does_not_cover_it(lock: str) -> None:
    files = {"pyproject.toml": "", "uv.lock": lock, "docs/requirements.txt": "sphinx>=7\n"}
    r = rr.check_deps_pinned(DictTree(files), rr.Ctx("demo", Mirrors({}, {}, {}), TEST_ENV_READY))
    assert r.status == FAIL and "docs/ (python)" in r.detail


@pytest.mark.parametrize("files", [
    {"fn/requirements.txt": "a==1\n"},
    {"fn/requirements.txt": "a>=1\n", "poetry.lock": '[package.source]\ntype = "directory"\nurl = "fn"\n'},
])
def test_an_unread_lock_above_does_not_hide_that_a_project_is_pinned(files: dict) -> None:
    files = {"pyproject.toml": "", "uv.lock": None, **files}
    r = rr.check_deps_pinned(DictTree(files), rr.Ctx("demo", Mirrors({}, {}, {}), TEST_ENV_READY))
    assert r.status == PASS, r.detail


# ── false failures fixed before they open packs (#545) ───────────────────────

def test_ruff_run_by_ci_with_no_config_file_is_a_linter() -> None:
    wf = {"a.py": "", ".github/workflows/lint.yml": "jobs:\n  r:\n    steps:\n"
                                                    "      - run: pip install ruff==0.17\n      - run: ruff check .\n"}
    got = _run_one("linter", wf, TEST_ENV_READY)
    assert got.status == PASS and "ruff" in got.detail
    only_installed = {"a.py": "", ".github/workflows/lint.yml": "jobs:\n  r:\n    steps:\n      - run: pip install ruff\n"}
    assert _run_one("linter", only_installed, TEST_ENV_READY).status == FAIL


def test_typecheck_test_name_does_not_match_type_substrings() -> None:
    ci = {".github/workflows/t.yml": "jobs:\n  t:\n    steps:\n      - run: python -m pytest tests/ -q\n"}
    for name in ("test_typical.py", "test_typed.py", "test_types_serialize.py", "test_prototype.py"):
        files = {**ci, "a.py": "", "pyproject.toml": "[tool.mypy]\n", f"tests/{name}": 'api = pytest.importorskip("mypy.api")\n'}
        assert rr.check_ci_type_check(DictTree(files), ctx()).status == UNKNOWN


def test_a_type_checker_the_test_suite_runs_counts_and_an_unfound_one_is_unknown() -> None:
    ci = {".github/workflows/t.yml": "jobs:\n  t:\n    steps:\n      - run: python -m pytest tests/ -q\n"}
    suite = {**ci, "auditor/a.py": "", "pyproject.toml": "[tool.mypy]\nstrict = true\n",
             "tests/test_typecheck.py": 'api = pytest.importorskip("mypy.api")\n'}
    got = _run_one("ci_type_check", suite, TEST_ENV_READY)
    assert got.status == PASS and "tests/test_typecheck.py" in got.detail
    # configured, and CI runs the suite, but no test found to call it: can't tell, so no pack
    hidden = {**ci, "auditor/a.py": "", "pyproject.toml": "[tool.mypy]\n", "tests/test_a.py": "def test(): pass\n"}
    assert _run_one("ci_type_check", hidden, TEST_ENV_READY).status == UNKNOWN
    # not configured, and nothing runs one: a real failure
    assert _run_one("ci_type_check", {**ci, "auditor/a.py": ""}, TEST_ENV_READY).status == FAIL


def test_a_workflow_that_isnt_valid_yaml_makes_ci_red_whatever_the_rollup_says() -> None:
    broken = {".github/workflows/ci.yml": "jobs:\n  build:\n    runs-on: x\n    steps\n      - run: pytest\n",
              ".github/workflows/suite.yml": PY_CI}
    got = _ci_green(broken, _rollup("SUCCESS"))  # GitHub's rollup has only the workflows that ran
    assert got.status == FAIL and "ci.yml" in got.detail and "invalid YAML" in got.detail


class _OwnTree(rr.Tree):
    """This repo's own files (tracked or new, not ignored), read from disk."""

    def __init__(self) -> None:
        from tests.repo_files import ROOT, repo_files

        self.root = ROOT
        self.files = frozenset(str(p.relative_to(ROOT)) for p in repo_files())
        self.sha = "worktree"

    def text(self, path: str) -> str:
        if path not in self.files:
            raise rr.Unreadable(path)
        return (self.root / path).read_text(encoding="utf-8", errors="replace")


def test_this_repo_passes_the_checks_that_failed_it_falsely() -> None:
    """The oracle: ruff runs in CI with no config, mypy runs inside the suite, uv.lock pins the project."""
    tree, c = _OwnTree(), rr.Ctx("ai-code-auditor", Mirrors({}, {}, {}), TEST_ENV_READY)
    for check in (rr.check_linter, rr.check_ci_type_check, rr.check_deps_pinned, rr.check_ci_tests):
        got = check(tree, c)
        assert got.status == PASS, (check.__name__, got)


# ── a reusable workflow's steps run only as its caller's inputs say (#932) ────

PYTHON_CI = (Path(__file__).parent / "fixtures/readiness/python-ci.yml").read_text(encoding="utf-8")


def _python_ci_caller(files: dict, **with_: object) -> tuple[DictTree, rr.Ctx]:
    """A repo of *files* whose CI calls a copy of argus-ci's python-ci.yml, passing *with_*: its tree and ctx."""
    w = "".join(f"      {k}: {json.dumps(v)}\n" for k, v in with_.items())
    files[".github/workflows/ci.yml"] = ("jobs:\n  ci:\n    uses: smk762/argus-ci/.github/workflows/python-ci.yml@v1\n"
                                         + ("    with:\n" + w if w else ""))
    return DictTree(files), ctx(trees={"argus-ci": DictTree({".github/workflows/python-ci.yml": PYTHON_CI}),
                                       "argus-cortex": CORTEX})


@pytest.mark.parametrize(("with_", "want"), [
    ({}, FAIL),                                    # cov-fail-under defaults to 0: coverage off
    ({"cov-fail-under": 0}, FAIL),
    ({"cov-fail-under": 80}, PASS),
    ({"cov-fail-under": "${{ vars.FLOOR }}"}, PASS),  # not known here: the step may run with a floor
])
def test_python_ci_counts_a_coverage_floor_only_when_its_caller_sets_one(with_: dict, want: str) -> None:
    """argus-curator set no cov-fail-under and read `pass: CI runs with --cov-fail-under`: the step names the flag
    whatever the input is, and gates it in shell on the input being non-zero."""
    files = {"src/a.py": "", "tests/test_a.py": ""}
    r = rr.check_coverage_threshold(*_python_ci_caller(files, **with_))
    assert r.status == want, r.detail


@pytest.mark.parametrize(("with_", "want"), [({}, FAIL), ({"cov-fail-under": 0}, FAIL), ({"cov-fail-under": 80}, PASS)])
def test_a_config_floor_counts_only_when_the_caller_turns_coverage_on(with_: dict, want: str) -> None:
    """#951: with coverage off python-ci.yml runs a plain pytest, so a fail_under in config is never applied. The
    branch that would measure coverage is still in the step, behind a shell test on the input."""
    files = {"src/a.py": "", "tests/test_a.py": "", "pyproject.toml": "[tool.coverage.report]\nfail_under = 80\n"}
    r = rr.check_coverage_threshold(*_python_ci_caller(files, **with_))
    assert r.status == want, r.detail
    assert rr.check_ci_tests(*_python_ci_caller(files, **with_)).status == PASS  # the branch that runs is kept


def _read_script(script: str) -> str:
    """*script* as a workflow's one ``run:`` step, as ``read_ci`` hands it to the checks."""
    ci = rr.read_ci(DictTree({".github/workflows/ci.yml": f"jobs:\n  t:\n    steps:\n      - run: {json.dumps(script)}\n"}), ctx())
    return ci.commands[0]


@pytest.mark.parametrize(("script", "want"), [
    ('if [ "0" != 0 ]; then\n  a\nelse\n  b\nfi\nc', ["b", "c"]),
    ('if [ "80" != 0 ]; then\n  a\nelse\n  b\nfi\nc', ["a", "c"]),
    ('if [[ "on" == "on" ]]; then\n  a\nfi', ["a"]),
    ('if [ "" = on ]; then\n  a\nfi\nc', ["c"]),
    # nested: the inner if is the dead branch's own, and one in the live branch is read in turn
    ('if [ 0 != 0 ]; then\n  if x; then\n    a\n  else\n    b\n  fi\nelse\n  c\nfi', ["c"]),
    ('if [ 1 != 0 ]; then\n  if [ 0 = 1 ]; then\n    a\n  fi\n  b\nfi', ["b"]),
    ('if [ 0 != 0 ]; then\n  if x; then a; fi\n  b\nfi\nc', ["c"]),
])
def test_a_shell_branch_on_known_values_is_cut_to_the_one_that_runs(script: str, want: list[str]) -> None:
    assert [x.strip() for x in _read_script(script).split("\n")] == want


def test_fi_inside_an_echo_string_does_not_end_the_if_early() -> None:
    """A ``fi`` in an echo string is not a closer. An unanchored search for ``; fi`` used to drop the depth, so the
    next bare ``fi`` (an inner block's) passed the closing-line check and the branch was cut short."""
    live = (
        'if [ "1" != 0 ]; then\n'
        '  echo "hello fi"\n'
        '  if x; then\n'
        '    echo "x; fi"\n'
        '  fi\n'
        '  b\n'
        'fi\n'
        'c'
    )
    assert [x.strip() for x in _read_script(live).split("\n")] == [
        'echo "hello fi"', "if x; then", 'echo "x; fi"', "fi", "b", "c",
    ]
    dead = 'if [ "0" != 0 ]; then\n  echo "note; fi"\n  kept-out\nelse\n  c\nfi\nd'
    assert [x.strip() for x in _read_script(dead).split("\n")] == ["c", "d"]


@pytest.mark.parametrize("script", [
    'if [ "$X" != 0 ]; then\n  a\nfi',                                # not known here
    'if [ 0 != 0 ]; then\n  a\nelif y; then\n  b\nfi',
    'if [ 0 != 0 ]; then\n  a\nelse b\nfi',
    'if [ 0 != 0 ]; then\n  a',
    'if [ 0 != 0 ]; then\n  a\nfi && b',
    'cat <<E\nif [ 0 != 0 ]; then\n  a\nfi\nE',
])
def test_a_shell_branch_that_cannot_be_read_for_sure_is_kept_whole(script: str) -> None:
    assert _read_script(script) == script


@pytest.mark.parametrize(("with_", "want"), [
    ({}, FAIL),                     # typecheck defaults to false: its steps don't run
    ({"typecheck": False}, FAIL),
    ({"typecheck": True}, PASS),    # argus-ci's mypy runner, typecheck/check.py
])
def test_python_ci_runs_its_type_check_only_when_its_caller_turns_it_on(with_: dict, want: str) -> None:
    """argus-cortex (typecheck: true) read unknown: the step runs `.venv/bin/python "$check" check`, never `mypy`."""
    files = {"src/a.py": "", "tests/test_a.py": ""}
    r = rr.check_ci_type_check(*_python_ci_caller(files, **with_))
    assert r.status == want, r.detail


def test_a_step_gated_on_an_input_counts_by_the_callers_value_else_the_default() -> None:
    called = ("on:\n  workflow_call:\n    inputs:\n      lint:\n        type: boolean\n        default: true\n"
              "      mode:\n        type: string\n        default: ''\njobs:\n  j:\n    if: inputs.mode != 'off'\n"
              "    steps:\n      - if: inputs.lint\n        run: ruff check .\n"
              "      - if: ${{ !inputs.lint }}\n        run: echo no lint\n")
    trees = {"argus-ci": DictTree({".github/workflows/w.yml": called}), "argus-cortex": CORTEX}

    def lint(w: str) -> str:
        files = {"a.py": "", ".github/workflows/ci.yml":
                 "jobs:\n  c:\n    uses: smk762/argus-ci/.github/workflows/w.yml@v1\n" + w}
        return rr.check_ci_lint(DictTree(files), ctx(trees=trees)).status

    assert lint("") == PASS                                   # the default turns it on
    assert lint("    with:\n      lint: false\n") == FAIL     # the caller turns it off
    assert lint("    with:\n      mode: 'off'\n") == FAIL     # the whole job is off
    assert lint("    with:\n      lint: ${{ github.event_name == 'push' }}\n") == PASS  # unknown: may run
    # The repo's own workflow: its inputs aren't known (workflow_dispatch), so nothing is skipped.
    own = {"a.py": "", ".github/workflows/ci.yml": "on: push\njobs:\n  j:\n    steps:\n"
           "      - if: inputs.lint\n        run: ruff check .\n"}
    assert rr.check_ci_lint(DictTree(own), ctx()).status == PASS


def test_a_zero_coverage_floor_on_the_command_line_is_no_threshold() -> None:
    for flag, want in (("--cov-fail-under=0", FAIL), ("--cov-fail-under 0", FAIL), ("--cov-fail-under='0.0'", FAIL),
                       ("--cov-fail-under=70", PASS), ("--fail-under=0", FAIL)):
        files = {"a.py": "", ".github/workflows/ci.yml": f"jobs:\n  t:\n    steps:\n      - run: pytest --cov=a {flag}\n"}
        assert _run_one("coverage_threshold", files, TEST_ENV_READY).status == want, flag


def test_changing_inputs_cannot_recurse_through_own_workflows_forever() -> None:
    files = {
        ".github/workflows/ci.yml": ("jobs:\n  call:\n    uses: ./.github/workflows/a.yml\n"
                                      "    with:\n      value: start\n"),
        ".github/workflows/a.yml": ("on:\n  workflow_call:\n    inputs:\n      value:\n        type: string\n"
                                    "jobs:\n  call:\n    uses: ./.github/workflows/b.yml\n"
                                    "    with:\n      value: ${{ inputs.value }}a\n"),
        ".github/workflows/b.yml": ("on:\n  workflow_call:\n    inputs:\n      value:\n        type: string\n"
                                    "jobs:\n  call:\n    uses: ./.github/workflows/a.yml\n"
                                    "    with:\n      value: ${{ inputs.value }}b\n"),
    }
    ci = rr.read_ci(DictTree(files), ctx())
    assert any("own workflow call depth exceeds" in message for message in ci.unread)


def test_a_composite_actions_inputs_are_strings() -> None:
    """``lint: false`` reaches a composite action as the string 'false', which ``if: inputs.lint`` reads as true."""
    act = ("inputs:\n  lint:\n    default: 'true'\nruns:\n  using: composite\n  steps:\n    - if: inputs.lint\n"
           "      shell: bash\n      run: ruff check .\n")
    trees = {"argus-ci": DictTree({"lint/action.yml": act}), "argus-cortex": CORTEX}
    files = {"a.py": "", ".github/workflows/ci.yml":
             "jobs:\n  j:\n    steps:\n      - uses: smk762/argus-ci/lint@v1\n        with:\n          lint: false\n"}
    assert rr.check_ci_lint(DictTree(files), ctx(trees=trees)).status == PASS


@pytest.mark.parametrize(("gate", "inputs", "given", "want"), [
    ("${{ !!inputs.x }}", "x:\n        type: boolean\n", "x: true", PASS),  # a double negation is the input
    ("inputs.n", "n:\n        type: number\n", "n: '0'", FAIL),       # a number given as a string is still 0
    ("inputs.n", "n:\n        type: number\n", "n: '2'", PASS),
])
def test_a_gate_reads_an_input_as_github_does(gate: str, inputs: str, given: str, want: str) -> None:
    called = (f"on:\n  workflow_call:\n    inputs:\n      {inputs}jobs:\n  j:\n    steps:\n"
              f"      - if: {gate}\n        run: ruff check .\n")
    trees = {"argus-ci": DictTree({".github/workflows/w.yml": called}), "argus-cortex": CORTEX}
    files = {"a.py": "", ".github/workflows/ci.yml":
             f"jobs:\n  c:\n    uses: smk762/argus-ci/.github/workflows/w.yml@v1\n    with:\n      {given}\n"}
    assert rr.check_ci_lint(DictTree(files), ctx(trees=trees)).status == want


def test_a_repos_own_reusable_workflow_is_read_by_its_callers_inputs() -> None:
    """A copy of python-ci.yml in the repo, called with its defaults, runs no type check and no coverage floor."""
    files = {"src/a.py": "", "tests/test_a.py": "", ".github/workflows/_py.yml": PYTHON_CI,
             ".github/workflows/ci.yml": "on: push\njobs:\n  a:\n    uses: ./.github/workflows/_py.yml\n"}
    assert rr.check_ci_type_check(DictTree(files), ctx()).status == FAIL
    assert rr.check_coverage_threshold(DictTree(files), ctx()).status == FAIL
    # Called by nothing here (another repo calls it): read with no inputs known, so every step counts.
    del files[".github/workflows/ci.yml"]
    assert rr.check_ci_type_check(DictTree(files), ctx()).status == PASS


def test_a_zero_vitest_threshold_is_no_threshold() -> None:
    files = {"a.ts": "", ".github/workflows/ci.yml":
             "jobs:\n  t:\n    steps:\n      - run: npx vitest --coverage.thresholds.lines=0\n"}
    assert rr.check_coverage_threshold(DictTree(files), ctx()).status == FAIL


@pytest.mark.parametrize("ref", ["./", ".///"])
@pytest.mark.parametrize("name", ["action.yml", "action.yaml"])
def test_uses_dot_slash_resolves_an_action_at_the_repo_root(ref: str, name: str) -> None:
    """GitHub treats ``uses: ./`` (extra trailing slashes too) as the action defined at the repo root."""
    files = {".github/workflows/ci.yml": f"on: push\njobs:\n  j:\n    steps:\n      - uses: {ref}\n",
             name: "runs:\n  using: composite\n  steps:\n    - run: ruff check .\n      shell: bash\n"}
    got = rr.check_ci_lint(DictTree(files), ctx())
    assert got.status == PASS, got.detail


def test_an_action_the_repos_own_reusable_workflow_uses_is_still_read() -> None:
    """Reading a called-only workflow through its caller must not cost a level: before #932 it was read as a
    top-level workflow, so an action an action of it uses was read too."""
    files = {"a.py": "",
             ".github/workflows/ci.yml": "on: push\njobs:\n  c:\n    uses: ./.github/workflows/_py.yml\n",
             ".github/workflows/_py.yml": "on: workflow_call\njobs:\n  j:\n    steps:\n"
                                          "      - uses: ./.github/actions/lint\n",
             ".github/actions/lint/action.yml": "runs:\n  using: composite\n  steps:\n"
                                                "    - uses: ./.github/actions/ruff\n",
             ".github/actions/ruff/action.yml": "runs:\n  using: composite\n  steps:\n"
                                                "    - run: ruff check .\n      shell: bash\n"}
    assert rr.check_ci_lint(DictTree(files), ctx()).status == PASS


def test_summarize_counts_readiness_levels() -> None:
    try:
        got = rr.summarize({"a": {"name": "a", "level": "ready"}, "b": {"name": "b", "level": "ready"},
                            "c": {"level": None}})
    except KeyError:
        pytest.fail("summarize keyed the histogram on the repo name")
    assert got["by_level"] == {"ready": 2, "unknown": 1}
    assert got["repos"] == 3 and got["unknown"] == ["c"]


def test_reusable_workflow_env_pass_does_not_reexpand_substituted_inputs() -> None:
    """pack-ai-code-auditor-1c9a31cd53: env var substitution must not re-scan text already substituted from inputs."""
    files = {
        ".github/workflows/ci.yml": (
            "on: push\n"
            "jobs:\n"
            "  call:\n"
            "    uses: ./.github/workflows/_reusable.yml\n"
            "    with:\n"
            "      msg: '$TARGET'\n"
            "      target: 'pytest'\n"
        ),
        ".github/workflows/_reusable.yml": (
            "on:\n"
            "  workflow_call:\n"
            "    inputs:\n"
            "      msg: {type: string}\n"
            "      target: {type: string}\n"
            "jobs:\n"
            "  j:\n"
            "    steps:\n"
            "      - env:\n"
            "          TARGET: ${{ inputs.target }}\n"
            "        run: echo '${{ inputs.msg }}'\n"
        ),
    }
    ci = rr.read_ci(DictTree(files), ctx())
    assert "echo '$TARGET'" in ci.commands
    assert "echo 'pytest'" not in ci.commands


def test_check_suite_rules_ci_ignores_comments_and_echo_mentions() -> None:
    comment_only = {
        ".github/workflows/ci.yml": (
            "on: [push]\njobs:\n  j:\n    steps:\n"
            "      - run: |\n"
            "          # python3 .argus-ci/suite-rules/check.py check --root .\n"
            "          echo 'suite-rules/check.py'\n"
            "          python3 -c'pass' .argus-ci/suite-rules/check.py\n"
            "          python3 - .argus-ci/suite-rules/check.py\n"
        ),
    }
    assert rr.check_suite_rules_ci(DictTree(comment_only), ctx()).status == rr.FAIL

    real_exec = {
        ".github/workflows/ci.yml": (
            "on: [push]\njobs:\n  j:\n    steps:\n"
            "      - run: python3 .argus-ci/suite-rules/check.py check --root .\n"
        ),
    }
    assert rr.check_suite_rules_ci(DictTree(real_exec), ctx()).status == rr.PASS

    inline_if = {
        ".github/workflows/ci.yml": (
            "on: [push]\njobs:\n  j:\n    steps:\n"
            "      - run: if [ -f .argus-ci/suite-rules/check.py ]; then python3 .argus-ci/suite-rules/check.py; fi\n"
        ),
    }
    assert rr.check_suite_rules_ci(DictTree(inline_if), ctx()).status == rr.PASS


def test_an_infinite_level_counts_as_unknown_instead_of_raising() -> None:
    """json.loads accepts Infinity/-Infinity, so a malformed stored report can carry an infinite level."""
    repos = json.loads('{"a": {"level": Infinity}, "b": {"level": -Infinity}, "c": {"level": 2}}')
    cmp = rr.compare(repos, {})
    unknown = next(g for g in cmp["by_level"] if g["level"] == "unknown")
    assert unknown["repos"] == ["a", "b"] and unknown["name"] == "unknown"
    assert next(g for g in cmp["by_level"] if g["level"] == "2")["repos"] == ["c"]


@pytest.mark.parametrize(("cmd", "runs"), [
    ("uv run --python 3.12 python suite-rules/check.py", True),
    ("uv run --extra dev --frozen suite-rules/check.py", True),
    ("poetry run -C sub python suite-rules/check.py", True),
    ("uv run --with=pyyaml python suite-rules/check.py", True),
    ("uv run --python 3.12 echo suite-rules/check.py", False),
])
def test_a_runners_option_values_are_not_the_command_it_runs(cmd: str, runs: bool) -> None:
    files = {".github/workflows/ci.yml": f"on: [push]\njobs:\n  j:\n    steps:\n      - run: {cmd}\n"}
    assert rr.check_suite_rules_ci(DictTree(files), ctx()).status == (rr.PASS if runs else rr.FAIL)
