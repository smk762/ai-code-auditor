"""Open PRs sorted into what an agent can do, what waits for a person, and what only the owner's word holds up."""
from __future__ import annotations

import json
import subprocess
import threading
import urllib.error
from datetime import timedelta
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

import pytest

from auditor import pr_lease, pr_sort, stale_grants
from auditor.agent_pack import write_pack
from tests.open_pr_board import GROK, HAIKU, NOW, OPUS, Board, check, install, review
from tests.test_agent_pack import _mk_pack

READ = pr_sort.read_github  # the real one: every test gets one that refuses to (conftest)
RED = [check(conclusion="FAILURE"), review()]


@pytest.fixture
def board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Board:
    return install(tmp_path, monkeypatch)


@pytest.mark.parametrize("kw, need", [
    ({"checks": RED}, "red"),
    ({"mergeable": "CONFLICTING"}, "conflict"),
    ({"labels": ("test-missing", "needs-evidence")}, "test_missing"),
    ({"checks": [check(), review("FAILURE", "needs /code-review high --fix on abc")]}, "review"),
])
def test_what_an_agent_can_move_is_agent_work(board: Board, kw: dict, need: str) -> None:
    board.add(1, **kw)
    row = board.rows()[1]
    assert (row["group"], row["need"], row["author"]) == ("agent", need, OPUS)


@pytest.mark.parametrize("kw, group", [
    ({"labels": ("needs-human",)}, "person"),
    ({"labels": ("needs-human", "touches-auth")}, "person"),  # the fix loop may repair it; it still waits for a person
    ({"labels": ("human-only",)}, "person"),
    ({"labels": ("approved-to-land",)}, "moving"),
    ({"labels": ("blocked-by-dev",)}, "moving"),
    ({"labels": ("waiting-for-pr",)}, "moving"),
    ({"labels": ("ci-fix-in-progress",), "draft": True}, "moving"),
    ({"checks": [check(conclusion=None), review()], "labels": ()}, "moving"),
    ({"fork": True}, "other"),
    ({"tracked": False}, "other"),
    ({"draft": True}, "person"),
])
def test_what_waits_or_moves_by_itself_is_not_agent_work(board: Board, kw: dict, group: str) -> None:
    board.add(1, **{"checks": RED, **kw})
    assert board.rows()[1]["group"] == group


@pytest.mark.parametrize("kw, group", [
    ({"body": "Draft: sensitive"}, "agent"),
    ({"body": "Draft: sensitive", "labels": ("needs-human", "touches-auth")}, "person"),  # a hold always wins
    ({"body": "Draft: blocked on #9"}, "person"),
    ({"body": "Draft: sensitive", "checks": [check(), review()]}, "person"),  # nothing on it to work
])
def test_a_stale_draft_is_agent_work_while_the_nightly_duty_lists_it(board: Board, kw: dict, group: str) -> None:
    """As ``unblock_list`` offers it then, so what the cap counts and what it sends an agent to are the same PRs."""
    board.add(1, **{"checks": RED, "draft": True, **kw})
    assert board.rows()[1]["group"] == "person"
    stale_grants.grant(board.out, board.nodes[0]["url"], now=NOW, until=NOW + timedelta(days=5), held=False)
    assert board.rows()[1]["group"] == group
    stale_grants.grant(board.out, board.nodes[0]["url"], now=NOW - timedelta(days=9), until=NOW - timedelta(days=4), held=False)
    assert board.rows()[1]["group"] == "person"


def test_a_pr_with_a_live_lease_is_being_worked(board: Board) -> None:
    board.red(1)
    url = board.nodes[0]["url"]
    lease = pr_lease.claim(board.out, url, OPUS, now=NOW)
    assert board.rows()[1]["group"] == "moving"
    pr_lease.release(board.out, url, OPUS, lease["token"])
    assert board.rows()[1]["group"] == "agent"


@pytest.mark.parametrize("label", ["test-missing", "test-failing"])
def test_a_pr_whose_test_is_in_waits_for_the_sweep_that_takes_its_label_off(board: Board, label: str) -> None:
    def group(status: str, swept: str) -> str:
        write_pack(_mk_pack("pack-a", repo="demo", status=status), board.out, preserve_status=False)
        prs = {board.nodes[0]["url"]: {"head": swept, "result": "weak"}} if swept else {}
        (board.out / "awaiting_evidence.json").write_text(json.dumps({"prs": prs}))
        return board.rows()[1]["group"]

    board.add(1, labels=(label,), body="| `pack-a` |")
    head = board.nodes[0]["headRefOid"]
    assert group("unverified", "") == "agent", "its test is still to be written"
    assert group("unverified", head) == group("resolved", head) == "agent", "the sweep tries a commit once"
    assert group("resolved", "") == "moving", "proven by validate_patch"
    assert group("unverified", "f" * 40) == "moving", "a commit the sweep hasn't tried"


