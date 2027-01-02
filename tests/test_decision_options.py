"""The ways to go a refused pack's text offers (``auditor/decision_options.py``): split where it offers several, whole
otherwise."""
from __future__ import annotations

import pytest

from auditor import decision_options
from auditor.decision_options import from_recommendation, from_report, offered


@pytest.mark.parametrize(("text", "ways"), [
    ("Pass the address into the check and refuse the delete unless `OK=1`, or document the token as the sole gate.",
     ["Pass the address into the check and refuse the delete unless `OK=1`", "Document the token as the sole gate."]),
    ("Either raise n for the LOW tier (n >= 50), or lower the tolerance to match.",
     ["Raise n for the LOW tier (n >= 50)", "Lower the tolerance to match."]),
    ("Confirm the intent. If it is stored once, assert `== 1`. If it is absent, rename the test.",
     ["If it is stored once, assert `== 1`.", "If it is absent, rename the test."]),
    ("Use `setattr` so it is restored. Alternatively, add a finalizer.", ["Use `setattr` so it is restored.", "Add a finalizer."]),
    ("Bound the cache (LRU, e.g. 100 entries) or evict entries whose files are gone.",
     ["Bound the cache (LRU, e.g. 100 entries)", "Evict entries whose files are gone."]),
])
def test_each_alternative_is_an_option_of_its_own(text: str, ways: list[str]) -> None:
    got = from_recommendation(text)
    assert [o["text"] for o in got] == ways and {o["answer"] for o in got} == {"fix"}
    for o in got:  # the note says which way, and which not: the agent still reads the whole recommendation
        chosen, rest = o["note"].split(" Not: ")
        assert o["text"] in chosen and all(w in rest for w in ways if w != o["text"])


@pytest.mark.parametrize("text", [
    "Coerce or skip missing amounts before comparing.",
    "Scan for any write, truncate, remove, or replace call on the log path.",
    "Reject the text `a, or drop it` and the message \"b, or remove it\" (c, or keep it).",
    "If the stamp is only a label, rename the constant.",
    "Check the value, or whatever the caller sent.",
])
def test_one_way_is_one_option_whole(text: str) -> None:
    (only,) = from_recommendation(text)
    assert only["text"] == text and only["note"] == f"Apply the recommendation: {text}"


def test_no_recommendation_is_no_option_and_a_long_one_fits_a_note() -> None:
    assert from_recommendation("") == from_recommendation("(none)") == []
    (long,) = from_recommendation("word " * 1000)
    assert len(long["note"]) <= 2000 and long["text"].endswith("…")
    assert all(len(o["note"]) <= 2000 for o in from_recommendation("Use " + "a " * 3000 + ", or drop " + "b " * 3000))


def test_an_agents_options_keep_their_names_and_closing_is_not_fixing() -> None:
    got = from_report("Decision needed. Options: (A, recommended) close this pack as extracted. Gains: no code. Costs: ten lines. "
                      "(B) Add a command factory. Gains: those lines go.")
    assert [(o["text"], o["answer"], o["preferred"]) for o in got] == [
        ("Close this pack as extracted.", "leave", True), ("Add a command factory.", "fix", False)]
    assert got[1]["note"] == "Option B: Add a command factory."
    numbered = from_report("Both work:\n\n1. **A name with the time in it.** About 20 lines.\n2. Refuse the second.\n\nWhich one?")
    assert [o["text"] for o in numbered] == ["A name with the time in it. About 20 lines.", "Refuse the second."]


@pytest.mark.parametrize("message", ["I checked:\n1. the guard holds\n2. the test passes", "See (A) only.", "(B) this (D) that", ""])
def test_a_list_that_asks_nothing_is_no_choice(message: str) -> None:
    assert from_report(message) == []


def test_the_newest_question_with_options_comes_before_the_recommendation() -> None:
    got = offered("Do it.", ["(A) old way (B) older way", "(A) new way (B) newer way", "Anyone?"])
    assert [(o["source"], o["text"]) for o in got] == [("agent", "New way"), ("agent", "Newer way"), ("recommendation", "Do it.")]
    many = "If a, do x. " * 9
    assert len(offered(many, [])) == decision_options.MAX_OPTIONS
