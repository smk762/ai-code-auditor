"""Spend forecast (auditor/spend_forecast.py): a day before a scheduled paid run, warn that a cap it draws on won't
cover it. The regression is 2026-12-08's nightly: pack classification was refused mid-run with $1.50 left in the
classes lane against the $2.48 it needed, and the owner found out afterwards."""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from auditor import action_record, limits, spend_forecast, watchdog
from auditor.spend_ledger import SpendLedger

DAY = 86400.0
ROOT = Path(__file__).resolve().parents[1]


def _t(day: int, hour: float = 0.0) -> float:
    """A UTC timestamp in December 2026, mid budget month (Dec 1 to Jan 1), whatever the host's zone."""
    return datetime(2026, 12, day, tzinfo=UTC).timestamp() + hour * 3600


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat(timespec="seconds")


NOW = _t(8, 11.5)  # 30 h before the 2026-12-09 17:30 UTC batch review
BATCH_NEXT = _t(9, 17.5)


@pytest.fixture
def lim(tmp_path: Path, monkeypatch):
    """A limits file of the test's own, so every cap and threshold comes from limits.yaml, not this host's."""
    def write(lanes: dict | None = None, **spend: object) -> None:
        body = {"spend": {"total_usd": 1000, "providers": {"gemini_usd": 30, "xai_usd": 30, "openai_usd": 10},
                          "lanes": {"classes_usd": 5, "audit_batch_usd": 200, "wiki_usd": 150, **(lanes or {})},
                          "pack_loop_night_usd": {"anthropic": 10, "xai": 1, "gemini": 1, "openai": None},
                          "warn_hours_before": 36, "warn_margin_pct": 0, **spend}}
        p = tmp_path / "limits.yaml"
        p.write_text(json.dumps(body), encoding="utf-8")  # JSON is YAML
        monkeypatch.setattr(limits, "SHARED", p)
        limits._cache = None

    write()
    yield write
    limits._cache = None


def _ledger(tmp_path: Path, rows: list[tuple[float, str, str, float]], name: str = "spend.db") -> Path:
    """The real schema, (ts, lane, model, usd) rows in the default profile."""
    path = tmp_path / name
    SpendLedger(path)
    conn = sqlite3.connect(path)
    conn.executemany("INSERT INTO spend (ts, lane, model, input_tokens, output_tokens, cost_usd, profile) "
                     "VALUES (?, ?, ?, 1, 1, ?, '')", rows)
    conn.commit()
    conn.close()
    return path


def _unit(name: str, *, next_run: float | None = None, schedule: str = "", runs: list[tuple[float, float]] = (),
          started_by: str = "", median_s: float | None = None) -> dict:
    return {"unit": name, "enabled": True, "schedule": schedule, "started_by": started_by,
            "next_run": _iso(next_run) if next_run else "", "median_s": median_s,
            "runs": [{"started_at": _iso(a), "ended_at": _iso(b), "result": "success"} for a, b in runs]}


def _snapshot(*units: dict, at: float = NOW) -> dict:
    return {"generated_at": _iso(at - 600), "units": list(units)}


def _batch(runs: list[tuple[float, float]], next_run: float = BATCH_NEXT) -> dict:
    return _unit("ai-audit-batch-review", next_run=next_run, schedule="*-*-* 01:30:00", runs=runs)


def _warns(checks: list[watchdog.Check]) -> dict[str, watchdog.Check]:
    return {c.name: c for c in checks if c.status == "warn"}


# ── the regression ───────────────────────────────────────────────────────────

def test_last_nights_classes_shortfall_warns_the_day_before_once_per_run(tmp_path: Path, lim) -> None:
    run = (_t(5, 17.5), _t(5, 19))
    db = _ledger(tmp_path, [(_t(5, 18), "classes", "claude-sonnet-5-5", 2.48),
                            (_t(5, 18.2), "audit_batch", "claude-opus-5-5", 6.0),
                            (_t(6, 18), "classes", "claude-sonnet-5-5", 1.02)])  # $3.50 of $5: $1.50 left
    snap = _snapshot(_batch([run, (_t(6, 17.5), _t(6, 19))]))
    checks = watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=db, snapshot=snap)
    w = _warns(checks)
    assert list(w) == ["forecast:ai-audit-batch-review:spend.lanes.classes_usd"]
    c = w["forecast:ai-audit-batch-review:spend.lanes.classes_usd"]
    assert "pack classification (classes lane) in the nightly batch review" in c.detail
    assert "2026-12-09 17:30 UTC" in c.detail and "in 30h" in c.detail  # a day ahead, with UTC and local time
    assert "~$2.48, the most of its last 2 run(s): $2.48 on 2026-12-05" in c.detail  # the estimate and its basis
    assert "has $1.50 left, $0.98 short" in c.detail
    assert f"Raise spend.lanes.classes_usd in {limits.spend_file()} to at least $6.00" in c.next_step
    assert c.alert_key == _iso(BATCH_NEXT)
    # A notice: sent once for this run, not every hour, and again for the next night's run if still short.
    sent: list[dict] = []
    assert watchdog.alert(checks, tmp_path, notify=sent.append, now=NOW)["notices"] == list(w)
    later = watchdog.check_forecast(output_dir=tmp_path, now=NOW + 3600, ledger_path=db, snapshot=snap)
    assert watchdog.alert(later, tmp_path, notify=sent.append, now=NOW + 3600)["notices"] == []
    nxt = _snapshot(_batch([run], next_run=BATCH_NEXT + DAY), at=NOW + DAY)
    again = watchdog.check_forecast(output_dir=tmp_path, now=NOW + DAY, ledger_path=db, snapshot=nxt)
    assert watchdog.alert(again, tmp_path, notify=sent.append, now=NOW + DAY)["notices"] == list(w)
    assert len(sent) == 2 and "NOTE forecast:ai-audit-batch-review" in sent[0]["summary"]
    lim(lanes={"classes_usd": 15})  # the open PR's raise: the warning goes away
    assert not _warns(watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=db, snapshot=snap))