def test_work_nobody_may_take_is_a_persons(board: Board) -> None:
    """A red PR is its author's alone: one whose author is no listed model, and that no loop runs, waits for a person.
    Its review would be anyone's."""
    for number, checks in ((1, RED), (2, [check(), review("FAILURE", "needs a review")])):
        board.add(number, author="codex:gpt-9", checks=checks)
    got = board.rows()
    assert got[1]["group"] == "person" and "no session" in got[1]["why"]
    assert got[2]["group"] == "agent" and got[2]["need"] == "review"


def test_a_green_pr_counts_only_where_the_merge_route_would_take_it(board: Board) -> None:
    for number in (1, 2, 3):
        board.add(number)
    board.routed[1] = {"would_merge": True, "agent": HAIKU, "codes": [], "reasons": []}
    board.routed[3] = {"would_merge": False, "agent": None, "codes": ["pr_unreadable"], "reasons": ["?"]}
    got = board.rows()
    assert (got[1]["group"], got[1]["need"], got[1]["author"]) == ("agent", "merge", HAIKU)  # its credited agent asks
    assert got[2]["group"] == "person" and "rank is pr" in got[2]["why"]
    assert got[3]["group"] == "person" and "isn't known" in got[3]["why"]


def test_the_routes_answer_is_kept_for_its_commit_and_asked_again_later(board: Board, monkeypatch) -> None:
    board.add(1)
    asked: list[int] = []

    def route(repo: str, pr: int) -> dict:
        asked.append(pr)
        return {"would_merge": len(asked) == 1, "agent": OPUS, "codes": [] if len(asked) == 1 else ["internal_error"], "reasons": []}

    def at(minutes: float) -> dict:
        when = NOW + timedelta(minutes=minutes)
        return pr_sort.snapshot(board.out, "demo", max_age_s=0, route=route, now=when)["route"]

    first = at(0)
    assert at(5) == first and asked == [1]
    assert at(15) == first and asked == [1, 1]  # an answer it couldn't work out doesn't replace the one it had


@pytest.mark.parametrize("kw, missing", [
    ({}, []),
    ({"draft": True, "body": "Draft: sensitive. A person reviews it."}, []),
    ({"draft": True, "labels": ("needs-human", "touches-auth")}, []),  # the label gives the reason
    ({"draft": True}, ["draft"]),
    ({"draft": True, "body": "Draft: blocked"}, ["draft"]),
    ({"draft": True, "body": "Draft: evidence"}, ["evidence"]),
    *(({"draft": True, "body": f"Draft: {line}"}, ["draft"]) for line in (
        "sensitive, needs #3180 first", "waiting for #99", "sensitive. Depends on #7", "sensitive. It is stacked on #7.")),
    ({"draft": True, "body": "Draft: sensitive. It changes the claim route, so the owner merges it."}, []),
    ({"draft": True, "body": "Draft: evidence\n\n| `pack-demo-0123456789` |"}, []),  # its pack's label is off: proven
    ({"labels": ("needs-human", "needs-evidence", "test-timeout")}, ["evidence"]),
    ({"checks": [check(), review("FAILURE", "needs a review")]}, ["review"]),
    ({"checks": [check()]}, ["review"]),
    ({"checks": RED}, ["ci"]),
    ({"checks": [check(conclusion=None), review()]}, ["ci"]),
    ({"checks": [review()]}, ["ci"]),
    ({"mergeable": "CONFLICTING"}, ["conflict"]),
    ({"mergeable": "UNKNOWN"}, ["unknown"]),
    ({"labels": ("needs-human", "waiting-for-pr")}, ["waits"]),
    ({"labels": ("needs-human", "validation-in-progress")}, ["working"]),
    ({"latestOpinionatedReviews": {"nodes": [{"state": "CHANGES_REQUESTED", "author": {"__typename": "User"}}]}}, ["changes"]),
    ({"reviewThreads": {"nodes": [{"isResolved": False, "isOutdated": False,
                                   "comments": {"nodes": [{"author": {"__typename": "User"}}]}}]}}, ["changes"]),
    ({"reviewThreads": {"nodes": [{"isResolved": False, "isOutdated": False,
                                   "comments": {"nodes": [{"author": {"__typename": "Bot"}}]}}]}}, []),
])
def test_a_held_pr_is_ready_only_when_nothing_but_the_owners_word_is_missing(board: Board, kw: dict, missing: list[str]) -> None:
    board.add(1, **{"labels": ("needs-human",), **kw})
    row = board.rows()[1]
    assert row["missing"] == missing and row["group"] == ("person" if missing else "ready")


