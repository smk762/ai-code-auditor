from __future__ import annotations

from datetime import datetime

import pytest

from auditor.spend_ledger import get_ledger
from auditor.usage_dashboard import usage_data


def test_usage_data_aggregates_by_lane_process_and_hour(monkeypatch: pytest.MonkeyPatch, set_limits) -> None:
    set_limits({"spend.total_usd": 100})
    led = get_ledger()
    led.record("conductor", "claude-opus-5-5", 100_000, 10_000, note="security:t1")  # $0.60
    led.record("audit", "claude-haiku-5-5", 1_000_000, 0, note="argus-cortex")  # $0.10
    led.record("audit", "claude-haiku-5-5", 1_000_000, 0, note="argus-cortex")  # $0.10

    d = usage_data("7d")
    assert d["range_totals"]["calls"] == 3
    assert d["month"]["spent"] == pytest.approx(0.8)
    assert d["month"]["cap"] == 100
    procs = {p["name"]: p for p in d["processes"]}
    assert procs["audit · argus-cortex"]["calls"] == 2
    assert d["processes"][0]["name"] == "conductor · security:t1"  # hungriest first
    today = datetime.now().date().isoformat()
    assert d["daily"][today]["audit"] == pytest.approx(0.2)
    assert sum(d["heatmap"][today]) == pytest.approx(0.8)
    assert {m["model"] for m in d["models"]} == {"claude-opus-5-5", "claude-haiku-5-5"}
    assert d["top_hours"][0]["top_lane"] == "conductor"



def test_the_shared_cap_is_measured_against_every_profiles_spend(monkeypatch: pytest.MonkeyPatch, set_limits) -> None:
    """#986: the total cap counts every profile, so what is left must too. The lane charts stay this profile's."""
    set_limits({"spend.total_usd": 10})
    led = get_ledger()
    led.record("audit", "claude-haiku-5-5", 10_000_000, 0, note="mine")  # $1
    with monkeypatch.context() as m:
        m.setattr(type(led), "scope", staticmethod(lambda: "client"))
        led.record("audit", "claude-haiku-5-5", 40_000_000, 0, note="theirs")  # $4

    d = usage_data("month")
    assert d["month"]["spent"] == pytest.approx(led.spent_toward_total()) == pytest.approx(5.0)
    assert d["month"]["other_profiles"] == pytest.approx(4.0)
    assert d["month"]["burn_per_day"] == pytest.approx(5.0 / min(7, datetime.now().day), abs=1e-4)
    assert [c["actual"] for c in d["cumulative"] if c["actual"] is not None][-1] == pytest.approx(5.0)
    assert next(p for p in d["providers"] if p["id"] == "anthropic")["month"]["cost"] == pytest.approx(5.0)
    assert d["range_totals"]["cost"] == pytest.approx(1.0)
    assert [p["name"] for p in d["processes"]] == ["audit · mine"]


def test_burn_rate_excludes_manual_and_baseline_one_offs() -> None:
    led = get_ledger()
    led.record_manual("eval", 15.0, note="evals")
    led.record("audit_batch", "claude-opus-5-5", 5_000_000, 0, batch=True, note="baseline:argus-mask")  # $10
    led.record("audit", "claude-haiku-5-5", 7_000_000, 0, note="argus-mask")  # $0.70

    m = usage_data("month")["month"]
    assert m["spent"] == pytest.approx(25.7)
    assert m["one_off"] == pytest.approx(25.0)
    burn_days = min(7, datetime.now().day)  # window is clipped to the budget-month start
    assert m["burn_per_day"] == pytest.approx(0.7 / burn_days, abs=1e-4)


def test_usage_endpoints() -> None:
    from fastapi.testclient import TestClient

    from auditor.audit_api import app

    client = TestClient(app)
    assert client.get("/audit/usage.json?range=14d").json()["range"] == "14d"
    assert client.get("/audit/usage.json?range=bogus").status_code == 400


