"""Spend, tokens and calls per provider and model, this budget month and last (#501): the usage page's card,
``spend_by_provider`` in /audit/usage.json and ``ai-audit budget``."""
import sys
from datetime import date, datetime

import pytest

from auditor import provider_spend
from auditor.providers import provider_of
from auditor.spend_ledger import SpendLedger, get_ledger
from auditor.usage_dashboard import usage_data

TODAY = date(2026, 12, 7)  # reset_day 27: this month from 2026-11-27, last from 2026-10-27


def _row(led: SpendLedger, when: datetime, model: str, tin: int, tout: int, usd: float, profile: str = "") -> None:
    led._conn.execute("INSERT INTO spend (ts, lane, model, input_tokens, output_tokens, cost_usd, note, profile) "
                      "VALUES (?,?,?,?,?,?,?,?)", (when.timestamp(), "audit", model, tin, tout, usd, "", profile))
    led._conn.commit()


def _by_id(data: dict) -> dict[str, dict]:
    return {p["id"]: p for p in data["providers"]}


def test_spend_splits_by_provider_and_model_across_two_budget_months_at_the_reset_day(set_limits) -> None:
    set_limits({"spend.reset_day": 27})
    led = get_ledger()
    _row(led, datetime(2026, 10, 26, 23, 59), "claude-opus-5-5", 9, 9, 9.0)       # before last month: never counted
    _row(led, datetime(2026, 10, 27, 0, 1), "claude-opus-5-5", 100, 10, 1.0)      # last month's first minute
    _row(led, datetime(2026, 11, 26, 23, 59), "grok-4.3", 200, 20, 0.5)           # last month's last minute
    _row(led, datetime(2026, 11, 27, 0, 1), "grok-4.3", 300, 30, 0.25)            # this month's first minute
    _row(led, datetime(2026, 11, 28, 12, 0), "grok-4.7", 50, 5, 0.75, "acme")      # another profile: one bill
    _row(led, datetime(2026, 12, 5, 9, 0), "claude-haiku-5-5", 1000, 100, 0.125)
    _row(led, datetime(2026, 12, 5, 9, 5), "claude-haiku-5-5", 1000, 100, 0.125)
    _row(led, datetime(2026, 12, 6, 9, 0), "manual", 0, 0, 3.0)

    d = provider_spend.provider_spend(led, today=TODAY)
    assert d["months"] == {"this": {"start": "2026-11-27", "until": "2026-12-27"},
                           "last": {"start": "2026-10-27", "until": "2026-11-27"}}
    p = _by_id(d)
    assert [x["id"] for x in d["providers"]] == ["anthropic", "gemini", "xai", "other"]  # no OpenAI: no calls
    assert p["anthropic"]["this"] == {"calls": 2, "input_tokens": 2000, "output_tokens": 200, "cost": 0.25}
    assert p["anthropic"]["last"] == {"calls": 1, "input_tokens": 100, "output_tokens": 10, "cost": 1.0}
    assert p["xai"]["this"] == {"calls": 2, "input_tokens": 350, "output_tokens": 35, "cost": 1.0}
    assert p["xai"]["last"] == {"calls": 1, "input_tokens": 200, "output_tokens": 20, "cost": 0.5}
    xai_models = {m["model"]: m for m in p["xai"]["models"]}
    assert xai_models["grok-4.3"]["this"]["calls"] == 1 and xai_models["grok-4.3"]["last"]["calls"] == 1
    assert xai_models["grok-4.7"]["last"]["calls"] == 0
    assert p["gemini"]["this"] == p["gemini"]["last"] == {"calls": 0, "input_tokens": 0, "output_tokens": 0,
                                                          "cost": 0.0}
    assert p["other"]["this"]["cost"] == 3.0 and [m["model"] for m in p["other"]["models"]] == ["manual"]
    assert d["totals"]["this"]["cost"] == pytest.approx(4.25)
    assert d["totals"]["last"]["cost"] == pytest.approx(1.5)


def test_zero_spend_providers_are_omitted_except_the_three_main_ones(set_limits) -> None:
    set_limits({"spend.reset_day": 1})
    led = get_ledger()
    assert [x["id"] for x in provider_spend.provider_spend(led, today=TODAY)["providers"]] == [
        "anthropic", "gemini", "xai"]
    _row(led, datetime(2026, 11, 20), "gpt-5", 10, 1, 0.01)  # last month only: still listed
    p = _by_id(provider_spend.provider_spend(led, today=TODAY))
    assert list(p) == ["anthropic", "gemini", "xai", "openai"]
    assert p["openai"]["last"]["calls"] == 1 and p["openai"]["this"]["calls"] == 0


def test_the_usage_json_and_budget_command_show_it(set_limits, capsys: pytest.CaptureFixture[str],
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    set_limits({"spend.reset_day": 1})
    led = get_ledger()
    led.record("audit", "grok-4.3", 1_000_000, 0, note="r")
    sp = usage_data("7d")["spend_by_provider"]
    assert _by_id(sp)["xai"]["this"]["input_tokens"] == 1_000_000
    assert "accounts" in usage_data("7d")  # earlier keys kept

    import cli

    monkeypatch.setattr(sys, "argv", ["ai-audit", "budget"])
    cli.main()
    out = capsys.readouterr().out
    assert "Spend per provider and model" in out
    assert any(line.strip().startswith("xai") and "1,000,000 in" in line for line in out.splitlines())
    assert any(line.strip().startswith("grok-4.3") for line in out.splitlines())


def test_a_prefixed_outside_model_the_bare_name_hides_keeps_its_provider() -> None:
    led = get_ledger()
    led.record("audit", "xai/some-new-model", 10, 1)
    led.record("audit", "xai/grok-4.3", 10, 1)
    led.record("audit", "anthropic/claude-haiku-5-5", 10, 1)
    models = {m for m, *_ in led.totals_by_model(0)}
    assert models == {"xai/some-new-model", "grok-4.3", "claude-haiku-5-5"}
    # Each record costs something (e.g. cost > 0), so xai spend should reflect both records.
    # Specifically, xai spend must include the cost of xai/some-new-model as well as xai/grok-4.3.
    rows = led.rows_since(0)
    xai_rows = [r for r in rows if provider_of(r[2]) == "xai"]
    expected_xai = sum(r[7] for r in xai_rows)
    assert led.spent_by_provider()["xai"] == pytest.approx(expected_xai)
    assert led.spent_by_provider()["xai"] > 0