def test_checks_of_an_older_commit_say_nothing_about_the_newest(board: Board) -> None:
    node = board.add(1, labels=("needs-human",))
    node["tip"]["nodes"][0]["commit"]["oid"] = "0" * 40
    assert board.rows()[1]["missing"] == ["ci", "review"]


def test_a_repo_with_no_review_check_misses_no_review_and_says_so(board: Board) -> None:
    board.add(1, labels=("needs-human",), checks=[check()])
    board.reviews_here = False
    row = board.rows()[1]
    assert row["group"] == "ready" and row["review"] == "not_recorded" and "no review is recorded" in row["review_note"]


def test_one_the_loop_gave_to_a_person_keeps_its_author_and_is_nobodys_work(board: Board) -> None:
    board.red(1)
    board.red(2, labels=("needs-human",))
    for pr in board.opened.values():
        pr["needs_human"] = True
    board.save()
    got = board.rows()
    assert (got[1]["group"], got[1]["author"]) == ("person", OPUS) == (got[2]["group"], got[2]["author"])
    assert pr_sort.tracked_count(board.out, "demo") == 0


def test_a_green_pr_a_person_wants_changed_is_not_ready_to_merge(board: Board) -> None:
    board.add(1, latestOpinionatedReviews={"nodes": [{"state": "CHANGES_REQUESTED", "author": {"__typename": "User"}}]})
    board.routed[1] = {"would_merge": True, "agent": OPUS, "codes": [], "reasons": []}
    row = board.rows()[1]
    assert row["group"] == "person" and "asked for a change" in row["why"]


def test_one_read_serves_everyone_for_a_while_and_a_failed_one_is_remembered(board: Board) -> None:
    board.red(1)

    def ask(seconds: float) -> dict:
        return pr_sort.snapshot(board.out, "demo", now=NOW + timedelta(seconds=seconds))

    ask(0), ask(60)
    assert board.reads == 1
    board.down = True
    for seconds in (100, 130):  # the read fails, and isn't tried again at once
        with pytest.raises(pr_sort.Unreadable):
            ask(seconds)
    assert board.reads == 2
    board.down = False
    assert len(ask(170)["prs"]) == 1 and board.reads == 3


def test_every_page_is_read_and_a_list_cut_short_is_no_answer() -> None:
    pages = {"more": True, "n": 0}

    def call(query: str, variables: dict, timeout_s: float) -> dict:
        pages["n"] += 1
        more = pages["more"] or pages["n"] == 1
        return {"repository": {"dev": {"target": {"statusCheckRollup": {"state": "FAILURE"}}}, "owners": {"text": "x"},
                               "pullRequests": {"pageInfo": {"hasNextPage": more, "endCursor": str(pages["n"])},
                                                "nodes": [{"number": pages["n"], "mergeable": "MERGEABLE"}]}}}

    with pytest.raises(LookupError):
        READ("owner/demo", call=call)
    pages.update(more=False, n=0)
    got = READ("owner/demo", call=call)
    assert [p["number"] for p in got["prs"]] == [1, 2] and got["dev_red"] is True


def _repo(**more) -> dict:
    return {"dev": {"target": {"statusCheckRollup": None}}, "owners": None, "workflows": None,
            "pullRequests": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}, **more}


@pytest.mark.parametrize("states, red", [
    (["FAILURE", "SUCCESS"], True), (["SUCCESS", "FAILURE"], False), (["PENDING", "FAILURE"], True),
    ([None, "EXPECTED", "ERROR", "SUCCESS"], True), (["PENDING", "SUCCESS", "FAILURE"], False), (["PENDING", None], False)])
def test_dev_is_red_by_its_newest_commit_whose_ci_finished(states: list, red: bool) -> None:
    at: dict = {}
    for state in reversed(states):
        at = {"statusCheckRollup": {"state": state} if state else None, "parents": {"nodes": [at] if at else []}}
    assert READ("owner/demo", call=lambda *_: {"repository": _repo(dev={"target": at})})["dev_red"] is red


def _flow(name: str, text: str | None) -> dict:
    return {"entries": [{"name": "lint.yml", "object": {"text": "name: Lint"}}, {"name": name, "object": {"text": text}}]}


