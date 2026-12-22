"""auditor.check_runs: a cancelled run that a later one replaced is not red CI, and nothing else is let off (#1522)."""
from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pytest

from auditor import check_runs, pack_loop, pr_intel, repo_readiness, stranded, unblock


def gh(run: int, conclusion: str | None, name: str = "schema", workflow: str = "PR schema", status: str = "COMPLETED"):
    """A check run as ``gh pr view --json statusCheckRollup`` gives it."""
    return {"__typename": "CheckRun", "name": name, "workflowName": workflow, "status": status,
            "conclusion": conclusion, "detailsUrl": f"https://github.com/o/r/actions/runs/{run}/job/{run}0"}


def gql(run: int, conclusion: str | None, name: str = "schema", workflow: str = "PR schema", status: str = "COMPLETED"):
    """The same from GraphQL with ``check_runs.RUN_FIELDS``."""
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion,
            "checkSuite": {"workflowRun": {"databaseId": run, "workflow": {"name": workflow}}}}


RUNNING = {"conclusion": None, "status": "IN_PROGRESS"}


@pytest.mark.parametrize("make", [gh, gql])
def test_a_cancelled_run_a_later_one_replaced_is_not_red(make) -> None:
    def state(*checks):
        return pack_loop.ci_state({"state": "OPEN", "statusCheckRollup": list(checks)})

    assert state(make(1, "CANCELLED"), make(2, "SUCCESS")) == "green"
    assert state(make(2, "SUCCESS"), make(1, "CANCELLED")) == "green"  # whatever order GitHub lists them in
    assert state(make(1, "CANCELLED"), make(2, "CANCELLED"), make(3, "SUCCESS")) == "green"
    assert state(make(1, "CANCELLED"), make(2, **RUNNING)) == "pending"
    assert state(make(1, "CANCELLED"), make(2, "FAILURE")) == "red"


STILL_RED = {
    "a failure, whatever ran after it": [gh(1, "FAILURE"), gh(2, "SUCCESS")],
    "a cancelled run nothing replaced": [gh(1, "CANCELLED")],
    "the latest run is the cancelled one": [gh(1, "SUCCESS"), gh(2, "CANCELLED")],
    "two cancelled jobs of one run": [gh(1, "CANCELLED"), gh(1, "CANCELLED")],
    "a later skipped run tested nothing": [gh(1, "CANCELLED"), gh(2, "SKIPPED")],
    "another check of the workflow": [gh(1, "CANCELLED", name="a"), gh(2, "SUCCESS", name="b")],
    "another workflow's check of the same name": [gh(1, "CANCELLED"), gh(2, "SUCCESS", workflow="Other")],
    "no workflow known": [gh(1, "CANCELLED", workflow=""), gh(2, "SUCCESS", workflow="")],
    "no run known": [{**gh(1, "CANCELLED"), "detailsUrl": ""}, gh(2, "SUCCESS")],
}


@pytest.mark.parametrize("why", STILL_RED)
def test_what_is_still_red(why: str) -> None:
    assert any(check_runs.is_red(c) for c in check_runs.current(STILL_RED[why]))


def _rollup(*nodes, state: str = "FAILURE", more: bool | None = False):
    contexts = {"nodes": list(nodes)}
    if more is not None:
        contexts["pageInfo"] = {"hasNextPage": more}
    return {"statusCheckRollup": {"state": state, "contexts": contexts}}


def _read(obj) -> str:
    return repo_readiness.rollup_result(obj, "a" * 40).status


def test_the_merge_route_reads_the_rollup_without_replaced_runs() -> None:
    tests = gql(5, "SUCCESS", name="pytest", workflow="Tests")
    old, new = gql(1, "CANCELLED"), gql(2, "SUCCESS")
    assert _read(_rollup(old, new, tests)) == repo_readiness.PASS
    assert _read(_rollup(old, gql(2, **RUNNING), tests)) == repo_readiness.UNKNOWN
    red = repo_readiness.rollup_result(_rollup(old, new, gql(5, "FAILURE", name="pytest")), "a" * 40)
    assert red.status == repo_readiness.FAIL and "pytest" in red.detail and "schema" not in red.detail


