"""A PR lacking evidence shows that a validate_patch run is on it, and is a draft meanwhile (auditor/validation_progress.py)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from auditor import merge_trust, pr_labels, pr_lease, pr_state, validation_progress
from tests.test_pack_attempts import BREAKS, _endpoint
from tests.test_pr_labels import PACK, REPO, _pack, _validated
from tests.test_pr_state import STALE, URL, Forge

ON = pr_labels.VALIDATING


class Github(Forge):
    """The forge, its draft flag too."""

    refuse_ready = refuse_draft = False

    def _by(self, node_id: str) -> dict[str, Any]:
        return next(p for p in self.prs.values() if p["node_id"] == node_id)

    def mark_draft(self, node_id: str) -> None:
        if self.refuse_draft:
            raise OSError("GitHub: 502")
        self._by(node_id)["draft"] = True

    def mark_ready(self, node_id: str) -> None:
        if self.refuse_ready:
            raise OSError("GitHub: 502")
        self._by(node_id)["draft"] = False

    def comment(self, slug: str, number: int, body: str) -> None:
        pass


@pytest.fixture
def gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Github:
    f = Github()
    monkeypatch.setenv("AI_AUDIT_VALIDATION_LABEL", "1")
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: f"acme/{repo}")
    monkeypatch.setattr(merge_trust, "fetch_pr", f.fetch)
    monkeypatch.setattr("auditor.awaiting_evidence.GitHubHub", lambda *_a: f)
    _pack(tmp_path)
    return f


def _begin(out: Path, packs: tuple[str, ...] = (PACK,)) -> str:
    run = validation_progress.begin(out, repo=REPO, packs=packs)
    validation_progress.wait(30)
    return run


def _end(out: Path, run: str) -> None:
    validation_progress.end(out, run)
    validation_progress.wait(30)


def _pass(out: Path, gh: Github) -> None:
    pr_state.run(out, hub=gh, owner="acme", repos={REPO})


def test_every_in_progress_label_is_the_same_blue() -> None:
    blue = {n for n, lb in pr_labels.LABELS.items() if lb.color == "1D76DB"}
    assert blue == {n for n in pr_labels.LABELS if n.endswith("-in-progress")} == pr_labels.UNDER_WAY


def test_a_run_that_proves_the_pr_gives_it_back_ready_without_its_evidence_labels(tmp_path: Path, gh: Github) -> None:
    pr = gh.add(1, labels=["needs-human", "touches-secrets", *sorted(STALE)])
    run = _begin(tmp_path)
    assert ON in pr["labels"] and STALE <= set(pr["labels"]) and pr["draft"]
    _validated(tmp_path, pr["diff"])
    _end(tmp_path, run)
    assert pr["labels"] == ["needs-human", "touches-secrets"] and not pr["draft"]


def test_a_run_that_proves_nothing_leaves_the_evidence_labels(tmp_path: Path, gh: Github) -> None:
    pr = gh.add(1, labels=sorted(STALE))
    _end(tmp_path, _begin(tmp_path))
    assert set(pr["labels"]) == STALE and not pr["draft"]


@pytest.mark.parametrize("body", ["Draft: sensitive\n", "no reason given\n"])
def test_a_draft_of_its_own_accord_is_labelled_and_stays_a_draft(tmp_path: Path, gh: Github, body: str) -> None:
    pr = gh.add(1, labels=sorted(STALE), draft=True, body=body)
    run = _begin(tmp_path)
    assert ON in pr["labels"]
    _validated(tmp_path, pr["diff"])
    _end(tmp_path, run)
    assert pr["labels"] == [] and pr["draft"]


def test_a_draft_that_waited_on_evidence_alone_is_made_ready_once_proven(tmp_path: Path, gh: Github) -> None:
    pr = gh.add(1, labels=sorted(STALE), draft=True, body="Draft: evidence\n")
    run = _begin(tmp_path)
    _validated(tmp_path, pr["diff"])
    assert pr["draft"]
    _end(tmp_path, run)
    assert pr["labels"] == [] and not pr["draft"]


def test_a_push_nobody_labelled_yet_is_seen(tmp_path: Path, gh: Github) -> None:
    pr = gh.add(1)  # its evidence is stale, and no label says so
    _begin(tmp_path)
    assert set(pr["labels"]) == {ON, *STALE} and pr["draft"]


def test_the_last_of_two_runs_unmarks(tmp_path: Path, gh: Github) -> None:
    pr = gh.add(1, labels=sorted(STALE))
    first, second = _begin(tmp_path), _begin(tmp_path)
    _end(tmp_path, first)
    assert ON in pr["labels"] and pr["draft"]
    _end(tmp_path, second)
    assert ON not in pr["labels"] and not pr["draft"]


@pytest.mark.parametrize("label", [pr_labels.HUMAN_ONLY, pr_labels.APPROVED_TO_LAND, pr_labels.WAITING_FOR_PR,
                                   *sorted(pr_labels.IN_PROGRESS)])
def test_a_pr_someone_else_has_is_left_alone(tmp_path: Path, gh: Github, label: str) -> None:
    pr = gh.add(1, labels=[label, *sorted(STALE)])
    _end(tmp_path, _begin(tmp_path))
    assert gh.writes() == [] and not pr["draft"]


def test_other_prs_and_proven_ones_are_left_alone(tmp_path: Path, gh: Github) -> None:
    other = gh.add(1, labels=sorted(STALE), messages=["x\n\nPack: pack-demo-ffffffffff\n"])
    proven = gh.add(2)
    _validated(tmp_path, proven["diff"])
    _begin(tmp_path)
    assert set(other["labels"]) == STALE and not other["draft"]
    assert proven["labels"] == [] and not proven["draft"]


def test_one_a_person_took_during_the_run_stays_a_draft(tmp_path: Path, gh: Github) -> None:
    pr = gh.add(1, labels=sorted(STALE))
    run = _begin(tmp_path)
    pr["labels"].append(pr_labels.HUMAN_ONLY)
    _end(tmp_path, run)
    assert ON not in pr["labels"] and pr_labels.HUMAN_ONLY in pr["labels"] and pr["draft"]


def test_the_pass_marks_a_pr_opened_during_the_run_and_leaves_it_until_the_end(tmp_path: Path, gh: Github) -> None:
    run = _begin(tmp_path)
    pr = gh.add(1, labels=sorted(STALE))
    _pass(tmp_path, gh)
    assert ON in pr["labels"] and pr["draft"]
    gh.calls.clear()
    _pass(tmp_path, gh)
    assert gh.writes() == []
    _end(tmp_path, run)
    assert set(pr["labels"]) == STALE and not pr["draft"]


def test_a_run_the_api_restart_cut_is_unmarked_by_the_pass(tmp_path: Path, gh: Github) -> None:
    pr = gh.add(1, labels=sorted(STALE))
    _begin(tmp_path)
    validation_progress.forget_runs(tmp_path)
    _pass(tmp_path, gh)
    assert set(pr["labels"]) == STALE and not pr["draft"]


def test_a_run_past_its_limit_no_longer_counts(tmp_path: Path, gh: Github) -> None:
    pr = gh.add(1, labels=sorted(STALE))
    run = _begin(tmp_path)
    file = tmp_path / validation_progress.NAME
    state = json.loads(file.read_text())
    state["runs"][run]["until"] = "2026-01-01T00:00:00+00:00"
    file.write_text(json.dumps(state))
    _pass(tmp_path, gh)
    assert ON not in pr["labels"] and not pr["draft"]


def test_run_expiry_compares_datetimes_not_iso_strings(tmp_path: Path, gh: Github) -> None:
    from datetime import UTC, datetime, timedelta, timezone

    pr = gh.add(1, labels=sorted(STALE))
    run = _begin(tmp_path)
    file = tmp_path / validation_progress.NAME
    state = json.loads(file.read_text())
    # 1 hour in the past, formatted in +02:00 so it sorts lexicographically *after* UTC now.
    expired_ahead = (datetime.now(UTC) - timedelta(hours=1)).astimezone(timezone(timedelta(hours=2))).isoformat()
    state["runs"][run]["until"] = expired_ahead
    file.write_text(json.dumps(state))
    _pass(tmp_path, gh)
    assert ON not in pr["labels"] and not pr["draft"]


@pytest.mark.parametrize(("body", "draft"), [("Fixes it.\n", False), ("Draft: sensitive\n", True)])
def test_with_the_record_lost_the_body_says_whether_it_was_a_draft(tmp_path: Path, gh: Github, body: str,
                                                                   draft: bool) -> None:
    pr = gh.add(1, labels=[ON, *sorted(STALE)], draft=True, body=body)
    _pass(tmp_path, gh)
    assert ON not in pr["labels"] and pr["draft"] is draft


def test_a_state_write_failure_does_not_leave_the_run_counting(tmp_path: Path, gh: Github,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    pr = gh.add(1, labels=sorted(STALE))
    run = _begin(tmp_path)
    real_write = validation_progress.atomic_write_text
    failed = True

    def write_once(*args: Any, **kwargs: Any) -> None:
        nonlocal failed
        if failed:
            failed = False
            raise OSError("temporary state write failure")
        real_write(*args, **kwargs)

    monkeypatch.setattr(validation_progress, "atomic_write_text", write_once)
    validation_progress.end(tmp_path, run)
    validation_progress.wait(30)
    assert json.loads((tmp_path / validation_progress.NAME).read_text())["runs"] == {}
    assert ON not in pr["labels"] and not pr["draft"]


def test_a_failed_write_keeps_the_label_and_the_next_pass_finishes(tmp_path: Path, gh: Github) -> None:
    pr = gh.add(1, labels=sorted(STALE))
    run = _begin(tmp_path)
    gh.refuse_ready = True
    _end(tmp_path, run)
    assert ON in pr["labels"] and pr["draft"]
    gh.refuse_ready = False
    _pass(tmp_path, gh)
    assert ON not in pr["labels"] and not pr["draft"]


def test_a_pr_read_without_its_node_id_stays_marked_until_it_can_be_made_ready(
        tmp_path: Path, gh: Github, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    real = gh.mark_ready
    monkeypatch.setattr(gh, "mark_ready", lambda node_id: (asked.append(node_id), real(node_id)))
    pr = gh.add(1, labels=sorted(STALE))  # ready before the run, so it is to be given back ready
    run = _begin(tmp_path)
    node_id = pr.pop("node_id")
    _validated(tmp_path, pr["diff"])
    _end(tmp_path, run)
    assert asked == [] and ON in pr["labels"] and pr["draft"]  # GitHub is never asked about a PR with no name
    pr["node_id"] = node_id
    _pass(tmp_path, gh)
    assert asked == [node_id] and ON not in pr["labels"] and not pr["draft"]


def test_a_merged_pr_only_loses_the_label(tmp_path: Path, gh: Github) -> None:
    pr = gh.add(1, labels=sorted(STALE), merged=True)
    run = _begin(tmp_path)
    pr["state"] = "closed"
    _end(tmp_path, run)
    assert ON not in pr["labels"] and set(pr["labels"]) == STALE and pr["draft"]


@pytest.mark.parametrize("body", ["Fixes it.\n", "Draft: evidence\n"])
def test_a_pr_a_session_took_meanwhile_is_given_back_once_its_lease_ends(tmp_path: Path, gh: Github, body: str) -> None:
    pr = gh.add(1, labels=sorted(STALE), draft=body.startswith("Draft"), body=body)
    run = _begin(tmp_path)
    lease = pr_lease.claim(tmp_path, pr["url"], "claude-code:x")
    _validated(tmp_path, pr["diff"])
    _end(tmp_path, run)
    _pass(tmp_path, gh)
    assert pr["draft"] and ON in pr["labels"]
    pr_lease.release(tmp_path, pr["url"], "claude-code:x", lease["token"])
    _pass(tmp_path, gh)
    assert not pr["draft"] and pr["labels"] == []


def test_a_pr_a_session_holds_is_not_marked(tmp_path: Path, gh: Github) -> None:
    pr = gh.add(1, labels=sorted(STALE))
    pr_lease.claim(tmp_path, pr["url"], "claude-code:x")
    _begin(tmp_path)
    assert gh.writes() == [] and not pr["draft"]


def test_a_persons_pr_that_mentions_the_pack_is_left_alone(tmp_path: Path, gh: Github) -> None:
    pr = gh.add(1, messages=["mine\n"], body=f"A follow-up to {PACK}.\n")
    _begin(tmp_path)
    _pass(tmp_path, gh)
    assert pr["labels"] == [] and not pr["draft"]


@pytest.mark.parametrize("passes", [0, 2])
def test_a_label_a_person_took_off_stays_off_and_the_pr_is_ready_at_the_end(tmp_path: Path, gh: Github,
                                                                            passes: int) -> None:
    pr = gh.add(1, labels=sorted(STALE))
    run = _begin(tmp_path)
    pr["labels"].remove(ON)
    for _ in range(passes):
        _pass(tmp_path, gh)
    assert ON not in pr["labels"]
    _end(tmp_path, run)
    assert not pr["draft"] and ON not in pr["labels"]


def test_a_pr_whose_label_a_person_took_off_is_not_acted_on_while_running(tmp_path: Path, gh: Github) -> None:
    pr = gh.add(1, labels=sorted(STALE))
    gh.refuse_draft = True
    run = _begin(tmp_path)
    assert ON in pr["labels"] and not pr["draft"]
    pr["labels"].remove(ON)  # a person took it off
    gh.refuse_draft = False
    _pass(tmp_path, gh)
    gh.read.clear()
    gh.calls.clear()
    _pass(tmp_path, gh)
    assert gh.read == [] and gh.writes() == [] and not pr["draft"] and ON not in pr["labels"]
    _end(tmp_path, run)
    assert not pr["draft"] and ON not in pr["labels"]


def test_a_draft_github_refused_is_made_by_the_next_pass_and_one_a_person_readied_is_not(tmp_path: Path,
                                                                                         gh: Github) -> None:
    pr = gh.add(1, labels=sorted(STALE))
    gh.refuse_draft = True
    _begin(tmp_path)
    assert ON in pr["labels"] and not pr["draft"]
    gh.refuse_draft = False
    _pass(tmp_path, gh)
    assert pr["draft"]
    pr["draft"] = False  # a person's
    _pass(tmp_path, gh)
    assert not pr["draft"]


@pytest.mark.parametrize(("before", "after", "draft"), [
    ("Fixes it.\n", "Draft: blocked\n", True), ("Fixes it.\n", "Draft: evidence\n", False),
    ("Draft: sensitive\n", "Draft: sensitive\n", False),  # a line left over on a PR that was ready all the same
])
def test_an_author_who_declares_a_draft_during_the_run_keeps_it(tmp_path: Path, gh: Github, before: str, after: str,
                                                                draft: bool) -> None:
    pr = gh.add(1, labels=sorted(STALE), body=before)
    run = _begin(tmp_path)
    pr["body"] = after
    _validated(tmp_path, pr["diff"])
    _end(tmp_path, run)
    assert pr["draft"] is draft and pr["labels"] == []


@pytest.mark.parametrize("went_on", [True, False])
def test_a_label_call_that_timed_out_is_recovered(tmp_path: Path, gh: Github, monkeypatch: pytest.MonkeyPatch,
                                                  went_on: bool) -> None:
    pr = gh.add(1, labels=sorted(STALE))
    real = pr_labels.apply

    def times_out(*a: Any, **kw: Any) -> None:
        if ON in kw["add"]:
            if went_on:
                real(*a, **kw)
            raise TimeoutError
        real(*a, **kw)

    with monkeypatch.context() as m:
        m.setattr(pr_labels, "apply", times_out)
        run = _begin(tmp_path)
    _pass(tmp_path, gh)
    assert ON in pr["labels"] and pr["draft"]
    _end(tmp_path, run)
    assert ON not in pr["labels"] and not pr["draft"]


def test_an_unreadable_record_stops_no_other_label(tmp_path: Path, gh: Github) -> None:
    pr = gh.add(1)
    (tmp_path / validation_progress.NAME).mkdir()  # an OSError to read, whoever runs the tests
    _pass(tmp_path, gh)
    assert set(pr["labels"]) == STALE


def test_evidence_declared_during_a_run_that_proves_nothing_keeps_the_draft(tmp_path: Path, gh: Github) -> None:
    pr = gh.add(1, labels=sorted(STALE))
    run = _begin(tmp_path)
    pr["body"] = "Draft: evidence\n"
    _end(tmp_path, run)
    assert pr["draft"] and set(pr["labels"]) == STALE


def test_a_pr_whose_diff_became_empty_is_given_back(tmp_path: Path, gh: Github) -> None:
    pr = gh.add(1, labels=sorted(STALE))
    run = _begin(tmp_path)
    pr["diff"] = ""
    _end(tmp_path, run)
    assert ON not in pr["labels"] and not pr["draft"]


def test_a_run_that_begins_while_the_last_ones_mark_comes_off_keeps_it(tmp_path: Path, gh: Github,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    pr = gh.add(1, labels=sorted(STALE))
    _begin(tmp_path)
    validation_progress.forget_runs(tmp_path)
    begun: list[str] = []

    def leases(_out: Path) -> dict[str, Any]:  # read just before the mark comes off
        if not begun:
            begun.append("")
            begun.append(validation_progress.begin(tmp_path, repo=REPO, packs=(PACK,)))
        return {}

    monkeypatch.setattr(validation_progress, "leases", leases)
    gh.calls.clear()
    _pass(tmp_path, gh)
    validation_progress.wait(30)
    assert ON in pr["labels"] and pr["draft"] and gh.writes() == []


def test_switched_off_during_a_run_the_mark_still_comes_off(tmp_path: Path, gh: Github,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    pr = gh.add(1, labels=sorted(STALE))
    _begin(tmp_path)
    monkeypatch.setenv("AI_AUDIT_VALIDATION_LABEL", "0")
    validation_progress.forget_runs(tmp_path)
    _pass(tmp_path, gh)
    assert ON not in pr["labels"] and not pr["draft"]


def test_the_pr_is_ready_again_before_the_answer_goes_out(tmp_path: Path, gh: Github) -> None:
    pr = gh.add(1, labels=sorted(STALE))
    run = _begin(tmp_path)
    validation_progress.end(tmp_path, run)
    assert not pr["draft"]


def test_off_marks_nothing(tmp_path: Path, gh: Github, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_AUDIT_VALIDATION_LABEL", "0")
    pr = gh.add(1, labels=sorted(STALE))
    assert _begin(tmp_path) == ""
    assert set(pr["labels"]) == STALE


@pytest.mark.parametrize("github_down", [False, True])
@pytest.mark.parametrize("extra", [{}, {"revalidate": True}, {"replay": True}])
def test_the_route_marks_while_it_runs_whatever_github_does(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                            extra: dict[str, bool], github_down: bool) -> None:
    client, out = _endpoint(tmp_path, monkeypatch)
    f = Github()
    f.down = {1} if github_down else set()
    monkeypatch.setenv("AI_AUDIT_VALIDATION_LABEL", "1")
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: f"acme/{repo}")
    monkeypatch.setattr(merge_trust, "fetch_pr", f.fetch)
    monkeypatch.setattr("auditor.awaiting_evidence.GitHubHub", lambda *_a: f)
    pr = f.add(1, repo="mono", slug="acme/mono", url=URL + "1", labels=sorted(STALE),
               messages=["x\n\nPack: pack-a\nAgent: claude-code:claude-opus-5.5\n"])
    seen: list[bool] = []
    from auditor import validator
    real = validator.validate_patch_tree

    def suite(*a: Any, **kw: Any) -> Any:
        validation_progress.wait(30)
        seen.append(pr["draft"] and ON in pr["labels"])
        return real(*a, **kw)

    monkeypatch.setattr(validator, "validate_patch_tree", suite)
    r = client.post("/audit/validate_patch", json={"repo": "mono", "patch": BREAKS, "pack_id": "pack-a", **extra})
    validation_progress.wait(30)
    assert r.status_code == 200 and r.json()["patch_applied"]
    assert seen == [not extra and not github_down]
    assert not pr["draft"] and ON not in pr["labels"]
