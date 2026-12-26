"""The cost fixture's $/success is priced spend over successes, never priced plus estimate.

web/e2e/mock.ts serves web/fixtures/spend/cost.json unchanged as GET /audit/cost/efficiency.json
(web/fixtures/spend/index.json), and the cost page prints usd_per_success as stored.
"""
from __future__ import annotations

import json
from pathlib import Path

FIXTURE = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "spend" / "cost.json"


def _successes(row: dict) -> int:
    return int(row["resolved"]) + int(row["correct_verdict"])


def _priced_per_success(usd: float, successes: int) -> float:
    return round(usd / successes, 4)


def _interval(usd: float, n: int, bounds: list[float | None] | None) -> list[float | None] | None:
    """Success-share bounds carried through with mean priced cost per action (usd / n) held fixed."""
    if not bounds or len(bounds) != 2 or n <= 0:
        return None
    lo, hi = bounds
    mean = usd / n
    return [round(mean / hi, 4) if hi else None, round(mean / lo, 4) if lo else None]


def test_cost_fixture_waste_by_cause_reconciles_with_wasted_sessions() -> None:
    """Waste is partitioned by cause: every session that ended in nothing lands in exactly one cause row, so the
    cause rows account for wasted_sessions (auditor/cost_efficiency.py waste()), and a session cause row must never
    be empty, since an unattributed session shows up as its own "unknown" bucket rather than vanishing."""
    body = json.loads(FIXTURE.read_text(encoding="utf-8"))
    waste = body["waste"]
    caused = sum(int(row["sessions"]) for row in waste["by_cause"])
    assert caused == waste["wasted_sessions"], (
        "waste by_cause sessions do not reconcile with wasted_sessions", caused, waste["wasted_sessions"])
    for row in waste["by_cause"]:
        assert row["cause"], ("cause row without a cause", row)
        assert int(row["sessions"]) + int(row["units"]) > 0, ("empty cause row", row)


def test_cost_fixture_usd_per_success_is_priced_spend_only() -> None:
    body = json.loads(FIXTURE.read_text(encoding="utf-8"))
    by_cohort: dict[tuple, float | None] = {}
    for row in body["efficiency"]:
        successes = _successes(row)
        usd = row["usd"]
        key = (row["action_type"], row["model"], row["tier"], row["n"], successes, row["priced"])
        assert key not in by_cohort, ("duplicate efficiency cohort", key)
        if usd is None or successes <= 0:
            assert row["usd_per_success"] is None, key
            # usd_per_success is null (no successes, or nothing priced): the interval is undefined too.
            assert row["usd_per_success_interval"] is None, key
            by_cohort[key] = None
            continue
        priced = _priced_per_success(usd, successes)
        # Adding the estimate (plan-billed sessions imputed at the priced mean) is not comparable.
        estimate = row.get("usd_estimate") or 0
        assert row["usd_per_success"] == priced, (key, row["usd_per_success"], priced)
        assert row["usd_per_success"] != round((usd + estimate) / successes, 4) or estimate == 0
        assert row["usd_per_success_interval"] == _interval(usd, row["n"], row["success_interval"]), key
        by_cohort[key] = priced

    assert body["cheaper_model"], "fixture has no cheaper_model cells to cross-check"
    compared = 0
    for cell in body["cheaper_model"]:
        for side_name, model in (("cheaper_side", cell["cheaper"]), ("dearer_side", cell["dearer"])):
            side = cell[side_name]
            key = (cell["action_type"], model, cell["tier"], side["n"], side["successes"], side["priced"])
            assert key in by_cohort, ("cheaper_model side has no matching efficiency row", key)
            compared += 1
            assert side["usd_per_success"] == by_cohort[key], (key, side["usd_per_success"], by_cohort[key])

    assert compared == 2 * len(body["cheaper_model"]), (
        f"only {compared} cheaper_model sides matched an efficiency row")
