"""Per-provider budget left, credit left and run-out (#501's "remaining credit in the UI").

Credit left = a person's latest reading minus the spend recorded after it; a provider with no reading is unknown
(null), never $0, and spend from before the reading is never subtracted from it."""
from __future__ import annotations

import sqlite3
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import agent_tokens, audit_api, provider_credit
from auditor.spend_ledger import SpendLedger, get_ledger
from auditor.usage_dashboard import usage_data, usage_status

DAY = 86400


def _spend(led: SpendLedger, ts: float, model: str, usd: float, note: str = "", lane: str = "audit") -> None:
    led._conn.execute("INSERT INTO spend (ts, lane, model, input_tokens, output_tokens, cost_usd, note) "
                      "VALUES (?,?,?,0,0,?,?)", (ts, lane, model, usd, note))
    led._conn.commit()


def _acc(led: SpendLedger | None = None, **kw) -> dict[str, dict]:
    return {a["id"]: a for a in provider_credit.accounts(led or get_ledger(), **kw)}


def test_budget_left_per_provider_comes_from_the_limits_caps(set_limits) -> None:
    set_limits({"spend.total_usd": 100, "spend.providers.xai_usd": 20, "spend.providers.gemini_usd": None,
                "spend.providers.openai_usd": None})
    led = get_ledger()
    now = time.time()
    _spend(led, now, "claude-opus-5-5", 30.0)
    _spend(led, now, "manual", 5.0, lane="eval")  # the total cap counts manual entries: Anthropic's budget
    _spend(led, now, "grok-4.7", 4.0)
    _spend(led, now, "gemini-2.5-pro", 1.5)
    acc = _acc(led)
    assert acc["anthropic"]["budget"] == {"cap": 100, "spent": 35.0, "left": 65.0}
    assert acc["xai"]["budget"] == {"cap": 20, "spent": 4.0, "left": 16.0}
    assert acc["gemini"]["budget"] == {"cap": None, "spent": 1.5, "left": None}  # no cap: no budget figure
    assert "openai" not in acc  # no spend, no cap, no reading


def test_openai_is_listed_once_it_has_a_cap_spend_or_reading(set_limits) -> None:
    set_limits({"spend.providers.openai_usd": None})
    led = get_ledger()
    assert "openai" not in _acc(led)
    led.record_credit("openai", 3.0)
    assert _acc(led)["openai"]["credit_left"] == 3.0


def test_credit_is_the_reading_minus_spend_since_and_spend_before_it_is_excluded() -> None:
    led = get_ledger()
    now = time.time()
    _spend(led, now - 2 * DAY, "grok-4.7", 7.0)  # before the reading: already in the balance read
    led.record_credit("xai", 50.0, "console", ts=now - DAY)
    _spend(led, now - DAY / 2, "grok-4.7", 2.5)
    _spend(led, now - DAY / 2, "claude-opus-5-5", 9.0)  # another provider's spend
    _spend(led, now - DAY / 2, "gemini-2.5-pro", 1.0)
    acc = _acc(led)
    x = acc["xai"]
    assert x["credit_left"] == pytest.approx(47.5)
    assert x["credit"]["reading"] == 50.0 and x["credit"]["spent_since"] == pytest.approx(2.5)
    assert x["credit"]["note"] == "console"
    assert x["credit"]["read_at"].endswith("Z") and x["credit"]["age_days"] == pytest.approx(1.0, abs=0.05)
    # the latest reading wins, and only spend after it counts
    led.record_credit("xai", 40.0, ts=now - DAY / 4)
    assert _acc(led)["xai"]["credit_left"] == pytest.approx(40.0)


def test_no_reading_is_unknown_never_zero() -> None:
    led = get_ledger()
    _spend(led, time.time(), "claude-opus-5-5", 3.0)
    for a in provider_credit.accounts(led):
        assert a["credit_left"] is None and a["credit"] is None and a["run_out"] is None
        assert "credit unknown" in provider_credit.line(a)
    d = usage_data("month")
    assert all(a["credit_left"] is None for a in d["accounts"])
    html = TestClient(audit_api.app).get("/audit/usage").text
    assert 'a.credit_left == null ? `<span class="status warn">unknown</span>`' in html


def test_run_out_projection_warns_before_the_reset() -> None:
    today, reset = date(2026, 12, 7), date(2027, 1, 1)
    assert provider_credit.run_out(10.0, 1.0, today, reset) == {"date": "2026-12-17", "days": 10, "warn": True}
    assert provider_credit.run_out(100.0, 1.0, today, reset)["warn"] is False
    assert provider_credit.run_out(10.0, 0.0, today, reset) is None  # nothing burning it
    assert provider_credit.run_out(-1.0, 1.0, today, reset) == {"date": "2026-12-07", "days": 0, "warn": True}


