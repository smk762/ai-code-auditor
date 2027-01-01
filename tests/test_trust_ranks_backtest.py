"""scripts/trust_ranks_backtest.py: the bounds it states and the simulation's edges (it reads data, writes nothing)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "trust_ranks_backtest", Path(__file__).resolve().parents[1] / "scripts" / "trust_ranks_backtest.py")
assert _spec and _spec.loader
bt = importlib.util.module_from_spec(_spec)
sys.modules.setdefault(_spec.name, bt)  # dataclasses look their module up
_spec.loader.exec_module(bt)


def test_the_bound_is_clopper_pearson_for_0_or_1_failures() -> None:
    from auditor.binomial import interval

    for n in (30, 60, 150):
        assert bt.bound(n, "pr") == pytest.approx(interval(0, n)[1], abs=1e-4)
        assert bt.bound(n, "pack") == pytest.approx(interval(1, n)[1], abs=1e-4)  # two strikes: 1 in n can hold


def test_binom_cdf_does_not_overflow_for_large_n() -> None:
    """math.comb(n, n//2) exceeds the float range near n ≈ 1030; the product used to raise OverflowError."""
    from auditor.binomial import betainc

    n, k, p = 1100, 550, 0.5
    # P(X <= k) = 1 - I_p(k+1, n-k). The central term alone used to overflow before this sum could finish.
    assert bt._binom_cdf(k, n, p) == pytest.approx(1.0 - betainc(k + 1, n - k, p), abs=1e-9)
    assert bt._binom_cdf(k, n, 0.0) == 1.0
    assert bt._binom_cdf(k, n, 1.0) == 0.0
    assert bt._binom_cdf(n, n, 1.0) == 1.0
    # the bound only asks for the k = 0 and k = 1 tails; those must stay accurate once n is large
    assert bt._binom_cdf(0, n, 0.01) == pytest.approx((1 - 0.01) ** n, rel=1e-9)
    assert bt._binom_cdf(1, n, 0.01) == pytest.approx((1 - 0.01) ** n * (1 + n * 0.01 / 0.99), rel=1e-9)


def _obs(rate: float, per_week: float = 100.0) -> object:
    n_exposed = 1000
    failures = round(rate * n_exposed)
    return bt.Observed(tier="LOW", unit="pack", per_week=per_week, n_exposed=n_exposed, failures=failures,
                       reverted=0, rate=failures / n_exposed, lags=[0.0])


def test_observation_rate_matches_its_failure_count() -> None:
    observation = _obs(0.0029)
    assert observation.rate == observation.failures / observation.n_exposed


def test_a_non_revert_failure_uses_the_conditional_probability(monkeypatch) -> None:
    class Scripted(bt.random.Random):
        def __init__(self, seed=None) -> None:
            self._i = self._e = 0

        def random(self) -> float:
            # 0.5 is not a revert. 0.2 is under (0.3-0.1)/(1-0.1) and not under the raw gap 0.2.
            self._i += 1
            return (0.5, 0.2)[self._i - 1] if self._i <= 2 else 0.99

        def expovariate(self, rate: float) -> float:
            self._e += 1
            return 1.0 if self._e == 1 else 1e9

        def choice(self, seq):
            return seq[0]

    monkeypatch.setattr(bt.random, "Random", Scripted)
    o = bt.Observed(tier="LOW", unit="pack", per_week=7, n_exposed=10, failures=3, reverted=1,
                    rate=0.3, lags=[0.0])
    assert bt.simulate(o, 1, rule="pr", trials=1)["reached"] == 0.0


def test_a_clean_unit_reaches_the_rank_after_maturity_and_holds_it() -> None:
    got = bt.simulate(_obs(0.0), 30, rule="pack", trials=20)
    assert got["reached"] == 1.0 and got["held_share"] == 1.0 and got["demotions_per_12w"] == 0
    assert 1.0 <= got["weeks_to_rank_median"] < 2.0  # a week to mature, then a few days of volume


def test_a_unit_that_always_fails_never_reaches_it() -> None:
    got = bt.simulate(_obs(1.0), 30, rule="pr", trials=5)
    assert got["reached"] == 0.0 and got["weeks_to_rank_median"] is None


def test_an_unconfirmed_recurrence_never_breaks_the_pack_rule() -> None:
    got = bt.simulate(_obs(0.5), 30, rule="pack", confirm=0.0, trials=10)
    assert got["reached"] == 1.0 and got["demotions_per_12w"] == 0


@pytest.mark.parametrize("rule", ["pr", "pack"])
@pytest.mark.parametrize("n", [0, -1])
def test_no_evidence_has_no_bound_rather_than_the_maximal_one(n: int, rule: str) -> None:
    """n = 0 used to return 1.0: _binom_cdf(k, 0, p) is 1 for every p, so the bisection walked lo up to hi and the
    bound read as "below any threshold" — a unit with no runs at all looked as if it had earned the rank."""
    with pytest.raises(ValueError, match="at least 1"):
        bt.bound(n, rule)


def test_a_run_of_no_units_is_rejected_rather_than_promoting_on_day_one() -> None:
    """The same hole at the simulation: run >= 0 holds from day one, so n = 0 reached the rank with no data."""
    with pytest.raises(ValueError, match="at least 1"):
        bt.simulate(_obs(0.0), 0, rule="pr", trials=1)


def test_harm_runs_sort_merged_at_by_chronological_time() -> None:
    data = {
        "now": "2024-05-10T00:00:00+00:00",
        "prs": [
            {"agent": "opus", "merged_at": "2024-05-01T10:00:00+00:00", "reverted": False,
             "packs": [{"tier": "LOW", "proven": True}]},
            {"agent": "opus", "merged_at": "2024-05-01T10:00:00+01:00", "reverted": True,
             "packs": [{"tier": "LOW", "proven": True}]},
        ],
    }

    assert bt.harm_runs(data, "opus", fix_forward=False)["LOW"] == 1


def test_the_rate_rule_promotes_below_demotes_above_and_holds_between() -> None:
    assert bt.rate_verdict(0, 100, 300, 0.06, mode="raw") == "short"  # fewer than W/2 packs
    assert bt.rate_verdict(3, 300, 300, 0.04, mode="raw") == "below"
    assert bt.rate_verdict(30, 300, 300, 0.04, mode="raw") == "above"
    assert bt.rate_verdict(12, 300, 300, 0.04, mode="raw") == "unclear"  # neither bound decides: hysteresis
    # a confirmed rate can't be called below T until labels narrow the real share
    assert bt.rate_verdict(3, 300, 300, 0.02, mode="confirmed") == "unclear"
    assert bt.rate_verdict(3, 300, 300, 0.02, mode="confirmed", r=10, m=60) == "below"


@pytest.mark.parametrize(("argv", "ran"), [([], "separated"), (["--rule", "compare"], "compare"),
                                           (["--separated"], "separated")])
def test_the_default_is_the_shipped_rule_and_the_others_stay_options(monkeypatch, argv: list[str], ran: str) -> None:
    seen = []
    monkeypatch.setattr(bt, "gather", lambda *a, **k: {})
    monkeypatch.setattr(bt, "separated", lambda *a, **k: seen.append("separated") or {})
    monkeypatch.setattr(bt, "report", lambda *a, **k: seen.append("compare") or {})
    assert bt.main(["out", "--json", *argv]) == 0
    assert seen == [ran]


@pytest.mark.parametrize("bad_rule", ["Pr", "merge", "unknown", ""])
def test_bound_rejects_unknown_rule(bad_rule: str) -> None:
    with pytest.raises(ValueError, match="unknown rule"):
        bt.bound(60, bad_rule)


def test_short_is_fewer_than_half_an_odd_window() -> None:
    assert bt.rate_verdict(0, 2, 5, 0.06, mode="raw") == "short"
    assert bt.rate_verdict(0, 3, 5, 0.06, mode="raw") != "short"


@pytest.mark.parametrize(("now", "points"), [("2024-05-15T10:00:00+00:00", 2), ("2024-05-17T10:00:00+00:00", 3)])
def test_the_replay_ends_now_once(now: str, points: int) -> None:
    pack = {"tier": "LOW", "proven": True, "came_back_at": None}
    data = {"now": now, "prs": [{"agent": "opus", "merged_at": "2024-05-01T10:00:00+00:00", "packs": [pack]}]}
    assert len(bt.replay(data, w=4, t=0.06, mode="raw")["LOW"]) == points


@pytest.mark.parametrize("argv", [["--confirm", "0.1"], ["--label-days", "5"], ["--block", "any"]])
def test_a_flag_the_rule_never_reads_is_refused(monkeypatch, capsys, argv: list[str]) -> None:
    monkeypatch.setattr(bt, "gather", lambda *a, **k: pytest.fail("ran with an ignored flag"))
    with pytest.raises(SystemExit):
        bt.main(["out", *argv])
    assert argv[0] in capsys.readouterr().err
