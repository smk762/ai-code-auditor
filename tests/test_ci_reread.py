"""A CI pass reads a PR again just before it acts on it (`pack_loop.reread`): a pass runs for hours, and a PR fixed,
merged or parked since its first reading gets no paid session, attempt, lease or label."""
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import dev_blocked, pack_loop, pr_lease

ONE, TWO = "https://github.com/acme/demo/pull/1", "https://github.com/acme/demo/pull/2"


def _view(conclusion: str = "FAILURE", *, head: str = "h1", check: str = "pytest", labels: tuple[str, ...] = (), **kw) -> dict:
    return {"state": "OPEN", "headRefName": "fix/x", "headRefOid": head, "labels": [{"name": n} for n in labels],
            "statusCheckRollup": [{"name": check, "status": "COMPLETED" if conclusion else "IN_PROGRESS",
                                   "conclusion": conclusion}], **kw}


RED, GREEN = _view(), _view("SUCCESS")


@pytest.fixture
def loop(tmp_path: Path, monkeypatch):
    """``loop([first reading, second, …])`` runs one CI pass over PR 1 (and PR 2, red throughout, ahead of it)."""
    monkeypatch.setattr(dev_blocked, "gh_api", lambda *_a: [])
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: pytest.fail("something was written to the forge"))
    (tmp_path / "pack_loop").mkdir()

    def start(readings: list, *, entry: dict | None = None, on_session=lambda: None, **kw) -> pack_loop.CiResult:
        base = {"pack_id": "p", "repo": "demo", "checkout": "/x/demo", "branch": "fix/x", "model": "claude-haiku-5-5",
                "fixes": 0, "state": "", "needs_human": False}
        (tmp_path / "pack_loop" / "prs.json").write_text(json.dumps({TWO: base, ONE: {**base, **(entry or {})}}))
        left = list(readings)
        start.reads, start.worked, start.leased = 0, [], []

        def view(url: str) -> dict:
            if url == TWO:
                return RED
            start.reads += 1
            got = left.pop(0)
            if isinstance(got, Exception):
                raise got
            return got

        def fixer(r, p, v, **_kw):
            if r.url == TWO:
                on_session()
            else:
                start.worked.append(v)
            r.action, r.result_line = "fix", "RESULT: pushed"
            return r

        claim = pr_lease.claim
        monkeypatch.setattr(pack_loop.pr_lease, "claim", lambda out, url, *a, **k: (
            start.leased.append(url), claim(out, url, *a, **k))[1])
        rows = pack_loop.ci_pass(tmp_path, binary="c", per_pack_usd=1, budget_left=lambda *_a: 10.0, view=view,
                                 fixer=fixer, sync=lambda _r: "", **kw)
        start.saved = json.loads((tmp_path / "pack_loop" / "prs.json").read_text())[ONE]
        return next(r for r in rows if r.url == ONE)

    return start


CONFLICT = _view(mergeable="CONFLICTING")
REVIEW = _view(check="pre-merge review")


@pytest.mark.parametrize(("first", "then", "state"), [
    (RED, GREEN, "green"),
    (RED, _view("", head="h2"), "pending"),
    (RED, {**GREEN, "state": "MERGED"}, "merged"),
    (RED, {**RED, "state": "CLOSED"}, "closed"),
    (RED, CONFLICT, "conflict"),  # blocked another way: its own session, counted apart, next pass
    (RED, REVIEW, "review"),
    (CONFLICT, RED, "red"),
    (REVIEW, GREEN, "green"),
])
def test_a_pr_no_longer_blocked_the_way_it_was_read_is_left(loop, first, then, state) -> None:
    r = loop([first, then])
    assert loop.worked == [] and ONE not in loop.leased and (r.action, r.state) == ("left", state)
    assert "when the pass began" in r.error
    assert loop.saved["state"] == state and not any(loop.saved.get(k) for k in ("fixes", "conflicts", "reviews"))


@pytest.mark.parametrize("label", ["needs-human", "blocked-by-dev", "waiting-for-pr"])
def test_a_pr_labelled_since_the_first_reading_is_left(loop, label) -> None:
    r = loop([RED, _view(labels=(label,))])
    assert loop.worked == [] and r.action == "left" and loop.saved["fixes"] == 0


def test_a_moved_head_that_is_still_red_is_worked_on_its_new_failures(loop) -> None:
    moved = _view(head="h2", check="lint")
    r = loop([RED, moved, _view(head="h3")])
    assert loop.worked == [moved] and r.action == "fix" and loop.saved["fixes"] == 1
    assert loop.reads == 3  # the pass's own, the one before the session, and the head it pushed (followup_heads)


def test_a_failed_second_reading_leaves_the_pr_to_the_next_pass(loop) -> None:
    r = loop([RED, subprocess.CalledProcessError(1, "gh")])
    assert loop.worked == [] and ONE not in loop.leased and r.action == "left" and "couldn't be read again" in r.error
    assert (loop.saved["state"], loop.saved["fixes"]) == ("red", 0)


@pytest.mark.parametrize("entry", [{"fixes": pack_loop.MAX_CI_FIXES}, {"model": "", "author": "fix-loop:gone-1"}])
def test_a_pr_fixed_since_is_not_handed_to_a_person(loop, monkeypatch, entry) -> None:
    gave: list[str] = []
    monkeypatch.setattr(pack_loop, "needs_human", lambda url, *_a, **_k: gave.append(url))
    assert loop([RED, GREEN], entry=entry).state == "green" and gave == [] and not loop.saved["needs_human"]
    assert loop([RED, RED], entry=entry).action == "needs_human" and gave == [ONE] and loop.reads == 2


def test_the_dev_check_goes_by_the_new_head(loop, monkeypatch) -> None:
    asked: list[str] = []
    monkeypatch.setattr(dev_blocked, "red_on_dev", lambda url, head, **_k: asked.append((url, head)) or [])
    loop([RED, _view(head="h2")])
    assert (ONE, "h2") in asked and (ONE, "h1") not in asked


def test_the_deadline_is_told_only_of_a_pr_still_due_a_session(loop, monkeypatch) -> None:
    now = [datetime(2026, 12, 25, tzinfo=UTC)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0]

    monkeypatch.setattr(pack_loop, "datetime", Clock)
    end = now[0] + timedelta(minutes=1)

    def passes() -> None:
        now[0] += timedelta(minutes=5)

    assert loop([RED, GREEN], deadline=end, on_session=passes).state == "green"
    now[0] = end - timedelta(minutes=1)
    assert loop([RED, RED], deadline=end, on_session=passes).error == pack_loop.PAST_DEADLINE and loop.reads == 2


def test_a_pr_refused_for_another_reason_costs_no_second_reading(loop) -> None:
    assert loop([RED], entry={"model": "", "author": "codex:nobody"}).action == "left" and loop.reads == 1