# ── the caps ─────────────────────────────────────────────────────────────────

def test_a_near_limit_lane_warns_and_two_runs_that_only_fit_alone_warn_at_the_second(tmp_path: Path, lim) -> None:
    lim(lanes={"audit_batch_usd": 20})
    db = _ledger(tmp_path, [(_t(5, 18), "audit_batch", "claude-opus-5-5", 8.0),
                            (_t(2, 18), "audit_batch", "claude-opus-5-5", 4.0)])  # $12 of $20: $8 left
    snap = _snapshot(_batch([(_t(5, 17.5), _t(5, 19))], next_run=_t(8, 17.5)))  # due 6 h and 30 h from now
    f = spend_forecast.forecast(tmp_path, now=NOW, ledger_path=db, snapshot=snap)
    first, second = [r for r in f["runs"] if r["unit"] == "ai-audit-batch-review"][:2]
    assert first["warn"] and not first["hits"]  # $8 needed, $8 left
    assert second["warn"] and [h["key"] for h in second["hits"]] == ["spend.lanes.audit_batch_usd"]
    c = _warns(watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=db, snapshot=snap))
    assert "after $8.00 for the runs due before it" in c["forecast:ai-audit-batch-review:spend.lanes.audit_batch_usd"].detail


def test_a_near_limit_provider_total_warns_naming_the_key_and_the_burning_lanes(tmp_path: Path, lim) -> None:
    lim(total_usd=100, warn_margin_pct=25)
    db = _ledger(tmp_path, [(_t(3, 1), "wiki", "claude-sonnet-5-5", 60.0),
                            (_t(5, 18), "audit_batch", "claude-opus-5-5", 8.0),
                            (_t(1, 1), "audit", "claude-haiku-5-5", 27.0)])  # $95 of $100, none in the last 7 days
    snap = _snapshot(_batch([(_t(5, 17.5), _t(5, 19))]))
    c = _warns(watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=db, snapshot=snap))
    total = c["forecast:ai-audit-batch-review:spend.total_usd"]
    assert "needs $10.00" in total.detail and "Anthropic (Claude)'s monthly total (spend.total_usd) has $5.00 left, $5.00 short" in total.detail
    assert "Console workspace limit" in total.next_step and "wiki $60.00" in total.next_step
    assert "forecast:ai-audit-batch-review:spend.lanes.audit_batch_usd" not in c  # its own lane has room


def test_top_lanes_filters_non_positive_and_sorts_by_spend_before_slicing() -> None:
    f = {
        "month_by_lane": {
            "zero": 0.0,
            "neg": -5.0,
            "small": 1.5,
            "big": 42.0,
            "mid": 12.25,
            "largest": 99.0,
            "none": None,
        }
    }
    assert spend_forecast._top_lanes(f) == "largest $99.00, big $42.00, mid $12.25"
    assert spend_forecast._top_lanes({"month_by_lane": {"a": 0.0, "b": -1.0}}) == ""
    assert spend_forecast._top_lanes({}) == ""


def test_recorded_credit_short_of_a_run_warns(tmp_path: Path, lim) -> None:
    db = _ledger(tmp_path, [(_t(5, 18), "audit_batch", "claude-opus-5-5", 8.0)])
    SpendLedger(db).record_credit("anthropic", 3.0, ts=_t(7))
    snap = _snapshot(_batch([(_t(5, 17.5), _t(5, 19))]))
    c = _warns(watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=db, snapshot=snap))
    assert "ai-audit credit set anthropic" in c["forecast:ai-audit-batch-review:credit:anthropic"].next_step


