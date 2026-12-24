"""A session the provider refused outright is no attempt in a comparison's fixed sample (``pack_loop.refused_outright``):
what is one, and what still counts. What a sample does with it: ``test_comparison_lanes``."""
from __future__ import annotations

import pytest

from auditor import pack_loop

NAME = "low-lanes-1"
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
