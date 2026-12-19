"""Manual harness-change metrics computed from the logs (auditor/harness_metrics.py)."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import harness_changes as hc
from auditor import harness_metrics as hm

T0 = datetime(2026, 12, 10, tzinfo=UTC)
DAY = timedelta(days=1)
RATE = "manual:pack_loop_resolve_rate"


def _sessions(out: Path, start: datetime, n: int, resolved: int, **kw) -> None:
    d = out / "pack_loop"
    d.mkdir(parents=True, exist_ok=True)
    with (d / f"{start:%Y-%m-%d}.jsonl").open("a") as fh:
        for i in range(n):
            fh.write(json.dumps({"started_at": (start + timedelta(minutes=i)).isoformat(), "session_id": f"s{i}",
                                 "status_after": "resolved" if i < resolved else "open", "cost_usd": 0.5,
                                 "billing": "api", **kw}) + "\n")


def _add(out: Path, **kw) -> dict:
    return hc.add(out, **{"component": "autonomy", "change": "x", "rationale": "a reason of twenty characters",
                          "metric": RATE, "better": "up", "expect": "better", "judge_days": 7, "now": T0,
                          "before": {"value": 0.5, "n": 40, "min_n": 30}, **kw})


def _last(out: Path) -> dict:
    return json.loads((out / hc.HISTORY_NAME).read_text().splitlines()[-1])


def test_a_change_is_judged_on_its_own_window(tmp_path: Path) -> None:
    _sessions(tmp_path, T0 - 3 * DAY, 40, 20)
    _sessions(tmp_path, T0 + DAY, 40, 30)
    _sessions(tmp_path, T0 + 9 * DAY, 40, 0)  # past the judge date: another change's work, whenever this one is read
    _add(tmp_path)
    assert hc.observe_due(tmp_path, now=T0 + 6 * DAY)["observed"] == 0
    assert hc.observe_due(tmp_path, now=T0 + 20 * DAY)["observed"] == 1
    row = _last(tmp_path)
    assert (row["source"], row["after"]["value"], row["after"]["n"], row["verdict"]) == ("computed", 0.75, 40, "as_expected")
    assert hc.observe_due(tmp_path, now=T0 + 21 * DAY)["observed"] == 0  # once


@pytest.mark.parametrize("recorded", [0.778, 0.4, None])
def test_a_formula_that_gives_another_baseline_never_judges(tmp_path: Path, recorded) -> None:
    _add(tmp_path, before={"value": recorded, "n": 40, "min_n": 30})  # before the logs exist: None stays None
    _sessions(tmp_path, T0 - 3 * DAY, 40, 20)
    _sessions(tmp_path, T0 + DAY, 40, 30)
    counts = hc.observe_due(tmp_path, now=T0 + 20 * DAY)
    assert (counts["observed"], counts["manual"]) == (0, 1) and _last(tmp_path)["type"] == "change"


def test_a_thin_sample_waits_then_is_insufficient(tmp_path: Path) -> None:
    _sessions(tmp_path, T0 - 3 * DAY, 40, 20)
    _sessions(tmp_path, T0 + DAY, 5, 5)
    _add(tmp_path)
    assert hc.observe_due(tmp_path, now=T0 + 8 * DAY)["accruing"] == 1
    assert hc.observe_due(tmp_path, now=T0 + hc.CEILING)["observed"] == 1
    assert _last(tmp_path)["verdict"] == "insufficient"


def test_changes_judged_on_the_same_days_name_each_other(tmp_path: Path) -> None:
    _sessions(tmp_path, T0 - 3 * DAY, 40, 20)
    _sessions(tmp_path, T0 + DAY, 40, 30)
    a, b = _add(tmp_path), _add(tmp_path, change="y")
    hc.observe_due(tmp_path, now=T0 + 8 * DAY)
    assert _last(tmp_path)["change_id"] == b["id"] and _last(tmp_path)["also_judged"] == [a["id"]]


def test_a_new_change_gets_its_baseline_from_the_logs(tmp_path: Path) -> None:
    _sessions(tmp_path, T0 - 14 * DAY, 10, 0)
    _sessions(tmp_path, T0 - 3 * DAY, 30, 20)
    row = _add(tmp_path, before=None)
    assert row["before"] == {"value": 0.5, "n": 40, "min_n": 30} and not hc.unjudgeable(row)
    with pytest.raises(hc.HarnessChangeError, match="better up"):
        _add(tmp_path, before=None, better="down")


def test_a_change_with_no_usable_baseline_is_named(tmp_path: Path) -> None:
    _add(tmp_path, metric="manual:something_else", before={"value": 3.0, "n": 12})
    [c] = hc.report(tmp_path, now=T0)["changes"]
    assert c["unjudgeable"] == "recorded without --min-n"


def test_plan_sessions_and_preflight_skips_cost_nothing(tmp_path: Path) -> None:
    _sessions(tmp_path, T0, 2, 1)
    _sessions(tmp_path, T0, 5, 5, billing="plan", cost_usd=9)
    _sessions(tmp_path, T0, 5, 0, preflight="already fixed")
    logs = hm.Logs(tmp_path)
    assert hm.read(logs, "pack_loop_usd_per_resolve", T0, T0 + DAY) == {"value": 1.0, "n": 1}
    assert hm.read(logs, "pack_loop_resolve_rate", T0, T0 + DAY)["n"] == 7


def test_validator_metrics_read_the_action_log(tmp_path: Path) -> None:
    rows = [{"at": T0.isoformat(), "route": "/audit/validate_patch", "status": 200, "ms": i * 1000} for i in range(1, 101)]
    rows += [{"at": T0.isoformat(), "route": "/audit/validate_patch", "status": 429, "ms": 1}] * 100
    rows += [{"at": T0.isoformat(), "route": "/mcp", "status": 200, "ms": 9_999_999}]
    (tmp_path / "api_actions.jsonl").write_text("cut sho\n" + "".join(json.dumps(r) + "\n" for r in rows))
    logs = hm.Logs(tmp_path)
    assert hm.read(logs, "validate_patch_p95_s", T0, T0 + DAY) == {"value": 95.0, "n": 100}
    assert hm.read(logs, "validate_patch_429_and_422_share", T0, T0 + DAY) == {"value": 0.5, "n": 200}