# ── Claude running out before morning ────────────────────────────────────────

@pytest.fixture
def utc(monkeypatch):
    """The morning is a local time, so the host's zone must not decide these."""
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


EVENING = _t(8, 18)  # the next morning is 2026-12-09 08:00
NIGHT = _t(9, 0.75)


def _night(tmp_path: Path, rows: list, credit: float | None, *, at: float = EVENING, now: float = EVENING) -> dict:
    db = _ledger(tmp_path, rows)
    if credit is not None:
        SpendLedger(db).record_credit("anthropic", credit, ts=at)
    snap = _snapshot(_batch([(_t(5, 0.75), _t(5, 3))], next_run=NIGHT), at=now)
    return {"output_dir": tmp_path, "now": now, "ledger_path": db, "snapshot": snap}


BATCH_8 = (_t(5, 1), "audit_batch", "claude-opus-5-5", 8.0)


def test_claude_credit_that_wont_last_to_morning_is_one_notice(tmp_path: Path, lim, utc) -> None:
    kw = _night(tmp_path, [BATCH_8], 5.0)
    checks = watchdog.check_forecast(**kw)
    c = _warns(checks)["forecast:morning:credit:anthropic"]
    assert "Claude stops before morning" in c.detail and "in the nightly batch review" in c.detail
    assert "2026-12-09 00:45 UTC" in c.detail and "$5.00 is left and $8.00 is due by 08:00 on 2026-12-09" in c.detail
    assert "ai-audit credit set anthropic" in c.next_step
    sent: list[dict] = []
    assert c.name in watchdog.alert(checks, tmp_path, notify=sent.append, now=EVENING)["notices"]
    later = watchdog.check_forecast(**{**kw, "now": EVENING + 3600})
    assert watchdog.alert(later, tmp_path, notify=sent.append, now=EVENING + 3600)["notices"] == []
    SpendLedger(kw["ledger_path"]).record_credit("anthropic", 50.0, ts=EVENING + 60)  # topped up
    assert not _warns(watchdog.check_forecast(**{**kw, "now": EVENING + 3600}))


def test_unscheduled_spend_counts_toward_the_morning_at_its_median_day(tmp_path: Path, lim, utc) -> None:
    audits = [(EVENING - (i + 0.5) * DAY, "audit", "claude-opus-5-5", 12.0) for i in range(7)]
    # $8 for the review and $7 for 14 of a $12 day's 24 hours: neither alone is past $10
    c = _warns(watchdog.check_forecast(**_night(tmp_path, [BATCH_8, *audits], 10.0)))
    assert "$15.00 is due" in c["forecast:morning:credit:anthropic"].detail
    assert "unscheduled work $7.00" in c["forecast:morning:credit:anthropic"].detail
    # out before the first run: the time is worked out from the rate ($3 at $0.50 an hour)
    (tmp_path / "early").mkdir()
    c = _warns(watchdog.check_forecast(**_night(tmp_path / "early", [BATCH_8, *audits], 3.0)))
    assert "runs out around Wed 2026-12-09 00:00 UTC" in c["forecast:morning:credit:anthropic"].detail
    # one day's large eval is not every day's
    (tmp_path / "eval").mkdir()
    burst = [(EVENING - DAY / 2, "eval", "claude-opus-5-5", 300.0)]
    c = _warns(watchdog.check_forecast(**_night(tmp_path / "eval", [BATCH_8, *burst], 10.0)))
    assert "forecast:morning:credit:anthropic" not in c


def test_claudes_monthly_total_running_out_before_morning_warns_unless_the_month_turns(
        tmp_path: Path, lim, utc) -> None:
    lim(total_usd=12)
    w = _warns(watchdog.check_forecast(**_night(tmp_path, [BATCH_8], 100.0)))
    assert "to at least $16.00" in w["forecast:morning:spend.total_usd"].next_step
    assert "forecast:morning:credit:anthropic" not in w
    last = _t(31, 18)  # the run is on Jan 1, the next budget month's
    (tmp_path / "turn").mkdir()
    kw = _night(tmp_path / "turn", [(_t(30, 1), "audit_batch", "claude-opus-5-5", 8.0)], 100.0, at=last, now=last)
    kw["snapshot"] = _snapshot(_batch([(_t(30, 0.75), _t(30, 3))], next_run=last + 6.75 * 3600), at=last)
    assert not _warns(watchdog.check_forecast(**kw))


def test_no_recent_credit_reading_is_a_weekly_notice(tmp_path: Path, lim, utc) -> None:
    kw = _night(tmp_path, [BATCH_8], None)
    c = _warns(watchdog.check_forecast(**kw))
    assert list(c) == ["forecast:reading:anthropic"] and "no Anthropic credit balance" in c[
        "forecast:reading:anthropic"].detail
    assert c["forecast:reading:anthropic"].alert_key == "2026-W50"
    SpendLedger(kw["ledger_path"]).record_credit("anthropic", 100.0, ts=EVENING - 8 * DAY)
    assert "8 days ago" in _warns(watchdog.check_forecast(**kw))["forecast:reading:anthropic"].detail
    SpendLedger(kw["ledger_path"]).record_credit("anthropic", 100.0, ts=EVENING - DAY)
    assert not _warns(watchdog.check_forecast(**kw))


