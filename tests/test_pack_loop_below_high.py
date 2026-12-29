"""Claude's own night budget below HIGH (spend.pack_loop_below_high_night_usd, auditor/pack_loop.py): real runs on fake
sessions, as in test_pack_loop_hand_over."""
from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from auditor import limits, pack_loop
from tests.test_pack_loop_hand_over import (
    DEAD_KEY,
    GROK,
    HAIKU,
    NEON,
    OPUS,
    SONNET,
    SPLIT,
    Night,
    _dealt,
    _packs,
)

CAPS = {"below_high_usd": 5, "below_high_session_usd": 1.5}


@pytest.fixture
def night(tmp_path, monkeypatch, set_limits, set_comparisons, outside_models_allowed) -> Night:
    """As test_pack_loop_hand_over's: every provider has a key and money, and SPLIT deals the packs."""
    monkeypatch.setenv("XAI_API_KEY", "xk")
    monkeypatch.setenv("GEMINI_API_KEY", "gk")
    monkeypatch.delenv(pack_loop.BILLING_VAR, raising=False)
    set_limits({"spend.pack_loop_night_usd.xai": 50, "spend.pack_loop_night_usd.gemini": 50})
    set_comparisons(SPLIT)
    return Night(tmp_path, monkeypatch)


@pytest.fixture
def claude_costs(night: Night, monkeypatch) -> Callable[..., list[tuple[str, float]]]:
    """Set what each Claude session costs, by its pack id's prefix; gives back the (pack, session cap) list they fill."""
    def use(**usd: float) -> list[tuple[str, float]]:
        capped: list[tuple[str, float]] = []

        def session(_b: str, _p: str, cwd: Path, *, model: str, budget_usd: float, **_k: Any) -> dict[str, Any]:
            pid = Path(cwd).name
            capped.append((pid, budget_usd))
            night.ran.append((pid, model))
            return {"total_cost_usd": next(v for k, v in usd.items() if pid.startswith(k)), "num_turns": 2,
                    "result": "RESULT: blocked"}

        monkeypatch.setattr(pack_loop, "run_session", session)
        return capped

    return use


def _queue(high: int = 8, medium: int = 12, low: int = 0) -> list[dict[str, Any]]:
    return [*_packs(_dealt(OPUS, high, "HIGH", "h"), "HIGH"), *_packs(_dealt(SONNET, medium, "MEDIUM", "m")),
            *_packs(_dealt(HAIKU, low, "LOW", "l"), "LOW")]


def _paid(rep: pack_loop.Report, below: bool) -> list[str]:
    return [o.pick.severity for o in rep.outcomes if o.below_high == below]


def test_the_money_below_high_pays_only_for_medium_and_low_and_leaves_high_as_it_was(night, claude_costs):
    capped = claude_costs(h=1.0, m=0.5, l=0.5)
    without = night.run(_queue(low=2, medium=6), budget_usd=5)
    assert _paid(without, False) == ["HIGH"] * 3 and not _paid(without, True)  # $3 spent: a fourth could pass $5
    assert "cap would pass $5.00" in without.stopped

    capped.clear()
    rep = night.run(budget_usd=5, **CAPS)
    assert _paid(rep, False) == ["HIGH"] * 3  # neither more nor fewer
    assert _paid(rep, True) == ["MEDIUM"] * 6 + ["LOW"] * 2  # the eighth starts at $3.50, the last that fits
    assert [c for _, c in capped] == [3] * 3 + [1.5] * 8
    assert [r["below_high"] for r in night.rows()][-11:] == [False] * 3 + [True] * 8  # and its log says who paid
    assert "8 for $4.00 on Claude's budget below HIGH" in pack_loop.render(rep)


def test_the_night_budget_still_pays_first_when_it_reaches_medium(night, claude_costs):
    claude_costs(h=1.0, m=0.5)
    rep = night.run(_queue(high=2, medium=4), budget_usd=100, **CAPS)
    assert _paid(rep, False) == ["HIGH"] * 2 + ["MEDIUM"] * 4 and not _paid(rep, True)