@pytest.mark.parametrize("more, here", [
    ({"workflows": None}, False),
    ({"workflows": _flow("tests.yml", "name: Tests")}, False),
    ({"workflows": _flow("pre-merge-review.yml", "name: x")}, True),
    ({"workflows": _flow("gates.yml", "run: python -m auditor.pre_merge_review")}, True),
    ({"workflows": _flow("gates.yml", None)}, True),  # can't be read, so it may be the one
    ({"workflows": {}}, True),
    ({"workflows": None, "dev": None}, True),
])
def test_a_repo_has_no_review_check_only_when_its_workflows_say_so(more: dict, here: bool) -> None:
    assert READ("owner/demo", call=lambda *_: {"repository": _repo(**more)})["reviews_here"] is here


def _gh_504() -> Exception:
    return subprocess.CalledProcessError(1, "gh", stderr="gh: Gateway Timeout (HTTP 504)")


def _http(code: int) -> Exception:
    return urllib.error.HTTPError("https://api.github.com/graphql", code, "no", Message(), None)


@pytest.mark.parametrize("errors, asked, fails", [
    ([_http(504)], 2, False), ([_gh_504()], 2, False), ([_http(502), _http(504)], 2, True), ([_http(403)], 1, True)])
def test_a_server_error_is_asked_again_once(monkeypatch: pytest.MonkeyPatch, errors: list, asked: int, fails: bool) -> None:
    monkeypatch.setattr(pr_sort, "RETRY_WAIT_S", 0)
    left, calls = list(errors), []

    def call(query: str, variables: dict, timeout_s: float) -> dict:
        calls.append(timeout_s)
        if left:
            raise left.pop(0)
        return {"repository": _repo()}

    if fails:
        with pytest.raises((urllib.error.HTTPError, subprocess.CalledProcessError)):
            READ("owner/demo", call=call)
    else:
        assert READ("owner/demo", call=call)["prs"] == []
    assert len(calls) == asked


def test_a_read_and_the_routes_answers_fit_in_the_time_an_mcp_tool_has(board: Board, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import mcp_server

    assert pr_sort.READ_BUDGET_S + pr_sort.ROUTE_BUDGET_S + 5 < mcp_server.CALL_TIMEOUT_S
    clock = [0.0]
    monkeypatch.setattr(pr_sort, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda s: None))

    def slow(query: str, variables: dict, timeout_s: float) -> dict:
        clock[0] += timeout_s  # every call takes all it was given
        return {"repository": _repo(pullRequests={"pageInfo": {"hasNextPage": True, "endCursor": "x"}, "nodes": []})}

    with pytest.raises(TimeoutError):
        READ("owner/demo", call=slow)
    assert clock[0] <= pr_sort.READ_BUDGET_S

    done = threading.Event()
    monkeypatch.setattr(pr_sort, "ROUTE_BUDGET_S", 0.05)
    board.add(1)
    snap = pr_sort.snapshot(board.out, "demo", now=NOW, route=lambda repo, n: {"would_merge": True} if done.wait(20) else {})
    done.set()
    assert snap["route"] == {}, "an answer that isn't in by then isn't known"


def test_what_github_hasnt_worked_out_yet_is_asked_again_before_it_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    """After dev moves every open PR reads UNKNOWN at first, and a conflict among them would go unseen."""
    asked: list[list[str]] = []
    nodes = [{"id": f"PR_{n}", "number": n, "mergeable": "UNKNOWN" if n > 1 else "MERGEABLE"} for n in (1, 2, 3)]

    def call(query: str, variables: dict, timeout_s: float) -> dict:
        if "ids" in variables:
            asked.append(variables["ids"])
            return {"nodes": [{"number": 2, "mergeable": "CONFLICTING"}, {"number": 3, "mergeable": "UNKNOWN"}]}
        return {"repository": {"dev": None, "owners": None,
                               "pullRequests": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}

    monkeypatch.setattr(pr_sort, "SETTLE_WAIT_S", 0)
    got = {p["number"]: p["mergeable"] for p in READ("owner/demo", call=call)["prs"]}
    assert got == {1: "MERGEABLE", 2: "CONFLICTING", 3: "UNKNOWN"} and asked == [["PR_2", "PR_3"], ["PR_3"]]


def test_only_its_own_repo_and_oldest_first(board: Board) -> None:
    board.red(5, days=1)
    board.red(7, days=9, author=GROK)
    snap = pr_sort.snapshot(board.out, "demo", now=NOW)
    assert [(r["number"], r["days"]) for r in pr_sort.rows(board.out, "demo", snap, now=NOW)] == [(7, 9), (5, 1)]
    with pytest.raises(pr_sort.Unreadable, match="no GitHub mirror"):
        pr_sort.snapshot(board.out, "elsewhere")