def test_the_reading_notice_is_sent_once_a_week_through_the_nights_runs(tmp_path: Path, lim, utc) -> None:
    kw = _night(tmp_path, [BATCH_8], None)
    sent: list[dict] = []
    for h in range(18, 18 + 48):  # hourly from Tuesday evening; the batch review runs 00:45 to 03:00
        now = _t(8, h)
        clock = now % DAY / 3600
        started = now - (clock - 0.75) * 3600
        past = [{"started_at": _iso(_t(5, 0.75)), "ended_at": _iso(_t(5, 3)), "result": "success"}]
        unit = _batch([], next_run=started if clock < 0.75 else started + DAY)
        if 0.75 <= clock < 3:  # systemd gives no next run while the service runs
            unit["next_run"] = ""
            past.insert(0, {"started_at": _iso(started), "ended_at": "", "result": "running"})
        checks = watchdog.check_forecast(**{**kw, "now": now, "snapshot": _snapshot({**unit, "runs": past}, at=now)})
        watchdog.alert(checks, tmp_path, notify=sent.append, now=now)
    assert len(sent) == 1


def test_a_night_under_way_still_counts_what_it_has_left_to_spend(tmp_path: Path, lim, utc) -> None:
    now = _t(9, 2)  # the batch review started at 00:45, so its timer's next run is tomorrow's
    db = _ledger(tmp_path, [BATCH_8, (_t(5, 4), "pack_loop", "claude-opus-5-5", 9.0),
                            (_t(9, 1.5), "audit_batch", "claude-opus-5-5", 6.0)])
    SpendLedger(db).record_credit("anthropic", 16.0, ts=EVENING)  # $10 left; $2 of the review and the loop's $9 to go
    batch = {**_batch([(_t(5, 0.75), _t(5, 3))], next_run=NIGHT + DAY), "median_s": 8100}
    batch["runs"].insert(0, {"started_at": _iso(NIGHT), "ended_at": "", "result": "running"})
    loop = _unit("ai-audit-pack-loop", started_by="ai-audit-batch-review", runs=[(_t(5, 3), _t(5, 6))])

    def warns() -> dict[str, watchdog.Check]:
        return _warns(watchdog.check_forecast(output_dir=tmp_path, now=now, ledger_path=db,
                                              snapshot=_snapshot(batch, loop, at=now)))

    c = warns()["forecast:morning:credit:anthropic"]
    assert "$10.00 is left and $11.00 is due by 08:00 on 2026-12-09" in c.detail
    assert "nightly batch review $2.00, nightly pack loop $9.00" in c.detail and "in the nightly pack loop" in c.detail
    # the loop has been and gone (the review's tail runs beside it): its cost isn't counted again
    loop["runs"].insert(0, {"started_at": _iso(_t(9, 1)), "ended_at": _iso(_t(9, 1.9)), "result": "success"})
    assert "forecast:morning:credit:anthropic" not in warns()


def test_a_sessions_hold_coming_and_going_never_resends_the_mornings_notice(tmp_path: Path, lim, utc) -> None:
    lim(total_usd=17)  # $8 of it spent: $9 left for the review's $8, and $6 while a session holds $3
    kw = _night(tmp_path, [BATCH_8], 100.0)
    sent: list[str] = []
    for i in range(6):
        now = EVENING + i * 3600
        conn = sqlite3.connect(kw["ledger_path"])
        conn.execute("DELETE FROM reservation")
        if i % 2 == 0:
            conn.execute("INSERT INTO reservation (key, lane, provider, usd, expires_at, profile) "
                         "VALUES ('k', 'pr_scanner', 'anthropic', 3.0, ?, '')", (now + 1800,))
        conn.commit()
        conn.close()
        checks = watchdog.check_forecast(**{**kw, "now": now})
        sent += [n for n in watchdog.alert(checks, tmp_path, notify=lambda _: None, now=now)["notices"]
                 if n.startswith("forecast:morning:")]
    assert sent == []
    lim(total_usd=15)  # $7 left for $8, hold or no hold
    assert "$7.00 is left" in _warns(watchdog.check_forecast(**kw))["forecast:morning:spend.total_usd"].detail