def test_each_section_is_that_part_of_the_full_answer() -> None:
    from fastapi.testclient import TestClient

    from auditor.audit_api import app
    from auditor.usage_dashboard import SECTIONS

    get_ledger().record("audit", "claude-haiku-5-5", 1_000_000, 0, note="forge")
    client = TestClient(app)
    full = client.get("/audit/usage.json?range=7d").json()
    for name in ("lanes", "models"):
        part = client.get(f"/audit/usage/{name}.json?range=7d").json()
        assert part == {k: full[k] for k in ("generated_at", "range", "range_start", *SECTIONS[name])}
        assert client.get(f"/audit/usage/{name}.json?range=bogus").status_code == 422
    assert client.get("/audit/usage/budget.json").json()["month"] == full["month"]  # the month, whatever the range
    assert client.get("/audit/usage/burn.json").json()["cumulative"] == full["cumulative"]


def test_next_reset_clamps_to_month_end():
    from datetime import date

    from auditor.usage_dashboard import _next_reset

    assert _next_reset(date(2026, 1, 31)) == date(2026, 2, 28)
    assert _next_reset(date(2028, 1, 30)) == date(2028, 2, 29)
    assert _next_reset(date(2026, 3, 31)) == date(2026, 4, 30)
    assert _next_reset(date(2026, 12, 15)) == date(2027, 1, 15)


@pytest.mark.parametrize("key", ["week", "7days", "all", "1.5d", ""])
def test_unparseable_range_falls_back_instead_of_raising(key: str) -> None:
    d = usage_data(key)
    assert d["range"] == key and d["range_start"]


def test_headline_projection_matches_the_chart_end() -> None:
    led = get_ledger()
    led.record("audit", "claude-haiku-5-5", 7_000_000, 0, note="argus-mask")  # $0.70 recurring
    d = usage_data("month")
    assert d["month"]["burn_per_day"] > 0
    assert d["month"]["projected"] == pytest.approx(d["cumulative"][-1]["projected"], abs=1e-3)


def _status_input(spent, cap, projected, days_left=9, lanes=()):
    return {"month": {"spent": spent, "cap": cap, "projected": projected, "days_left": days_left},
            "lanes": [{"lane": n, "month_spent": s, "cap": c} for n, s, c in lanes]}


def test_a_zero_cap_with_a_negative_month_spend_is_a_percent_not_a_crash() -> None:
    """A total cap of 0 is a cap (it refuses every call), and a refund can leave the month's spend below zero. That
    used to divide by the cap in the status line and raise ZeroDivisionError."""
    from auditor.usage_dashboard import usage_status

    refunded = usage_status(_status_input(-1.25, 0, 0, 1))
    assert "of $0 cap (0%)" in refunded["summary"]
    assert "(100%)" in usage_status(_status_input(0, 0, 0, 1))["summary"]  # zero spend under a zero cap: reached
    assert "(0%)" in usage_status(_status_input(-5, 190, 0, 1))["summary"]  # a refund below a real cap: no negative %


def test_usage_json_carries_a_status_line(monkeypatch: pytest.MonkeyPatch, set_limits) -> None:
    set_limits({"spend.total_usd": 100})
    get_ledger().record("audit", "claude-haiku-5-5", 7_000_000, 0, note="argus-mask")  # $0.70
    d = usage_data("7d")
    assert d["summary"].startswith("Claude API spend this month: $0.70 of $100 cap (1%), projected $")
    assert len(d["summary"]) <= 200
    assert d["spoken"].startswith("Claude API spend this month is under a dollar of a 100 dollar cap")
    assert d["severity"] == "info"
    assert "month" in d and "lanes" in d  # additive: existing fields untouched


def _short(label: str, date: str) -> dict:
    return {"label": label, "run_out": {"date": date, "days": 1, "warn": True}}


@pytest.mark.parametrize("dates", [("2026-12-30",) * 3, ("2026-12-29", "2026-12-30", "2026-12-31")])
def test_a_long_summary_still_names_every_account_whose_credit_runs_out(dates: tuple[str, ...]) -> None:
    """pack-ai-code-auditor-ae935492cb: the credit text came after the lanes and was cut first, so a warning could
    show without its reason (on 2026-12-30 it lost two of three accounts)."""
    from auditor.usage_dashboard import usage_status

    labels = ("Anthropic (Claude)", "Google Gemini", "xAI (Grok)")
    data = _status_input(657.04, 800, 692.10, 2, [("audit", 27.5, 30), ("hunter_loop", 24.8, 25)])
    data["accounts"] = [_short(label, d) for label, d in zip(labels, dates, strict=True)]
    got = usage_status(data)
    assert got["severity"] == "warning" and len(got["summary"]) <= 200
    assert "credit runs out" in got["summary"] and all(label in got["summary"] for label in labels)
    # when they all run out on one day there is room for it
    assert ("~2026-12-30" in got["summary"]) is (len(set(dates)) == 1)


