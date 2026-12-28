"""Harness change log, spend against gain (#223): cost read from the ledger at read time, never typed in or
rewritten; unknown spend is never $0; $ per unit of gain only with both sides and a verdict that isn't thin."""
from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import harness_changes as hc
from auditor.spend_ledger import SpendLedger, spent_matching

T0 = datetime(2026, 12, 1, tzinfo=UTC)
WHY = "the prose rules pass turns prose into checks"


@pytest.fixture()
def ledger(tmp_path: Path, monkeypatch) -> Path:
    db = tmp_path / "spend.db"
    SpendLedger(db)  # creates the table as production does
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(db))
    return db


def _row(db: Path, at: datetime, lane: str, usd: float, note: str = "", profile: str = "") -> None:
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO spend (ts, lane, model, input_tokens, output_tokens, cost_usd, note, profile) "
                 "VALUES (?,?,?,?,?,?,?,?)", (at.timestamp(), lane, "claude-sonnet-5-5", 1, 1, usd, note, profile))
    conn.commit()
    conn.close()


def _add(out: Path, **kw):
    args = {"component": "other", "change": "prose rules model pass", "rationale": WHY,
            "metric": "manual:prose_rules_no_check_precision", "better": "up",
            "before": {"value": 0.71, "n": 30, "min_n": 20}, "now": T0, **kw}
    return hc.add(out, **args)


def _only(out: Path, now: datetime) -> dict:
    [row] = hc.report(out, now=now)["changes"]
    return row


def test_spend_is_read_from_the_ledger_by_lane_note_and_window(tmp_path: Path, ledger: Path) -> None:
    _row(ledger, T0 - timedelta(hours=1), "prose_rules", 50.0)                       # before the window
    _row(ledger, T0 + timedelta(hours=1), "prose_rules", 1.25, "prose-rules repo-a")
    _row(ledger, T0 + timedelta(hours=2), "prose_rules", 0.75, "prose-rules repo-b")
    _row(ledger, T0 + timedelta(hours=3), "audit_batch", 9.0, "prose-rules lookalike")  # other lane
    _row(ledger, T0 + timedelta(days=20), "prose_rules", 7.0)                         # after judge_after
    _add(tmp_path, spend_lanes=["prose_rules"])
    assert _only(tmp_path, T0 + timedelta(days=30))["spend"]["usd"] == 2.0  # default window: at to judge_after
    _add(tmp_path, change="by note", spend_note_prefix="prose-rules ")
    _add(tmp_path, change="lane and note", spend_lanes=["prose_rules", "audit_batch"], spend_note_prefix="prose-rules")
    _add(tmp_path, change="explicit window", spend_lanes=["prose_rules"],
         spend_since="2026-11-30", spend_until="2026-12-01T01:30:00+00:00")
    rows = {r["change"]: r["spend"] for r in hc.report(tmp_path, now=T0 + timedelta(days=30))["changes"]}
    assert rows["by note"]["usd"] == 11.0
    assert rows["lane and note"]["usd"] == 11.0 and rows["lane and note"]["lanes"] == ["prose_rules", "audit_batch"]
    assert rows["explicit window"]["usd"] == 51.25


def test_a_profiles_spend_is_its_own(tmp_path: Path, ledger: Path, monkeypatch) -> None:
    _row(ledger, T0 + timedelta(hours=1), "eval", 2.0)
    _row(ledger, T0 + timedelta(hours=1), "eval", 30.0, profile="acme")
    default = _add(tmp_path, spend_lanes=["eval"])
    assert default["spend"]["profile"] == ""
    monkeypatch.setattr("auditor.profile.name", lambda: "acme")
    in_profile = _add(tmp_path / "acme", spend_lanes=["eval"])
    assert in_profile["spend"]["profile"] == "acme"
    later = T0 + timedelta(days=30)
    assert _only(tmp_path, later)["spend"]["usd"] == 2.0
    assert _only(tmp_path / "acme", later)["spend"]["usd"] == 30.0
    assert spent_matching(lanes=["eval"], since=0, profile="nobody") == 0.0