@pytest.mark.parametrize("cost", [0.1, 0.9, 1.5])
def test_sessions_side_by_side_never_pass_either_budget(night, claude_costs, cost):
    claude_costs(h=2.9, m=cost)
    rep = night.run(_queue(medium=40), budget_usd=10, parallel=3, per_provider=2, **CAPS)
    assert _paid(rep, False) == ["HIGH"] * 3  # $8.70: as without the second budget
    spent = sum(o.cost_usd for o in rep.outcomes if o.below_high)
    assert 5 - 1.5 < spent <= 5 or len(_paid(rep, True)) == 40
    assert set(_paid(rep, True)) == {"MEDIUM"}


def test_one_cap_per_severity_counts_what_both_budgets_paid_for(night, claude_costs):
    claude_costs(h=1.0, m=0.5)
    rep = night.run(_queue(high=0), budget_usd=4, per_severity={"anthropic": 5}, **CAPS)
    assert (_paid(rep, False), _paid(rep, True)) == (["MEDIUM"] * 3, ["MEDIUM"] * 2)


def test_the_months_lane_binds_it_too(night, claude_costs):
    claude_costs(h=1.0, m=0.5)
    assert not night.run(_queue(high=0), budget_usd=0, month_left=lambda: 1.4, **CAPS).outcomes


def test_other_providers_and_handed_over_packs_get_none_of_it(night, claude_costs):
    claude_costs(h=1.0, p=0.5, m=0.5)
    grok, neon = _dealt(GROK, 4), _dealt(NEON, 2)
    night.says["xai"] = DEAD_KEY
    rep = night.run([*_packs(_dealt(OPUS, 3, "HIGH", "h"), "HIGH"), *_packs(grok), *_packs(neon),
                     *_packs(_dealt(SONNET, 2, "MEDIUM", "m"))], budget_usd=3, hand_over_room=10,
                    per_severity={"anthropic": 20, "gemini": 20}, **CAPS)
    assert _paid(rep, True) == ["MEDIUM"] * 2  # Claude's own two
    handed = [o for o in rep.outcomes if o.handed]
    assert handed and all(o.model == NEON for o in handed)  # Claude's night budget is spent, so it takes none
    assert rep.room[0]["providers"] == ["gemini"]  # nor is Claude said to have room


def test_a_ci_pass_never_gets_the_money_below_high(night, claude_costs, monkeypatch):
    claude_costs(h=1.0, m=0.5)
    left: list[float] = []
    monkeypatch.setattr(pack_loop, "pr_for", lambda _w, _b, **_k: "https://github.com/o/r/pull/1")
    night.run(_queue(high=4, medium=3), budget_usd=5, ci=lambda *_a, budget_left, **_k: left.append(budget_left()) or [],
              **CAPS)
    assert left == [5, 2]  # before the sessions, and after three HIGH ones at $1


def test_only_the_nightly_run_has_it_and_only_from_the_reviewed_config(night, monkeypatch, set_limits):
    import cli

    assert limits.SPEC["spend.pack_loop_below_high_night_usd"][1] is None  # a config that doesn't name it adds nothing
    got: list[tuple[float, float]] = []
    monkeypatch.setattr(pack_loop, "run", lambda *_a, **kw: got.append(
        (kw["below_high_usd"], kw["below_high_session_usd"])) or pack_loop.Report("now"))
    for usd, nightly in ((5, True), (None, True), (5, False)):
        set_limits({"spend.pack_loop_night_usd.anthropic": 10, "spend.pack_loop_below_high_night_usd": usd,
                    "spend.pack_loop_below_high_session_usd": 1.25})
        args = argparse.Namespace(**dict.fromkeys((
            "budget_usd", "per_pack_usd", "limit", "until", "claude", "severity", "repo", "model", "box", "ci_only", "json")),
            output_dir=str(night.out), nightly=nightly, dry_run=True, stale_days=7, ids="")
        cli._run_pack_loop(args, night.out)
    assert got == [(5, 1.25), (0, 1.25), (0, 1.25)]
