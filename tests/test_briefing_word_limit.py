"""The spoken night briefing stays within its word limit without losing its end: a worker's long note gives way in whole
sentences, and when the next rest window starts is always said in full."""
from __future__ import annotations

import pytest

from conductor.briefing import render_speakable_markdown
from conductor.publish import count_words
from conductor.scanner_failures import repeated_scanners
from conductor.schemas import DecisionNeeded, FindingsSummary, MithrandirStatus, RestWindowInfo, TopFinding
from conductor.wrapup import build_status

LIMIT = 150  # what md_passes_tts_rules allows
TAIL = "Next rest window starts 2026-12-19 00:30 AWST."
STEP = "Check the file on line {} and say whether the value there is a real credential or a placeholder."
LONG_NOTE = "No access to the repo, e.g. no file reads. " + " ".join(f"{i}. {STEP.format(i)}" for i in range(1, 12))


def _status(*notes: str, top: str = "") -> MithrandirStatus:
    status = build_status(
        run_id="rest-20260101T003000-abc123", ended_reason="escalation",
        window=RestWindowInfo(start="00:30", end="06:00"), repos=["argus-ci"], scanner_counts={},
        findings=FindingsSummary(), draft_prs=[], worker_stats={}, next_rest_window="2026-12-19 00:30 AWST",
        decisions_needed=[DecisionNeeded(id=f"d{i}", summary=n) for i, n in enumerate(notes)],
    )
    if top:
        status.findings.top = [TopFinding(severity="HIGH", repo="argus-ci", title=top)]
    return status


@pytest.mark.parametrize("notes", [(LONG_NOTE,), (LONG_NOTE, LONG_NOTE), ("Repo path missing for argus-ci", LONG_NOTE),
                                   ("word " * 400,)])
def test_a_long_note_is_shortened_and_the_window_is_still_said(notes: tuple[str, ...]) -> None:
    said = render_speakable_markdown(_status(*notes))
    assert count_words(said) <= LIMIT
    assert said.endswith(f"More is on the night page. {TAIL}")


def test_a_long_note_stops_at_the_end_of_a_sentence() -> None:
    said = render_speakable_markdown(_status(LONG_NOTE))
    note = said.split("Decisions needed: ")[1].split(" More is on")[0]
    assert LONG_NOTE.startswith(note) and note.endswith("a placeholder.")


def test_the_second_decision_is_not_crowded_out() -> None:
    assert "Autonomy suspended for argus-hub" in render_speakable_markdown(
        _status(LONG_NOTE, "Autonomy suspended for argus-hub: a regression"))


def test_short_decisions_are_said_whole() -> None:
    assert "Decisions needed: Repo path missing for argus-ci; Draft PR failed: no remote. Next" in \
        render_speakable_markdown(_status("Repo path missing for argus-ci", "Draft PR failed: no remote."))


def test_a_very_long_finding_title_gives_way_to_the_window() -> None:
    said = render_speakable_markdown(_status(top="word " * 300))
    assert count_words(said) <= LIMIT and said.endswith(TAIL)


def test_decisions_are_announced_when_the_rest_leaves_them_no_room() -> None:
    status = _status("Repo path missing for argus-ci")
    status.scanner_errors = [f"argus-ci: unexpected failure {name}" for name in (a + b for a in "abc" for b in "abcdefghijklmnop")]
    status.scanner_repeated = repeated_scanners(status.scanner_errors, status.scanner_errors)
    said = render_speakable_markdown(status)
    assert count_words(said) <= LIMIT
    assert said.endswith(f"Decisions are waiting. More is on the night page. {TAIL}")