def test_burn_is_the_trailing_7_day_recurring_spend_and_drives_the_warning(set_limits) -> None:
    set_limits({"spend.reset_day": 1})
    led = get_ledger()
    now = datetime.now()
    led.record_credit("gemini", 10.0, ts=now.timestamp() - 30 * DAY)
    for i in range(7):  # $1/day for the last 7 days
        _spend(led, (now - timedelta(days=i)).timestamp(), "gemini-2.5-pro", 1.0)
    _spend(led, now.timestamp(), "gemini-2.5-pro", 50.0, note="baseline:sweep")  # a one-off: not burn
    g = _acc(led, now=now)["gemini"]
    assert g["burn_per_day"] == pytest.approx(1.0)
    assert g["credit_left"] == pytest.approx(10.0 - 57.0)
    assert g["run_out"]["warn"] is True and g["run_out"]["date"] == now.date().isoformat()

    led2 = SpendLedger(Path(led.path).with_name("other.db"))
    led2.record_credit("gemini", 1000.0, ts=now.timestamp() - DAY)
    _spend(led2, now.timestamp(), "gemini-2.5-pro", 7.0)
    g2 = _acc(led2, now=now)["gemini"]
    assert g2["run_out"]["date"] == (now.date() + timedelta(days=993)).isoformat() and not g2["run_out"]["warn"]


def test_a_short_account_raises_the_status_line() -> None:
    led = get_ledger()
    led.record_credit("xai", 1.0, ts=time.time() - DAY)
    _spend(led, time.time(), "grok-4.7", 2.0)
    d = usage_data("month")
    assert d["severity"] in ("warning", "critical")
    assert "xAI (Grok) credit runs out" in d["summary"] and "xAI (Grok) credit is spent." in d["spoken"]
    quiet = {**d, "accounts": []}
    assert "credit" not in usage_status(quiet)["summary"]


def test_a_reading_must_be_a_known_provider_and_a_real_amount() -> None:
    led = get_ledger()
    for bad in (("nobody", 1.0), ("xai", -1.0), ("xai", float("nan")), ("xai", float("inf"))):
        with pytest.raises(ValueError):
            led.record_credit(*bad)


# ── the API route ───────────────────────────────────────────────────────────
SHARED = "shared-" + "t" * 25


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    monkeypatch.delenv("AI_AUDIT_AUTH_OPEN", raising=False)
    return TestClient(audit_api.app, raise_server_exceptions=False)


def test_the_route_refuses_without_a_person(api: TestClient) -> None:
    body = {"provider": "xai", "usd": 12.5, "note": "console"}
    assert api.post("/audit/usage/credit", json=body).status_code == 401
    assert api.post("/audit/usage/credit", json=body, headers={"X-API-Token": "wrong"}).status_code == 401
    work = agent_tokens.add("claude-code:claude-opus-5.5", "work", note="test")
    assert api.post("/audit/usage/credit", json=body, headers={"X-API-Token": work}).status_code == 403
    assert get_ledger().latest_credit("xai") is None
    admin = agent_tokens.add("cursor", "admin", note="test")  # a reading is a person's: no agent token, admin included
    assert api.post("/audit/usage/credit", json=body, headers={"X-API-Token": admin}).status_code == 403
    assert get_ledger().latest_credit("xai") is None
    r = api.post("/audit/usage/credit", json=body, headers={"X-API-Token": SHARED})
    assert r.status_code == 200 and r.json()["credit_left"] == 12.5
    r = api.post("/audit/usage/credit", json={**body, "usd": 20}, headers={"X-API-Token": SHARED})
    assert r.status_code == 200 and r.json()["credit"]["reading"] == 20
    [x] = [a for a in api.get("/audit/usage.json").json()["accounts"] if a["id"] == "xai"]
    assert x["credit"]["reading"] == 20 and x["credit_left"] == 20


def test_the_route_rejects_a_bad_reading(api: TestClient) -> None:
    h = {"X-API-Token": SHARED}
    assert api.post("/audit/usage/credit", json={"provider": "nobody", "usd": 1}, headers=h).status_code == 422
    assert api.post("/audit/usage/credit", json={"provider": "xai", "usd": -1}, headers=h).status_code == 422
    assert get_ledger().latest_credit("xai") is None


# ── the migration ───────────────────────────────────────────────────────────
def test_an_old_ledger_gains_the_credit_table_and_keeps_its_rows(tmp_path: Path) -> None:
    path = tmp_path / "spend.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE spend (ts REAL NOT NULL, lane TEXT NOT NULL, model TEXT NOT NULL, "
                 "input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, cost_usd REAL NOT NULL, "
                 "note TEXT DEFAULT '')")
    conn.executemany("INSERT INTO spend (ts, lane, model, input_tokens, output_tokens, cost_usd) "
                     "VALUES (?, 'wiki', 'claude-opus-5-5', 1, 1, ?)", [(time.time(), 0.5), (time.time(), 0.25)])
    conn.commit()
    conn.close()
    led = SpendLedger(path)
    SpendLedger(path)  # a second open migrates nothing and raises nothing
    assert led.spent("wiki") == pytest.approx(0.75)
    assert led.latest_credit("anthropic") is None
    led.record_credit("anthropic", 100.0)
    assert led.latest_credit("anthropic")[1] == 100.0
    assert led._conn.execute("SELECT COUNT(*) FROM spend").fetchone()[0] == 2


def test_cli_credit_set_and_budget_print_the_provider_lines(capsys: pytest.CaptureFixture[str],
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    import cli

    monkeypatch.setattr("sys.argv", ["ai-audit", "credit", "set", "xai", "25", "--note", "console"])
    cli.main()
    assert "credit $25.00 left" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["ai-audit", "budget"])
    cli.main()
    out = capsys.readouterr().out
    assert "xai" in out and "credit $25.00 left" in out
    assert "anthropic" in out and "credit unknown" in out
