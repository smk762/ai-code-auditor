"""The nightly ops fixture's headline matches the work recorded in the session."""
from __future__ import annotations

import json
from pathlib import Path


FIXTURE = Path(__file__).parents[1] / "web/fixtures/ops/night.json"
CLEAR_FIXTURE = Path(__file__).parents[1] / "web/fixtures/ops/night-clear.json"


def _headline(session: dict) -> str:
    fixes = len(session.get("draft_prs") or [])
    held = len(session.get("autonomy_held") or [])
    numbers = {0: "Zero", 1: "One", 2: "Two"}
    fix_word = "fix" if fixes == 1 else "fixes"
    question_word = "question" if held == 1 else "questions"
    return f"{numbers[fixes]} {fix_word} ready, {numbers[held].lower()} {question_word} about time zones"


def test_night_headline_uses_draft_pr_and_autonomy_held_counts() -> None:
    body = json.loads(FIXTURE.read_text())
    matches = [
        session
        for session in [body["session"], *body["history"]]
        if session["run_id"] == "rest-20261120-0031"
    ]
    assert matches, "expected session rest-20261120-0031 in night fixture"
    for session in matches:
        assert session["headline"] == _headline(session)


def test_clear_fixture_stores_current_run_once() -> None:
    body = json.loads(CLEAR_FIXTURE.read_text())
    session_id = body["session"]["run_id"]

    assert sum(run["run_id"] == session_id for run in body["history"]) == 0


def test_night_fixture_counters_match_the_listed_findings() -> None:
    """The counters and the per-mission findings the summary shows are the same set of findings."""
    body = json.loads(FIXTURE.read_text())
    session = body["session"]

    listed = sum(len(m.get("findings") or []) for m in session["missions"])
    assert session["findings_reported"] == listed
    outcomes = session["confirmed"] + session["dismissed"] + session["manual_review"]
    assert session["findings_reported"] == outcomes
