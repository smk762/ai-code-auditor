"""A session the provider refused outright is no attempt in a comparison's fixed sample (``pack_loop.refused_outright``):
the pack stays left for its arm and the arm's rate doesn't hold it. Every other session still counts, once."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from auditor import comparison_report, comparison_sample, cost_efficiency, pack_loop
from tests.test_comparison_lanes import (  # noqa: F401 (four_way: a fixture)
    GEMINI,
    HAIKU,
    NAME,
    FakeSessions,
    _run,
    four_way,
)

NOW = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
FLASH = "gemini/gemini-4-neon"
AT_LIMIT = ("API Error: 400 You have reached your specified workspace API usage limits. You will regain access on "
            "2027-01-01 at 00:00 UTC.")
HTTP = "session ended on error: HTTPError: "
PAID = "402 Client Error: Payment Required for url: https://x/v1/chat/completions"


def _row(error: str = "", **kw) -> dict:
    """A run-log line of a session that ended in an error on its first turn, as the loop writes it."""
    return {"pick": {"id": "pack-x", "repo": "big", "severity": "LOW"}, "model": pack_loop.HAIKU, "comparison": NAME,
            "tier": "compare", "started_at": "2026-12-10T00:30:00+00:00", "status_after": "open", "cost_usd": 0.0,
            "turns": 1, "tokens": {}, "is_error": True, "billing": "api", "error": error, "refused": False,
            "outage": "", **kw}


@pytest.mark.parametrize("row", [
    _row(AT_LIMIT),
    _row(AT_LIMIT + "; agent box kept at /b/x (look at its commits in a copy)"),
    _row("Credit balance is too low", refused=True, outage="no_credit"),
    _row("API Error: 401 bad key", refused=True, outage="key_refused"),
    _row(HTTP + PAID, refused=True, outage="no_credit", tokens={"in": 0, "out": 0}),
    _row(HTTP + "429 Client Error: Too Many Requests", refused=True, outage="no_credit"),  # its body said so
    _row(HTTP + PAID, refused=None, outage=None),  # a line from before the loop kept what the answer said
])
def test_a_refusal_the_provider_gave_itself_is_no_attempt(row):
    assert pack_loop.refused_outright(row)


@pytest.mark.parametrize("row", [
    _row(AT_LIMIT, cost_usd=0.23, turns=7, tokens={"in": 12, "out": 1606}),  # it had worked first
    _row(AT_LIMIT, tokens={"in": 12, "out": 1}),
    _row(AT_LIMIT, turns=2),  # answered once, though nothing was recorded of it
    _row(AT_LIMIT, pr_url="https://x/pull/1"),
    _row(AT_LIMIT, billing="plan", limited=True),
    _row(HTTP + PAID, refused=True, outage="no_credit", cost_usd=0.01, turns=2),
    _row(HTTP + "429 Client Error: Too Many Requests", refused=True, outage="rate_limited"),
    _row(HTTP + "403 Client Error: Forbidden", refused=True),
    _row(HTTP + "400 Client Error: error in the body of a 200"),
    _row(HTTP + "503 Server Error", outage="unavailable"),
    _row("API Error: 400 prompt is too long: over the usage limits of this model"),
    _row("API Error: Connection error."),
    _row("session ended on error: NoKey: X_API_KEY is not set", outage="key_refused"),  # nobody was asked
    _row("session ended on budget: the lane's cap", outage="our_budget"),
    _row("session ended on silent: the model stopped calling tools", subtype="error_silent"),
    _row("session ended on turns: 60 turns", subtype="error_turns"),
    _row("", subtype="error_max_turns"),
    _row("audit API: HTTPError: HTTP Error 423: Locked", turns=0),
    _row("the agent box refused to start", box_refused=True, turns=0),
    _row(AT_LIMIT, is_error=False),  # the words of a session that ended well, not of its provider
    {},
])
def test_any_other_session_is_an_attempt(row):
    assert not pack_loop.refused_outright(row)


class Refusing(FakeSessions):
    """FakeSessions whose Claude sessions are refused at the workspace's usage limit."""
    on = True

    def __call__(self, pick, **kw):
        o = super().__call__(pick, **kw)
        if self.on and o.model.startswith("claude"):
            o.cost_usd, o.turns, o.is_error, o.error, o.status_after, o.result_line = 0.0, 1, True, AT_LIMIT, "open", ""
        return o