def test_spend_accrues_at_read_time_and_the_log_stays_append_only(tmp_path: Path, ledger: Path) -> None:
    c = _add(tmp_path, spend_lanes=["prose_rules"], spend_usd=1.5)
    first = (tmp_path / hc.HISTORY_NAME).read_text()
    _row(ledger, T0 + timedelta(hours=1), "prose_rules", 3.07)
    mid = _only(tmp_path, T0 + timedelta(days=1))
    assert mid["spend"]["usd"] == 4.57 and mid["spend"]["status"] == "accruing"
    _row(ledger, T0 + timedelta(days=2), "prose_rules", 1.0)
    hc.add_spend(tmp_path, c["id"], usd=0.43, note="judge run outside the ledger", now=T0 + timedelta(days=3))
    done = _only(tmp_path, T0 + timedelta(days=30))
    assert done["spend"]["usd"] == 6.0 and done["spend"]["manual_usd"] == 1.93 and done["spend"]["status"] == "known"
    text = (tmp_path / hc.HISTORY_NAME).read_text()
    assert text.startswith(first) and len(text.splitlines()) == 2  # the change's line is never rewritten
    _only(tmp_path, T0 + timedelta(days=31))
    assert (tmp_path / hc.HISTORY_NAME).read_text() == text  # reading writes nothing
    with pytest.raises(hc.HarnessChangeError, match="no change"):
        hc.add_spend(tmp_path, "hc-nope", usd=1, note="for nothing at all")


def test_a_spend_too_small_to_record_is_refused_not_silently_zero(tmp_path: Path) -> None:
    c = _add(tmp_path)
    with pytest.raises(hc.HarnessChangeError, match="0.0001"):
        hc.add_spend(tmp_path, c["id"], usd=0.00002, note="a per-call API cost under a cent")
    assert [r["type"] for r in hc.load(tmp_path)] == ["change"]  # nothing was written as $0
    assert hc.add_spend(tmp_path, c["id"], usd=0.0001, note="the smallest recorded cost")["usd"] == 0.0001
    with pytest.raises(hc.HarnessChangeError, match="0.0001"):
        _add(tmp_path, change="a sub-cent spend on the change line", spend_usd=0.00002)


def test_reading_never_writes_the_ledger(tmp_path: Path, monkeypatch) -> None:
    missing = tmp_path / "index" / "llm_spend.db"
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(missing))
    _add(tmp_path, spend_lanes=["eval"])
    assert _only(tmp_path, T0)["spend"]["status"] == "ledger_unreadable"
    assert not missing.parent.exists()


def test_no_spend_is_unknown_never_zero(tmp_path: Path, ledger: Path, monkeypatch) -> None:
    _add(tmp_path)
    row = _only(tmp_path, T0 + timedelta(days=30))
    assert row["spend"]["usd"] is None and row["spend"]["status"] == "unknown"
    rep = hc.report(tmp_path, now=T0)
    assert rep["spend"] == {"usd": 0.0, "changes_priced": 0, "changes_unknown": 1}
    _add(tmp_path, change="a lane that spent nothing", spend_lanes=["eval"])
    zero = next(r for r in hc.report(tmp_path, now=T0 + timedelta(days=30))["changes"] if r["spend"]["lanes"])
    assert zero["spend"]["usd"] == 0.0 and zero["spend"]["status"] == "known"  # the ledger said $0: that is known
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path / "gone.db"))
    gone = next(r for r in hc.report(tmp_path, now=T0)["changes"] if r["spend"]["lanes"])
    assert gone["spend"]["usd"] is None  # an unreadable ledger is not $0


@pytest.mark.parametrize("kw, err", [
    ({"spend_since": "2026-11-30"}, "--spend-lane"),
    ({"spend_lanes": ["eval"], "spend_since": "2026-12-02", "spend_until": "2026-12-01"}, "after"),
    ({"spend_lanes": ["eval"], "spend_since": "yesterday"}, "ISO"),
    ({"spend_usd": -1.0}, ">= 0"),
])
def test_a_spend_that_cannot_be_read_is_refused(tmp_path: Path, kw, err) -> None:
    with pytest.raises(hc.HarnessChangeError, match=err):
        _add(tmp_path, **kw)
    assert not (tmp_path / hc.HISTORY_NAME).exists()