def test_another_profiles_runs_count_toward_the_morning(tmp_path: Path, lim, utc) -> None:
    kw = _night(tmp_path, [BATCH_8], 10.0)
    conn = sqlite3.connect(kw["ledger_path"])
    conn.executemany("INSERT INTO spend (ts, lane, model, input_tokens, output_tokens, cost_usd, profile) "
                     "VALUES (?, 'audit_batch', 'claude-opus-5-5', 1, 1, 12.0, 'other')",
                     [(EVENING - (i + 0.5) * DAY,) for i in range(7)])
    conn.commit()
    conn.close()
    c = _warns(watchdog.check_forecast(**kw))
    assert "unscheduled work $7.00" in c["forecast:morning:credit:anthropic"].detail


# ── what is and isn't forecast ───────────────────────────────────────────────

def test_a_job_with_no_history_says_so_and_never_guesses(tmp_path: Path, lim) -> None:
    db = _ledger(tmp_path, [(_t(3), "classes", "claude-sonnet-5-5", 1.0)])
    snap = _snapshot(_batch([]))
    f = spend_forecast.forecast(tmp_path, now=NOW, ledger_path=db, snapshot=snap)
    (run,) = [r for r in f["runs"] if r["warn"]]
    assert run["no_history"] == ["audit_batch", "classes"] and not run["hits"]
    assert all(s["expected_usd"] is None and s["basis"].startswith("no history") for s in run["stages"])
    assert not _warns(watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=db, snapshot=snap))
    # ...but a lane already spent is refused at once, history or not.
    lim(lanes={"classes_usd": 1})
    w = _warns(watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=db, snapshot=snap))
    c = w["forecast:ai-audit-batch-review:spend.lanes.classes_usd"]
    assert "is spent" in c.detail and "no history to size it" in c.detail


def test_a_run_beyond_the_warning_window_does_not_warn(tmp_path: Path, lim) -> None:
    db = _ledger(tmp_path, [(_t(5, 18), "classes", "claude-sonnet-5-5", 2.48),
                            (_t(6, 18), "classes", "claude-sonnet-5-5", 1.02)])
    snap = _snapshot(_batch([(_t(5, 17.5), _t(5, 19))], next_run=NOW + 40 * 3600))
    checks = watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=db, snapshot=snap)
    assert not _warns(checks)
    assert [c.status for c in checks] == ["ok"] and "later in the week would not be" in checks[0].detail
    lim(warn_hours_before=48)  # the window comes from limits.yaml
    assert _warns(watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=db, snapshot=snap))


def test_a_run_after_the_reset_sees_a_fresh_month(tmp_path: Path, lim) -> None:
    db = _ledger(tmp_path, [(_t(5, 18), "classes", "claude-sonnet-5-5", 4.9)])
    snap = _snapshot(_batch([(_t(5, 17.5), _t(5, 19))], next_run=_t(31, 17.5)))
    f = spend_forecast.forecast(tmp_path, now=_t(31, 12), ledger_path=db, snapshot=snap, horizon_days=2)
    assert [r["hits"] for r in f["runs"]][-1] == []  # Jan 1's run: a new budget month


def test_the_pack_loop_follows_its_starter_and_never_counts_past_its_night_budget(tmp_path: Path, lim) -> None:
    db = _ledger(tmp_path, [(_t(6, 20), "pack_loop", "claude-opus-5-5", 14.0)])
    snap = _snapshot(_batch([(_t(5, 17.5), _t(5, 19))]),
                     _unit("ai-audit-pack-loop", started_by="ai-audit-batch-review", runs=[(_t(6, 19), _t(6, 23))]))
    snap["units"][0]["median_s"] = 3600
    f = spend_forecast.forecast(tmp_path, now=NOW, ledger_path=db, snapshot=snap)
    loop = [r for r in f["runs"] if r["unit"] == "ai-audit-pack-loop"]
    assert loop[0]["at"] == _iso(BATCH_NEXT + 3600) and loop[0]["timer_at"] == _iso(BATCH_NEXT)
    assert loop[0]["stages"][0]["expected_usd"] == 10.0 and "pack_loop_night_usd" in loop[0]["stages"][0]["basis"]
    lim(pack_loop_night_usd=dict.fromkeys(("anthropic", "xai", "gemini", "openai"), None))  # none: the loop doesn't run
    f = spend_forecast.forecast(tmp_path, now=NOW, ledger_path=db, snapshot=snap)
    assert not [r for r in f["runs"] if r["unit"] == "ai-audit-pack-loop"]