NEVER_GREEN = {
    **{why: _rollup(*rows, gql(9, "SUCCESS", name="pytest")) for why, rows in STILL_RED.items()},
    "more checks than were read": _rollup(gql(1, "CANCELLED"), gql(2, "SUCCESS"), more=True),
    "whether there are more isn't known": _rollup(gql(1, "CANCELLED"), gql(2, "SUCCESS"), more=None),
    "a failed commit status": _rollup(gql(1, "CANCELLED"), gql(2, "SUCCESS"),
                                      {"__typename": "StatusContext", "context": "pre-merge review", "state": "FAILURE"}),
    "an outcome not known here": _rollup(gql(1, "CANCELLED"), gql(2, "SUCCESS"), gql(3, "NEW_KIND", name="x")),
    "GitHub says red and nothing was left out": _rollup(gql(2, "SUCCESS")),
    "a check that couldn't be read": _rollup(gql(1, "CANCELLED"), gql(2, "SUCCESS"), None),
}


@pytest.mark.parametrize("why", NEVER_GREEN)
def test_the_merge_route_never_turns_these_green(why: str) -> None:
    assert _read(NEVER_GREEN[why]) == repo_readiness.FAIL


def test_every_reader_leaves_a_replaced_run_out(tmp_path: Path) -> None:
    checks = [gh(1, "CANCELLED"), gh(2, "SUCCESS")]
    review = {"__typename": "StatusContext", "context": pack_loop.pre_merge_review.STATUS_CONTEXT, "state": "FAILURE"}
    assert pack_loop.review_only({"statusCheckRollup": [*checks, review]})
    assert "runs/1/" not in pack_loop.failure_detail({"statusCheckRollup": checks}, tmp_path)
    assert stranded.pr_items("r", tmp_path, [{"number": 1, "statusCheckRollup": checks}]) == []

    node = {"number": 1, "mergeable": "MERGEABLE", "baseRefName": "dev", "headRefName": "h",
            "commits": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": checks}}}}]}}
    (pr,) = pr_intel.fetch_repo_prs(lambda _q, _v: {"repository": {"pullRequests": {"nodes": [node]}}}, "r", "o/r")
    assert pr.failed_checks == [] and pr.pending_checks == 0


def test_every_graphql_read_of_the_checks_asks_which_run_they_belong_to(monkeypatch) -> None:
    asked = [repo_readiness.ROLLUP_QUERY]

    def call(query, _variables):
        asked.append(query)
        return {"repository": {"pullRequests": {"nodes": []}, "pullRequest": {"state": "OPEN"}}}

    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setattr(pr_intel, "github_graphql", lambda *_a, **_k: call)
    unblock.gh_view("https://github.com/o/r/pull/1")
    pr_intel.fetch_repo_prs(call, "r", "o/r")
    assert len(asked) == 3 and all(check_runs.RUN_FIELDS in q for q in asked)
    assert "hasNextPage" in repo_readiness.ROLLUP_QUERY


def _answers(monkeypatch, *errors, data) -> None:
    body = json.dumps({"data": data, "errors": list(errors)}).encode()
    monkeypatch.setattr(pr_intel.http_open, "urlopen", lambda *_a, **_k: io.BytesIO(body))


def test_a_token_that_may_not_read_workflow_runs_still_reads_the_checks(monkeypatch) -> None:
    """In a private repo the runs need Actions: read, which the merge App's token hasn't: CI then reads as GitHub
    reports it, and any other refusal is still an error."""
    path = ["repository", "object", "statusCheckRollup", "contexts", "nodes", 0, "checkSuite", "workflowRun"]
    run = {"type": "FORBIDDEN", "path": path, "message": "Resource not accessible by integration"}
    issues = {**run, "path": ["repository", "issues"]}

    def read(*checks, state):
        rows = [{**c, "checkSuite": {"workflowRun": None}} for c in checks]
        data = {"repository": {"object": _rollup(*rows, state=state)}}
        _answers(monkeypatch, run, data=data)
        return _read(pr_intel.github_graphql("t")("q", {})["repository"]["object"])

    assert read(gql(2, "SUCCESS"), state="SUCCESS") == repo_readiness.PASS
    assert read(gql(1, "CANCELLED"), gql(2, "SUCCESS"), state="FAILURE") == repo_readiness.FAIL

    _answers(monkeypatch, run, issues, data={"repository": {}})
    with pytest.raises(pr_intel.GraphQLError) as refused:
        pr_intel.github_graphql("t")("q", {})
    assert refused.value.only_issues_refused
    _answers(monkeypatch, run, data=None)
    with pytest.raises(pr_intel.GraphQLError):
        pr_intel.github_graphql("t")("q", {})


def test_only_check_runs_says_which_outcomes_are_red() -> None:
    src = Path(check_runs.__file__).parent
    own = [str(p.relative_to(src)) for p in sorted(src.rglob("*.py"))
           if p.name != "check_runs.py" and re.search(r"[\"']STARTUP_FAILURE[\"']", p.read_text(encoding="utf-8"))]
    assert own == [], f"use auditor.check_runs instead of a list of red outcomes: {own}"