@pytest.mark.parametrize("after, spend, want_effect, want_per_unit", [
    ({"value": 1.0, "n": 40, "min_n": 20}, 3.0, 0.29, 10.3448),     # as expected: $3 for +0.29
    ({"value": 1.0, "n": 4, "min_n": 20}, 3.0, 0.29, None),          # insufficient: no price per unit
    ({"value": 0.5, "n": 40, "min_n": 20}, 3.0, -0.21, None),        # contrary: no gain to price
    ({"value": 0.71, "n": 40, "min_n": 20}, 3.0, 0.0, None),         # no change
    ({"value": 1.0, "n": 40, "min_n": 20}, None, 0.29, None),        # spend unknown
])
def test_usd_per_unit_needs_spend_a_gain_and_a_verdict(tmp_path: Path, ledger: Path, after, spend,
                                                     want_effect, want_per_unit) -> None:
    c = _add(tmp_path, spend_usd=spend, expected_effect=0.2, expected_value="rule-to-check leads")
    hc.observe(tmp_path, c["id"], after=after, now=T0 + timedelta(days=1))
    row = _only(tmp_path, T0 + timedelta(days=2))
    assert row["observed_effect"] == pytest.approx(want_effect)
    assert row["usd_per_unit"] == (pytest.approx(want_per_unit) if want_per_unit else None)
    assert row["expected_effect"] == 0.2 and row["expected_value"] == "rule-to-check leads"


def test_a_lower_is_better_metric_prices_the_drop(tmp_path: Path) -> None:
    c = _add(tmp_path, better="down", before={"value": 10, "n": 40, "min_n": 20}, spend_usd=12.0,
             expected_effect=-6)
    hc.observe(tmp_path, c["id"], after={"value": 4, "n": 40, "min_n": 20}, now=T0 + timedelta(days=1))
    row = _only(tmp_path, T0 + timedelta(days=2))
    assert (row["observed_effect"], row["gain"], row["usd_per_unit"]) == (-6, 6, 2.0)


def test_the_cli_reads_spend_and_records_a_later_cost(tmp_path: Path, ledger: Path, monkeypatch, capsys) -> None:
    import cli

    _row(ledger, datetime(2026, 11, 24, 3, tzinfo=UTC), "fixer_eval", 3.71, "pilot")
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr("sys.argv", [
        "ai-audit", "harness-change", "add", "--component", "other", "--change", "fixer eval pilot",
        "--why", "measure whether fixers can be compared", "--metric", "manual:fixer_eval.paired_delta",
        "--better", "up", "--spend-lane", "fixer_eval,eval", "--spend-since", "2026-11-24",
        "--spend-until", "2026-11-25", "--expected-value", "trust: autonomy evidence"])
    cli.main()
    assert "spend $3.71" in capsys.readouterr().out
    [c] = hc.load(tmp_path)
    assert c["spend"]["lanes"] == ["fixer_eval", "eval"] and c["expected_value"] == "trust: autonomy evidence"
    monkeypatch.setattr("sys.argv", ["ai-audit", "harness-change", "spend", c["id"], "--usd", "1.29",
                                     "--note", "judge reruns, not in the ledger"])
    cli.main()
    monkeypatch.setattr("sys.argv", ["ai-audit", "harness-change", "observe", c["id"], "--n", "21", "--min-n", "30"])
    cli.main()
    assert "insufficient" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["ai-audit", "harness-change", "list"])
    cli.main()
    assert "spend $5.00" in capsys.readouterr().out


def test_the_route_gives_spend_against_gain(tmp_path: Path, ledger: Path, monkeypatch) -> None:
    from auditor import audit_api

    c = _add(tmp_path, spend_usd=3.0, expected_effect=0.2)
    hc.observe(tmp_path, c["id"], after={"value": 1.0, "n": 4, "min_n": 20})
    _add(tmp_path, change="unpriced")
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    client = TestClient(audit_api.app)
    body = client.get("/audit/trust/harness-changes.json").json()
    priced, unpriced = body["changes"][1], body["changes"][0]
    assert priced["state"] == "insufficient" and priced["usd_per_unit"] is None and priced["spend"]["usd"] == 3.0
    assert unpriced["spend"]["usd"] is None
    assert body["spend"] == {"usd": 3.0, "changes_priced": 1, "changes_unknown": 1}


def test_a_gain_within_the_margin_has_no_price() -> None:
    change = {"better": "up", "before": {"value": 0.50}}
    last = {"verdict": "as_expected", "after": {"value": 0.54}, "margin": 0.1}
    assert hc.gain_of(change, last, {"usd": 5.0})["usd_per_unit"] is None
    assert hc.gain_of(change, {**last, "margin": 0.01}, {"usd": 5.0})["usd_per_unit"] == pytest.approx(125.0)