def test_a_refused_arm_stops_for_the_night_and_works_its_packs_on_a_later_one(four_way, tmp_path):  # noqa: F811
    four_way()
    sessions = Refusing()
    _run(tmp_path, sessions)
    refused = [pid for agent, pid in sessions.done if agent.startswith("claude")]
    # two Claude arms of three packs: the lane ends after three misses in a row, each pack asked once
    assert len(refused) == len(set(refused)) == pack_loop.MAX_CONSECUTIVE_MISSES == 3
    pl = comparison_sample.plan(tmp_path, NAME, now=NOW)
    assert not pl["complete"] and set(refused) <= set(pl["runnable"])
    assert pl["arms"][HAIKU]["attempted"] == 0 and pl["arms"][HAIKU]["left"] == 3
    assert (pl["arms"][GEMINI]["attempted"], pl["arms"][GEMINI]["left"]) == (3, 0)  # an arm that was answered
    priced = {a["agent"]: a["packs"] for a in comparison_report.sample(tmp_path, NAME, 3, now=NOW)["arms"]}
    assert len(priced[HAIKU]) == 3 and priced[GEMINI] == []

    later = Refusing()
    later.on = False
    comparison_sample.run(tmp_path, NAME, now=NOW + timedelta(days=1), recover_map={}, ci=lambda *a, **k: [],
                          worker=later, holds=lambda *a: "", month_left=lambda: 1000.0, budget_usd=10.0)
    assert len(later.done) == 6 and {a.split(":")[0] for a, _ in later.done} == {"claude-code"}
    assert comparison_sample.plan(tmp_path, NAME, now=NOW)["complete"]


def test_a_refused_session_is_shown_and_in_no_figure_of_a_samples_arm(four_way, tmp_path):  # noqa: F811
    doc, _, _ = four_way()
    a, b, c = doc["arms"][GEMINI]

    def session(pid: str, **kw) -> dict:
        return _row(**{"error": HTTP + PAID, "outage": "no_credit", "refused": True, "model": FLASH, **kw,
                                    "pick": {"id": pid, "repo": "big", "severity": "LOW"}})

    worked = {"is_error": False, "error": "", "outage": "", "refused": False, "cost_usd": 0.1, "status_after": "wontfix"}
    rows = [session(a), session(b), session(b, **worked, started_at="2026-12-10T00:40:00+00:00"),
            session(c, cost_usd=0.2, turns=9)]  # refused after nine turns: it counts
    (tmp_path / "pack_loop").mkdir()
    (tmp_path / "pack_loop" / "2026-12-10.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    rep = comparison_report.build(tmp_path, now=NOW, trust={}, labels={})
    arm = next(x for x in rep["comparisons"][0]["arms"] if x["agent"] == GEMINI)
    assert (arm["attempted"], arm["sessions"], arm["cost"]["priced_packs"]) == (2, 2, 2)
    assert arm["outcomes"]["error"] == arm["outcomes"]["wontfix"] == 1
    assert arm["refused_not_counted"] == {"packs": 2, "sessions": 2}
    assert "refused by the provider before any work, not counted: 2 packs" in comparison_report.render(rep)


def test_the_cost_reports_pair_leaves_a_samples_refused_session_out(four_way, tmp_path):  # noqa: F811
    from auditor import comparisons
    from tests.test_cost_efficiency import _rec

    doc, _, _ = four_way()
    pid = doc["arms"][GEMINI][0]

    def dealt(**kw) -> bool:
        row = _row(HTTP + PAID, **{"outage": "no_credit", "refused": True, "session_id": "s1", **kw, "pick": {"id": pid}})
        (w,), _ = cost_efficiency.collect([_rec(session_id="s1", pack_id=pid, model=FLASH, tier="LOW")],
                                          loop_runs=[row], index={}, feedback={})
        return cost_efficiency._dealt(comparisons.by_name(NAME), w)

    assert not dealt()
    assert dealt(cost_usd=0.2, turns=9)