def test_per_provider_night_budgets_cap_each_providers_share(tmp_path: Path, lim) -> None:
    """spend.pack_loop_night_usd is one budget per provider (#573): each provider's share is capped at its own."""
    db = _ledger(tmp_path, [(_t(6, 20), "pack_loop", "claude-opus-5-5", 14.0),
                            (_t(6, 21), "pack_loop", "xai/grok-4.7", 9.0)])
    snap = _snapshot(_batch([(_t(5, 17.5), _t(5, 19))]),
                     _unit("ai-audit-pack-loop", started_by="ai-audit-batch-review", runs=[(_t(6, 19), _t(6, 23))]))
    lim(pack_loop_night_usd={"anthropic": 10, "xai": 5, "gemini": 5, "openai": None})
    f = spend_forecast.forecast(tmp_path, now=NOW, ledger_path=db, snapshot=snap)
    loop = next(r for r in f["runs"] if r["unit"] == "ai-audit-pack-loop")
    assert loop["stages"][0]["expected_usd"] == 15.0  # $10 Claude + $5 xAI, not the $23 the night spent
    lim(pack_loop_night_usd=dict.fromkeys(("anthropic", "xai", "gemini", "openai"), None))
    f = spend_forecast.forecast(tmp_path, now=NOW, ledger_path=db, snapshot=snap)
    assert not [r for r in f["runs"] if r["unit"] == "ai-audit-pack-loop"]


def test_claudes_budget_below_high_is_forecast_on_top_of_its_night_budget(tmp_path: Path, lim) -> None:
    db = _ledger(tmp_path, [(_t(6, 20), "pack_loop", "claude-opus-5-5", 14.0)])
    snap = _snapshot(_batch([(_t(5, 17.5), _t(5, 19))]),
                     _unit("ai-audit-pack-loop", started_by="ai-audit-batch-review", runs=[(_t(6, 19), _t(6, 23))]),
                     _unit("ai-audit-pack-loop-day", next_run=_t(9, 7), schedule="*-*-* 15:00", runs=[(_t(6, 19), _t(6, 23))]))
    night = {"anthropic": 10, "xai": 5, "gemini": 5, "openai": None}
    for loop, below, want in ((night, 5, 15.0), (night, None, 10.0), ({**night, "anthropic": None}, 5, 0.0)):
        lim(pack_loop_night_usd=loop, pack_loop_below_high_night_usd=below)
        f = spend_forecast.forecast(tmp_path, now=NOW, ledger_path=db, snapshot=snap)
        stage = next(r for r in f["runs"] if r["unit"] == "ai-audit-pack-loop")["stages"][0]
        assert stage["expected_usd"] == want
        assert ("pack_loop_below_high_night_usd" in stage["basis"]) == (want == 15.0)
        day = next(r for r in f["runs"] if r["unit"] == "ai-audit-pack-loop-day")["stages"][0]
        assert "below_high" not in day["basis"]  # the day run has none of it


def test_a_provider_whose_night_budget_is_none_is_forecast_at_zero(tmp_path: Path, lim) -> None:
    """None (or a provider left out, which reads as None) means that provider runs no pack-loop session tonight
    (limits.pack_loop_night_usd), so its past spend is not forecast; an explicit 0 is the same."""
    db = _ledger(tmp_path, [(_t(6, 20), "pack_loop", "claude-opus-5-5", 14.0),
                            (_t(6, 21), "pack_loop", "xai/grok-4.7", 9.0)])
    snap = _snapshot(_batch([(_t(5, 17.5), _t(5, 19))]),
                     _unit("ai-audit-pack-loop", started_by="ai-audit-batch-review", runs=[(_t(6, 19), _t(6, 23))]))
    for xai in ({"xai": None}, {"xai": 0}, {}):
        lim(pack_loop_night_usd={"anthropic": 10, **xai, "gemini": 5, "openai": None})
        f = spend_forecast.forecast(tmp_path, now=NOW, ledger_path=db, snapshot=snap)
        loop = next(r for r in f["runs"] if r["unit"] == "ai-audit-pack-loop")
        assert loop["stages"][0]["expected_usd"] == 10.0, xai
    lim(pack_loop_night_usd={"anthropic": 10, "xai": 25, "gemini": 5, "openai": None})
    f = spend_forecast.forecast(tmp_path, now=NOW, ledger_path=db, snapshot=snap)
    loop = next(r for r in f["runs"] if r["unit"] == "ai-audit-pack-loop")
    assert loop["stages"][0]["expected_usd"] == 19.0  # a budget over the history leaves it whole


def test_the_heaviest_run_is_picked_after_the_night_budgets_cut_each(lim) -> None:
    """After a budget is lowered, the run that spent most can cost less under it than another run."""
    lim(pack_loop_night_usd={"anthropic": 10, "xai": 2, "gemini": 5, "openai": None})
    job = next(j for j in spend_forecast.JOBS if j.unit == "ai-audit-pack-loop-day")
    old, late = (_t(1), _t(1, 3)), (_t(2), _t(2, 3))
    unit = _unit(job.unit, runs=[old, late])
    rows = [(old[0] + 60, "pack_loop", "grok-4.7", 12.0, ""), (late[0] + 60, "pack_loop", "claude-opus-5-5", 5.0, "")]
    est = spend_forecast.estimates(job, unit, rows)["pack_loop"]
    assert (est.usd, est.by_account) == (5.0, {"anthropic": 5.0})
    assert "$5.00" in est.basis and "capped" not in est.basis  # the run named is the one that costs it


