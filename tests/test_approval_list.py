"""The owner's approval list: what is on it and what the other held PRs miss (that its steps land a PR: test_landing_queue)."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import api_app, approval_list, landing_entries, pr_sort, pre_merge_review, review_carry, review_findings
from tests.open_pr_board import GROK, NOW, OPUS, Board, check, install, review

HELD = ("needs-human", "touches-auth")
PENDING_REVIEW = [check(), review("FAILURE", "needs a review")]


@pytest.fixture
def board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Board:
    monkeypatch.setattr(approval_list, "by_label", lambda repo: True)
    return install(tmp_path, monkeypatch)


def _build(board: Board) -> dict:
    return approval_list.build(board.out, now=NOW)


def test_a_row_says_why_it_is_held_who_reviewed_it_and_how_to_land_it(board: Board, monkeypatch) -> None:
    board.add(7, labels=HELD, draft=True, body="Draft: sensitive", days=6,
              checks=[check(), review(note="reviewed at high on 7")])
    head = board.nodes[0]["headRefOid"]
    old = {"at": "2026-12-30T00:00:00+00:00", "repo": "demo", "pr": 7, "reviewer": OPUS, "author": OPUS, "level": "high"}
    monkeypatch.setattr(review_findings, "reviews", lambda out: [
        {**old, "head": "f" * 40, "findings": []},
        {**old, "at": "2026-12-31T00:00:00+00:00", "reviewer": GROK, "head": "e" * 40, "fix_head": head, "source": "route",
         "findings": [{"status": "fixed"}, {"status": "left"}]}])
    [row] = _build(board)["ready"]
    assert (row["number"], row["days"], row["additions"], row["deletions"], row["files"]) == (7, 6, 30, 4, 1)
    assert [h["label"] for h in row["held_for"]] == ["touches-auth"] and row["held_for"][0]["what"]
    r = row["review"]
    assert (r["reviewer"], r["outcome"], r["findings"], r["same_agent"]) == (GROK, "corrected", 2, False)
    assert row["how"] == "label" and "hold-lifted" in " ".join(row["steps"]) and "approved-to-land" in row["steps"][-1]


def test_a_review_that_still_counts_after_a_merge_of_dev_names_its_reviewer(board: Board, monkeypatch) -> None:
    """The status stays green on the merge commit and names the commit that was read: no record names the new head."""
    read = "a" * 40
    comment = {"author_association": "OWNER", "user": {"type": "User", "login": "r"}, "created_at": "2027-01-01T00:00:00Z",
               "body": pre_merge_review.MARKER.format(sha=read, level="high")}
    board.add(7, labels=HELD)
    head = board.nodes[0]["headRefOid"]
    status = pre_merge_review.check({"head": {"sha": head}, "base": {"ref": "dev"}}, ["auditor/api_core.py"], [comment],
                                    carry=lambda: review_carry.Carry(read))
    assert status.state == "success"
    board.nodes[0]["tip"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["nodes"] = [
        check(), review(note=status.description)]
    monkeypatch.setattr(review_findings, "reviews", lambda out: [
        {"at": "2027-01-01T00:00:00+00:00", "repo": "demo", "pr": 7, "reviewer": GROK, "author": OPUS, "level": "high",
         "head": sha, "findings": []} for sha in (read, "b" * 40)])
    [row] = _build(board)["ready"]
    assert row["review"]["state"] == "passed" and row["review"]["reviewer"] == GROK and read[:12] in row["review"]["note"]


def test_what_the_others_miss_is_counted_and_the_nearest_come_first(board: Board) -> None:
    board.add(1, labels=HELD, checks=PENDING_REVIEW, mergeable="CONFLICTING", days=30)
    board.add(2, labels=HELD, checks=PENDING_REVIEW, days=2)
    board.add(3, labels=(*HELD, "needs-evidence"), days=5)
    board.add(4, labels=HELD)
    board.add(5)  # green, not held, and the merge route leaves it to a person
    board.red(6)
    got = _build(board)
    assert [r["number"] for r in got["ready"]] == [4] and [r["number"] for r in got["held"]] == [3, 2, 1]
    assert {m["key"]: (m["count"], m["only"]) for m in got["missing"]} == {"conflict": (1, 0), "review": (2, 1), "evidence": (1, 1)}
    assert [r["number"] for r in got["unheld"]] == [5] and got["groups"] == {"agent": 1, "ready": 1, "person": 4, "moving": 0, "other": 0}


@pytest.mark.parametrize("kw, why", [({"files": ("auditor/limits.py",)}, "code owner"),
                                     ({"files": (".github/workflows/x.yml",)}, "code owner"), ({"fork": True}, "fork")])
def test_what_the_queue_never_lands_is_merged_by_the_owner_on_github(board: Board, kw: dict, why: str) -> None:
    board.add(1, labels=HELD, **kw)
    board.add(2)  # the repo has a PR of an agent's whatever becomes of the first
    [row] = _build(board)["ready"]
    assert row["how"] == "github" and why in row["why"] and "approved-to-land" not in " ".join(row["steps"])


def test_a_repo_whose_only_pr_the_loop_gave_to_a_person_is_on_the_list(board: Board) -> None:
    board.add(1, labels=HELD)
    board.opened[board.nodes[0]["url"]]["needs_human"] = True
    board.save()
    assert [(r["number"], r["author"]) for r in _build(board)["ready"]] == [(1, OPUS)]
    (board.out / "pr_sort" / "demo.json").unlink()
    board.down = True
    assert [u["repo"] for u in _build(board)["unread"]] == ["demo"]


def test_a_repo_github_wont_show_is_named_not_left_out(board: Board) -> None:
    board.add(1, labels=HELD)
    board.down = True
    got = _build(board)
    assert got["ready"] == [] and [u["repo"] for u in got["unread"]] == ["demo"]


@pytest.mark.parametrize("breaks", ["the read", "the sort", "the reviews"])
def test_a_repo_that_cant_be_worked_out_leaves_the_others_on_the_list(board: Board, breaks: str, monkeypatch) -> None:
    board.add(1, labels=HELD)
    where, name = {"the read": (pr_sort, "snapshot"), "the sort": (pr_sort, "rows"),
                   "the reviews": (approval_list.review_records, "listing")}[breaks]
    real = getattr(where, name)

    def one_fails(*args, **kw):
        if "other" in (*args, kw.get("repo")):
            raise ValueError("an odd record")
        return real(*args, **kw)

    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: "owner/demo")
    monkeypatch.setattr(where, name, one_fails)
    got = approval_list.build(board.out, repos=["demo", "other"], now=NOW)
    assert [(r["repo"], r["number"]) for r in got["ready"]] == [("demo", 1)]
    assert got["unread"] == [{"repo": "other", "why": "its PRs couldn't be worked out (ValueError)"}]
    assert sum(got["groups"].values()) == 1, "nothing of a repo that failed is counted"


def test_only_a_repo_in_the_landing_queue_is_approved_by_label() -> None:
    assert approval_list.by_label(landing_entries.load_config().repos[0]) is True
    assert approval_list.by_label("no-such-repo") is False


def test_the_list_is_read_only(board: Board) -> None:
    board.add(1, labels=HELD)
    http = TestClient(api_app.app)
    assert [r["number"] for r in http.get("/audit/prs/approvals.json").json()["ready"]] == [1]
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert http.request(method, "/audit/prs/approvals.json").status_code == 405