@pytest.mark.parametrize("args, severity", [
    ((10, 100, 50), "info"),
    ((10, 100, 85), "notice"),
    ((10, 100, 50, 9, [("audit", 13, 15)]), "notice"),
    ((10, 100, 120), "warning"),
    ((10, 100, 50, 9, [("audit", 15, 15)]), "warning"),
    ((100, 100, 140), "critical"),
    ((500, None, 900), "info"),
    ((0, 0, 0), "critical"),  # a total cap of 0 refuses every call: it is a cap, not "no cap"
    ((10, 100, 50, 9, [("recurrence", 0, 0)]), "info"),  # a lane switched off at 0 is not an alert
])
def test_status_severity_follows_the_dashboard_thresholds(args, severity) -> None:
    from auditor.usage_dashboard import usage_status

    assert usage_status(_status_input(*args))["severity"] == severity


def test_status_text_is_short_and_speakable() -> None:
    from auditor.usage_dashboard import usage_status

    lanes = [(f"lane_number_{i}", 20, 15) for i in range(30)]
    s = usage_status(_status_input(101.5, 190, 260.25, 1, lanes))
    assert len(s["summary"]) <= 200 and s["summary"].endswith("...")
    assert s["summary"].startswith("Claude API spend this month: $101.50 of $190 cap (53%), projected $260.25; "
                                   "resets in 1 day; at lane cap: lane_number_0")
    assert not set("$%_;:/") & set(s["spoken"])
    assert "goes over the cap" in s["spoken"] and s["spoken"].endswith("The budget resets in 1 day.")

    one = usage_status(_status_input(5, 190, 20, 3, [("audit_batch", 40, 40)]))
    assert "The audit batch lane has hit its cap." in one["spoken"]
    assert one["summary"].endswith("; at lane cap: audit_batch")
    assert "reached" not in one["spoken"]

    full = usage_status(_status_input(190, 190, 190))
    assert "cap is reached" in full["spoken"]
    assert usage_status(_status_input(3, None, 9))["summary"] == (
        "Claude API spend this month: $3.00 (no cap), projected $9.00; resets in 9 days")


def test_status_text_at_the_edges_of_a_cap() -> None:
    from auditor.usage_dashboard import usage_status

    zero = usage_status(_status_input(0, 0, 0))
    assert zero["summary"].startswith("Claude API spend this month: $0.00 of $0 cap (100%)")
    assert "cap is reached" in zero["spoken"] and "no cap" not in zero["spoken"]
    off = usage_status(_status_input(5, 100, 9, 9, [("recurrence", 0, 0)]))
    assert "lane" not in off["summary"] and "lane" not in off["spoken"]

    # just under the cap is never shown as 100%: that figure means calls are refused
    close = usage_status(_status_input(199.6, 200, 199.9))
    assert "(99%)" in close["summary"] and "99 percent" in close["spoken"] and close["severity"] == "notice"
    assert "(100%)" in usage_status(_status_input(200, 200, 200))["summary"]
    assert "(125%)" in usage_status(_status_input(250, 200, 250))["summary"]

    # a large or fractional cap is written out, not rounded to six digits or put in scientific notation
    assert "of $1500000 cap" in usage_status(_status_input(10, 1_500_000, 50))["summary"]
    assert "of $12345.67 cap" in usage_status(_status_input(10, 12345.67, 50))["summary"]

    # a notice raised by a lane says which lane, in the spoken line as in the summary
    near = usage_status(_status_input(10, 100, 50, 9, [("audit_batch", 13, 15)]))
    assert near["severity"] == "notice" and "The audit batch lane is close to its cap." in near["spoken"]
    two = usage_status(_status_input(10, 100, 50, 9, [("audit", 13, 15), ("wiki", 9, 10)]))
    assert "The audit and wiki lanes are close to their caps." in two["spoken"]
    assert not set("$%_;:/") & set(two["spoken"])