def test_an_account_the_night_budgets_do_not_name_is_left_uncapped(tmp_path: Path, lim) -> None:
    """spend.pack_loop_night_usd names no cloud platform; such an account's pack-loop spend (vertex, bedrock) is
    bounded by no night budget, so it is forecast whole, never capped to $0 for a key the config can't have."""
    db = _ledger(tmp_path, [(_t(6, 20), "pack_loop", "claude-opus-5-5", 14.0),
                            (_t(6, 21), "pack_loop", "vertex_ai/some-model", 3.0),
                            (_t(6, 22), "pack_loop", "openrouter/z-ai/glm-5.3", 7.0)])
    snap = _snapshot(_batch([(_t(5, 17.5), _t(5, 19))]),
                     _unit("ai-audit-pack-loop", started_by="ai-audit-batch-review", runs=[(_t(6, 19), _t(6, 23))]))
    lim(pack_loop_night_usd={"anthropic": 10, "openrouter": 5})
    f = spend_forecast.forecast(tmp_path, now=NOW, ledger_path=db, snapshot=snap)
    loop = next(r for r in f["runs"] if r["unit"] == "ai-audit-pack-loop")
    assert loop["stages"][0]["expected_usd"] == 18.0  # $10 Claude and $5 OpenRouter (capped) + $3 Vertex (no night budget)


def test_only_each_jobs_own_past_cost_counts_never_the_accounts_burn(tmp_path: Path, lim) -> None:
    """The owner: the 7-day burn is inflated by one early large wiki run, so it must not move a warning."""
    lim(total_usd=200)
    db = _ledger(tmp_path, [(_t(5, 18), "audit_batch", "claude-opus-5-5", 8.0),
                            (_t(7, 3), "eval", "claude-opus-5-5", 150.0)])  # $158 spent, $42 left; a big week
    snap = _snapshot(_batch([(_t(5, 17.5), _t(5, 19))]))
    assert not _warns(watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=db, snapshot=snap))


def test_a_disabled_or_paused_started_unit_forecasts_nothing() -> None:
    timer = _unit("timer", next_run=NOW + 3600, schedule="*-*-* 01:30:00", median_s=10)
    units = {"timer": timer}
    started = {"started_by": "timer", "enabled": False, "median_s": 0}
    paused = {"started_by": "timer", "paused": True}
    assert spend_forecast.occurrences(started, units, NOW, DAY) == []
    assert spend_forecast.occurrences(paused, units, NOW, DAY) == []
    assert spend_forecast.occurrences(timer, units, NOW, DAY)  # the starter itself still runs


def test_a_started_by_cycle_returns_no_runs() -> None:
    units = {"a": {"started_by": "b"}, "b": {"started_by": "a", "median_s": 1}}
    try:
        got = spend_forecast.occurrences(units["a"], units, NOW, DAY)
    except RecursionError:
        pytest.fail("a started_by cycle recursed without a bound")
    assert got == []
    assert spend_forecast.occurrences({"started_by": "me"}, {"me": {"started_by": "me"}}, NOW, DAY) == []


def test_a_ledger_file_without_a_spend_table_is_no_ledger_not_a_crash(tmp_path: Path, lim) -> None:
    """A SQLite file with no spend table (freshly created, or only reservation/credit_reading) is not a ledger.
    The watchdog forecast must degrade to 'no spend ledger' instead of aborting on SELECT FROM spend."""
    empty = tmp_path / "empty.sqlite"
    sqlite3.connect(empty).close()
    partial = tmp_path / "partial.sqlite"
    conn = sqlite3.connect(partial)
    conn.execute("CREATE TABLE reservation (lane TEXT, provider TEXT, profile TEXT, usd REAL, expires_at REAL)")
    conn.execute("CREATE TABLE credit_reading (provider TEXT, ts REAL, usd REAL)")
    conn.commit()
    conn.close()
    for db in (empty, partial):
        assert spend_forecast.read_ledger(db, NOW, NOW - DAY) is None
        w = _warns(watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=db,
                                           snapshot=_snapshot(_batch([]))))
        assert "no spend ledger" in w["forecast:inputs"].detail


def test_a_null_profile_is_blank_not_the_word_none(tmp_path: Path) -> None:
    db = tmp_path / "spend.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE spend (ts REAL, lane TEXT, model TEXT, cost_usd REAL, profile TEXT, note TEXT)")
    conn.execute("INSERT INTO spend VALUES (?, 'audit', 'claude', 1.5, NULL, NULL)", (NOW - 10,))
    conn.commit()
    conn.close()
    led = spend_forecast.read_ledger(db, NOW, NOW - DAY)
    assert led is not None and led.rows[0][4] == "" and led.month_rows[0][4] == ""
    assert "None" not in led.rows[0]


def test_daily_and_weekly_calendars_repeat_and_others_run_once() -> None:
    assert spend_forecast.period_s("*-*-* 01:30:00") == DAY
    assert spend_forecast.period_s("Sun *-*-* 04:30:00") == 7 * DAY
    assert spend_forecast.period_s("*-*-* *:00:00") is None and spend_forecast.period_s("") is None
    u = _unit("x", next_run=NOW + 3600, schedule="*-*-* 01:30:00")
    assert [a for a, _ in spend_forecast.occurrences(u, {}, NOW, 3 * DAY)] == [NOW + 3600 + i * DAY for i in range(3)]
    assert spend_forecast.occurrences(u | {"enabled": False}, {}, NOW, 3 * DAY) == []


def test_missing_or_stale_inputs_are_a_notice_not_a_silence(tmp_path: Path, lim) -> None:
    db = _ledger(tmp_path, [])
    w = _warns(watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=db))  # no timers.json in the output dir
    assert "no timers snapshot" in w["forecast:inputs"].detail
    w = _warns(watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=db, snapshot=_snapshot(at=NOW - DAY)))
    assert "out of date" in w["forecast:inputs"].detail


# ── the lane map ─────────────────────────────────────────────────────────────

def test_every_ledger_lane_is_a_jobs_or_listed_unscheduled() -> None:
    """Every lane the code charges (action_record.LANE_TYPES, itself held to the code's LANE constants and the
    caps) is a scheduled job's stage or listed unscheduled with why; never both."""
    sched = spend_forecast.scheduled_lanes()
    assert set(action_record.LANE_TYPES) == set(sched) | set(spend_forecast.UNSCHEDULED)
    assert not set(sched) & set(spend_forecast.UNSCHEDULED)
    assert set(sched) <= set(limits.LANE_DEFAULTS) and set(sched) <= set(spend_forecast.ON_SHORT)
    for job in spend_forecast.JOBS:
        assert (ROOT / "contrib/systemd/user" / f"{job.unit}.service").is_file(), job.unit


def test_a_lane_the_ledger_charged_that_no_job_names_is_a_notice(tmp_path: Path, lim) -> None:
    db = _ledger(tmp_path, [(NOW - DAY, "brand_new", "claude-haiku-5-5", 0.1)])
    w = _warns(watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=db, snapshot=_snapshot(_batch([]))))
    assert w["forecast:unmapped:brand_new"].alert_key == "unmapped"


def _forecast_ok(checks: list[watchdog.Check]) -> list[watchdog.Check]:
    return [c for c in checks if c.name == "forecast" and c.status == "ok"]


def test_forecast_ok_is_withheld_when_inputs_or_lanes_already_warned(tmp_path: Path, lim) -> None:
    """The summary ok must not sit beside warnings that the inputs are broken or a lane was never forecast."""
    db = _ledger(tmp_path, [])
    missing = watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=db)  # no timers snapshot
    assert any(c.name == "forecast:inputs" and c.status == "warn" for c in missing)
    assert _forecast_ok(missing) == []
    stale = watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=db,
                                    snapshot=_snapshot(_batch([]), at=NOW - DAY))
    assert any(c.name == "forecast:inputs" and c.status == "warn" for c in stale)
    assert _forecast_ok(stale) == []
    unmapped_db = _ledger(tmp_path, [(NOW - DAY, "brand_new", "claude-haiku-5-5", 0.1)], name="unmapped.db")
    unmapped = watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=unmapped_db,
                                       snapshot=_snapshot(_batch([])))
    assert any(c.name == "forecast:unmapped:brand_new" and c.status == "warn" for c in unmapped)
    assert _forecast_ok(unmapped) == []
    clean = watchdog.check_forecast(output_dir=tmp_path, now=NOW, ledger_path=db, snapshot=_snapshot(_batch([])))
    assert _forecast_ok(clean) and "within" in _forecast_ok(clean)[0].detail and "its caps" in _forecast_ok(clean)[0].detail


def test_the_watchdog_runs_it_and_the_route_serves_it(tmp_path: Path, lim, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from auditor import audit_api

    assert "forecast" in watchdog.CHECKS and watchdog.RUNNERS["forecast"] is watchdog.check_forecast
    db = _ledger(tmp_path, [(_t(5, 18), "classes", "claude-sonnet-5-5", 4.0)])
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(db))
    (tmp_path / "timers.json").write_text(json.dumps(_snapshot(_batch([(_t(5, 17.5), _t(5, 19))]),
                                                               at=datetime.now(UTC).timestamp())))
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    body = TestClient(audit_api.app).get("/audit/usage/forecast.json").json()
    assert body["problems"] == [] and "caps" in body and body["warn_hours_before"] == 36
