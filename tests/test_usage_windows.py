"""Plan windows: burn rate against the time to reset (#1161)."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import audit_api
from auditor import google_collectors as gc
from auditor import usage_windows as uw
from auditor.provider_usage import UsageStore
from auditor.usage_windows import Reading, record, record_person, report

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
AT = NOW.timestamp()
HOUR = 3600
KEY = ("antigravity", "Gemini Models", "weekly")


@pytest.fixture()
def path(tmp_path: Path) -> Path:
    return tmp_path / uw.HISTORY_NAME


def _read(hours_ago: float, used: float | None, resets_in: float | None = 72, key=KEY, source="collector") -> Reading:
    """A reading taken *hours_ago* before NOW, of a window that resets *resets_in* hours after NOW."""
    return Reading(at=AT - hours_ago * HOUR, provider=key[0], group=key[1], window=key[2], used_pct=used,
                   resets_at=None if resets_in is None else AT + resets_in * HOUR, source=source)


def _row(path: Path, key=KEY) -> dict:
    (row,) = [w for w in report(path, now=NOW)["windows"] if (w["provider"], w["group"], w["window"]) == key]
    return row


def test_a_window_used_slowly_is_spare_with_what_it_was_worked_out_from(path) -> None:
    record([_read(12, 20.0), _read(6, 23.0), _read(0, 26.0)], path=path, now=AT)
    row = _row(path)
    assert row["used_pct"] == 26.0 and row["left_pct"] == 74.0 and row["resets_in_hours"] == 72.0
    # since/until are the first and last reading of the recent span (12 h before NOW, and NOW), not ignored
    assert row["recent"] == {
        "pct_per_hour": 0.5, "readings": 3, "span_hours": 12.0, "since": "2026-12-16T00:00:00Z",
        "until": "2026-12-16T12:00:00Z", "used_from_pct": 20.0, "used_to_pct": 26.0, "period_hours": 24.0,
        "min_readings": 3, "min_span_hours": 6.0, "reason": None}
    assert row["projection"] == {
        "basis": "recent", "hours_to_reset": 72.0, "projected_used_pct": 62.0, "spare_pct": 38.0,
        "use_all_pct_per_hour": round(74 / 72, 4), "runs_out_at": None, "runs_out_hours_before_reset": None,
        # the check: 26% in the window's first 96 h, carried on for 72 more
        "at_so_far_rate": {"projected_used_pct": 45.5, "runs_out_at": None, "verdict": "spare", "agrees": True}}
    assert row["verdict"] == "spare" and row["no_projection"] is None
    assert row["summary"] == ("At the recent rate 38% is left unused at the reset; 1.03% an hour would use it all "
                              "(3 readings over 12.0 h).")
    # the window so far: 26% in the 96 h since it began (the reset minus a week)
    assert row["so_far"]["pct_per_hour"] == round(26 / 96, 4) and row["so_far"]["elapsed_hours"] == 96.0
    assert row["window_left_pct"] == pytest.approx(100 * 72 / 168, abs=0.05)


def test_a_window_used_fast_runs_out_before_the_reset_and_says_when(path) -> None:
    record([_read(12, 40.0), _read(6, 52.0), _read(0, 64.0)], path=path, now=AT)
    row = _row(path)
    assert row["verdict"] == "running_out"
    p = row["projection"]
    assert p["projected_used_pct"] == 208.0 and p["spare_pct"] == 0.0
    assert p["runs_out_at"] == "2026-12-17T06:00:00Z" and p["runs_out_hours_before_reset"] == 54.0  # 36% at 2%/h
    assert row["summary"].startswith("At the recent rate this window runs out 2.2 days before it resets")


def test_a_forecast_says_when_the_rate_over_the_whole_window_gives_another_outcome(path) -> None:
    """A burst after days of little use: the recent rate runs out, the window's own rate leaves most of it."""
    record([_read(12, 20.0), _read(6, 30.0), _read(0, 40.0)], path=path, now=AT)
    row = _row(path)
    assert row["verdict"] == "running_out" and row["projection"]["projected_used_pct"] == 160.0
    assert row["projection"]["at_so_far_rate"] == {
        "projected_used_pct": 70.0, "runs_out_at": None, "verdict": "spare", "agrees": False}


def test_both_rates_running_out_agree_and_each_gives_its_own_time(path) -> None:
    record([_read(12, 40.0), _read(6, 52.0), _read(0, 64.0)], path=path, now=AT)
    p = _row(path)["projection"]
    assert p["at_so_far_rate"] == {  # 64% in 96 h: the other 36% takes 54 h
        "projected_used_pct": 112.0, "runs_out_at": "2026-12-18T18:00:00Z", "verdict": "running_out", "agrees": True}
    assert p["runs_out_at"] == "2026-12-17T06:00:00Z"


def test_between_spare_and_running_out_is_on_track(path) -> None:
    record([_read(12, 70.0), _read(6, 71.0), _read(0, 72.0)], path=path, now=AT)
    row = _row(path)
    assert row["verdict"] == "on_track" and row["projection"]["projected_used_pct"] == 84.0


def test_nothing_is_projected_across_a_reset_between_two_readings(path) -> None:
    """The first two readings are of the window before: its reset time had passed by the third, and the used share
    fell. Only the readings since count, and two are not a rate."""
    record([_read(12, 90.0, resets_in=-8), _read(10, 95.0, resets_in=-8), _read(6, 2.0), _read(0, 5.0)],
           path=path, now=AT)
    row = _row(path)
    assert row["recent"]["readings"] == 2 and row["recent"]["pct_per_hour"] is None
    assert row["projection"] is None and row["verdict"] is None
    assert row["no_projection"] == {"code": "too_few_readings", "text": "2 readings of this window, 3 needed"}
    assert row["used_pct"] == 5.0


def test_a_fall_in_the_used_share_is_a_reset_even_with_the_same_reset_time(path) -> None:
    record([_read(12, 60.0), _read(9, 70.0), _read(6, 1.0), _read(3, 2.0), _read(0, 3.0)], path=path, now=AT)
    row = _row(path)
    assert row["recent"]["readings"] == 3 and row["recent"]["used_from_pct"] == 1.0
    assert row["recent"]["pct_per_hour"] == pytest.approx(2 / 6, abs=1e-4)


def test_a_single_reading_gives_no_rate_and_no_projection(path) -> None:
    record([_read(0, 30.0)], path=path, now=AT)
    row = _row(path)
    assert row["recent"]["pct_per_hour"] is None and row["projection"] is None and row["verdict"] is None
    assert row["no_projection"]["code"] == "too_few_readings"
    assert row["summary"] == ("70% left with 42.9% of the window to go; no projection: 1 reading of this window, "
                              "3 needed.")


def test_readings_minutes_apart_are_not_a_forecast(path) -> None:
    record([_read(0.2, 30.0), _read(0.1, 30.5), _read(0, 31.0)], path=path, now=AT)
    row = _row(path)
    assert row["recent"]["readings"] == 3 and row["recent"]["pct_per_hour"] is None
    assert row["no_projection"]["code"] == "span_too_short" and row["projection"] is None


def test_no_reading_is_unknown_never_zero(path) -> None:
    rep = report(path, now=NOW)
    assert {(w["provider"], w["group"], w["window"]) for w in rep["windows"]} == set(uw.EXPECTED)
    for w in rep["windows"]:
        assert w["used_pct"] is None and w["left_pct"] is None and w["reading"] is None and w["recent"] is None
        assert w["projection"] is None and w["verdict"] is None and w["stale"] is False
        assert w["no_projection"]["code"] == "no_reading" and w["summary"] == "Unknown: no reading yet."


def test_a_share_the_provider_did_not_give_is_unknown_and_breaks_no_rate(path) -> None:
    record([_read(12, 20.0), _read(6, 23.0), _read(3, None), _read(0, 26.0)], path=path, now=AT)
    assert _row(path)["recent"]["pct_per_hour"] == 0.5
    record([_read(0, None)], path=path, now=AT)
    row = _row(path)
    assert row["used_pct"] is None and row["left_pct"] is None and row["no_projection"]["code"] == "not_reported"


def test_a_window_that_reset_since_its_reading_shows_nothing_of_it(path) -> None:
    record([_read(12, 20.0, resets_in=-1), _read(8, 40.0, resets_in=-1), _read(2, 60.0, resets_in=-1)],
           path=path, now=AT)
    row = _row(path)
    assert row["stale"] is True and row["used_pct"] is None and row["left_pct"] is None
    assert row["projection"] is None and row["verdict"] is None and row["recent"] is None
    assert row["no_projection"]["code"] == "reset_since_reading"
    assert row["reading"]["used_pct"] == 60.0  # what was read stays on record, with its time


def test_an_old_reading_is_stale_and_projects_nothing(path) -> None:
    record([_read(14, 20.0), _read(8, 23.0), _read(2, 26.0)], path=path, now=AT)
    row = _row(path)
    assert row["stale"] is True and row["used_pct"] == 26.0 and row["reading"]["age_minutes"] == 120.0
    assert row["projection"] is None and row["verdict"] is None and row["no_projection"]["code"] == "stale"
    # a person's reading is taken by hand, days apart: two hours is not stale for one
    person = ("xai", "Grok plan", "weekly")
    record([_read(2, 26.0, key=person, source="person")], path=path, now=AT)
    assert _row(path, person)["stale"] is False


def test_a_window_not_started_has_no_reset_to_project_to(path) -> None:
    record([_read(12, 0.0, None), _read(6, 0.0, None), _read(0, 0.0, None)], path=path, now=AT)
    row = _row(path)
    assert row["used_pct"] == 0.0 and row["left_pct"] == 100.0  # read as unused: a real 0
    assert row["resets_in_hours"] is None and row["so_far"] is None and row["projection"] is None
    assert row["no_projection"]["code"] == "no_reset_time"


def test_a_spent_window_says_so(path) -> None:
    """At 100% with nothing to project from (one reading) it is spent, not a zero standing in for unknown."""
    record([_read(0, 100.0)], path=path, now=AT)
    row = _row(path)
    assert row["verdict"] == "spent" and row["projection"] is None and row["left_pct"] == 0.0
    assert row["no_projection"]["code"] == "spent"


def test_an_already_exhausted_window_runs_out_at_the_reading_even_when_the_rate_has_stopped(path) -> None:
    """A window already at 100% whose use has stopped is running out as of the reading, not on track with no time.
    One already past 100% must not be dated before that reading."""
    record([_read(12, 100.0), _read(6, 100.0), _read(0, 100.0)], path=path, now=AT)
    row = _row(path)
    assert row["recent"]["pct_per_hour"] == 0.0 and row["no_projection"] is None
    assert row["verdict"] == "running_out"
    assert row["projection"]["runs_out_at"] == "2026-12-16T12:00:00Z"
    assert row["projection"]["runs_out_hours_before_reset"] == 72.0
    assert row["projection"]["projected_used_pct"] == 100.0

    over = ("antigravity", "All Models", "weekly")
    record([_read(12, 100.0, key=over), _read(6, 105.0, key=over), _read(0, 110.0, key=over)], path=path, now=AT)
    row = _row(path, over)
    assert row["verdict"] == "running_out" and row["projection"]["runs_out_at"] == "2026-12-16T12:00:00Z"
    assert row["projection"]["runs_out_hours_before_reset"] == 72.0


def test_a_persons_readings_days_apart_give_a_rate_over_the_whole_window(path) -> None:
    key = ("xai", "Grok plan", "weekly")
    record([_read(72, 10.0, key=key, source="person"), _read(48, 25.0, key=key, source="person"),
            _read(0, 55.0, key=key, source="person")], path=path, now=AT)
    row = _row(path, key)
    assert row["recent"]["readings"] == 3 and row["recent"]["period_hours"] == 168.0
    assert row["recent"]["pct_per_hour"] == 0.625 and row["verdict"] == "running_out"
    # two of them, however far apart, are still not a rate
    other = ("anthropic", "Claude plan", "weekly")
    record([_read(72, 10.0, key=other, source="person"), _read(0, 55.0, key=other, source="person")],
           path=path, now=AT)
    assert _row(path, other)["no_projection"]["code"] == "too_few_readings"


def test_a_monthly_windows_rate_needs_days_of_readings_not_hours(path) -> None:
    """A month's length isn't known, so nothing is placed by it. Its rate still needs a quarter of thirty days."""
    key = ("openai", "OpenAI plan", "monthly")

    def read(hours_ago: float, used: float) -> Reading:
        return _read(hours_ago, used, resets_in=480, key=key, source="person")

    record([read(7, 10.0), read(3, 11.0), read(0, 12.0)], path=path, now=AT)
    row = _row(path, key)
    assert row["recent"]["period_hours"] == 720.0 and row["recent"]["min_span_hours"] == 180.0
    assert row["recent"]["pct_per_hour"] is None and row["projection"] is None and row["verdict"] is None
    assert row["no_projection"]["code"] == "span_too_short"
    assert row["window_hours"] is None and row["so_far"] is None and row["window_left_pct"] is None
    path.unlink()
    record([read(240, 10.0), read(120, 25.0), read(0, 40.0)], path=path, now=AT)
    row = _row(path, key)
    assert row["recent"]["pct_per_hour"] == 0.125 and row["projection"]["projected_used_pct"] == 100.0
    assert row["projection"]["at_so_far_rate"] is None  # no known start, so no second rate to check against


def test_a_persons_reading_is_checked_before_it_is_stored(path) -> None:
    ok = {"path": path, "now": AT}
    r = record_person("xai", "weekly", 41.5, "2026-12-20T09:00:00+10:00", note="  console  ", **ok)
    assert (r.group, r.source, r.note, r.resets_at) == (
        "Grok plan", "person", "console", datetime(2026, 12, 19, 23, 0, tzinfo=UTC).timestamp())
    for bad in (("nobody", "weekly", 10, "2026-12-20T09:00:00Z"), ("xai", "daily", 10, "2026-12-20T09:00:00Z"),
                ("xai", "weekly", 101, "2026-12-20T09:00:00Z"), ("xai", "weekly", -1, "2026-12-20T09:00:00Z"),
                ("xai", "weekly", float("nan"), "2026-12-20T09:00:00Z"), ("xai", "weekly", 10, "next friday"),
                ("xai", "weekly", 10, "2026-12-20T09:00:00"), ("xai", "weekly", 10, "2026-12-16T11:00:00Z"),
                # further away than the window is long: a wrong day, month or year
                ("xai", "weekly", 10, "2026-12-24T12:00:00Z"), ("anthropic", "5h", 10, "2026-12-17T12:00:00Z"),
                ("openai", "monthly", 10, "2027-12-20T09:00:00Z"), ("xai", "weekly", 10, "9999-12-31T23:59:59-05:00")):
        with pytest.raises(ValueError):
            record_person(*bad, **ok)
    assert len(uw.load(path)) == 1
    row = _row(path, ("xai", "Grok plan", "weekly"))
    assert row["used_pct"] == 41.5 and row["reading"]["source"] == "person" and row["reading"]["note"] == "console"


def test_readings_of_windows_long_reset_are_dropped_but_each_windows_newest_stays(path, monkeypatch) -> None:
    monkeypatch.setattr(uw, "PRUNE_BATCH", 2)
    old = [_read(60, 50.0, resets_in=-30), _read(55, 60.0, resets_in=-30), _read(50, 70.0, resets_in=-30)]
    idle = ("antigravity", "Claude and GPT models", "5h")
    record(old + [_read(60, 5.0, resets_in=-40, key=idle)], path=path, now=AT - 50 * HOUR)
    record([_read(0, 3.0)], path=path, now=AT)
    kept = uw.load(path)
    assert [(r.key, r.used_pct) for r in kept] == [(idle, 5.0), (KEY, 3.0)]
    assert _row(path, idle)["no_projection"]["code"] == "reset_since_reading"


def test_a_windows_last_reading_stays_however_old_so_it_never_reads_as_no_reading(path, monkeypatch) -> None:
    """Past KEEP_DAYS it was dropped, and a plan a person had read showed "no reading yet"."""
    monkeypatch.setattr(uw, "PRUNE_BATCH", 1)
    plan, later = ("anthropic", "Claude plan", "weekly"), AT + (uw.KEEP_DAYS + 1) * 24 * HOUR
    record([_read(1, 30.0, resets_in=50, key=plan, source="person"),
            _read(0, 40.0, resets_in=50, key=plan, source="person")], path=path, now=AT)
    record([Reading(later, *KEY, 3.0, later + HOUR)], path=path, now=later)
    assert [(r.key, r.used_pct) for r in uw.load(path)] == [(plan, 40.0), (KEY, 3.0)]  # only the newest of the two
    windows = report(path, now=NOW + timedelta(days=uw.KEEP_DAYS + 1))["windows"]
    (row,) = [w for w in windows if (w["provider"], w["group"], w["window"]) == plan]
    assert row["stale"] and row["reading"]["used_pct"] == 40.0
    assert row["no_projection"]["code"] == "reset_since_reading"


def test_a_line_that_cannot_be_read_is_skipped_not_guessed(path) -> None:
    record([_read(0, 30.0)], path=path, now=AT)
    with path.open("a", encoding="utf-8") as fh:
        fh.write("not json\n" + json.dumps({"at": AT, "provider": "x", "group": "g", "window": "weekly",
                                             "used_pct": "lots", "resets_at": None}) + "\n")
    assert [r.used_pct for r in uw.load(path)] == [30.0]
    # a time no date can show (milliseconds here) is unreadable too: it would break every row, not only its own
    with path.open("a", encoding="utf-8") as fh:
        for bad in ({"at": AT * 1000, "resets_at": None}, {"at": AT, "resets_at": (AT + HOUR) * 1000},
                    {"at": AT, "resets_at": 253402318799.0}):
            fh.write(json.dumps({"provider": "x", "group": "g", "window": "weekly", "used_pct": 5.0} | bad) + "\n")
    assert [r.used_pct for r in uw.load(path)] == [30.0]
    assert _row(path)["used_pct"] == 30.0


@pytest.mark.parametrize("field", ["at", "used_pct", "resets_at"])
def test_an_int_too_large_for_a_float_only_spoils_its_own_line(path, field: str) -> None:
    """A huge JSON integer must be rejected as ValueError, not crash the load with OverflowError."""
    record([_read(0, 30.0)], path=path, now=AT)
    bad = {"at": AT, "provider": "x", "group": "g", "window": "weekly", "used_pct": 5.0, "resets_at": None}
    bad[field] = 10**400
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(bad) + "\n")
    assert [r.used_pct for r in uw.load(path)] == [30.0]
    assert _row(path)["used_pct"] == 30.0


def test_each_antigravity_read_adds_to_the_history(tmp_path, monkeypatch) -> None:
    store = UsageStore(tmp_path / "ledger.db")
    agy = tmp_path / "agy"
    monkeypatch.setenv("AGY_CLI_PATH", str(agy))
    for at, left in ((AT - 600, 0.5), (AT - 300, 0.45), (AT, 0.4)):
        answer = {"status": "SUCCESS", "command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
            {"id": "w", "window": "weekly", "remaining_fraction": left, "reset_time": "2026-12-19T12:00:00Z"},
            {"id": "5h", "window": "5h", "disabled": True, "remaining_fraction": 1}]}]}}}
        agy.write_text(f"#!/bin/sh\ncat <<'EOF'\n{json.dumps(answer)}\nEOF\n", encoding="utf-8")
        agy.chmod(0o755)
        assert gc.sync(["antigravity"], store=store, now=at, force=True)["antigravity"] == {"status": "ok", "detail": ""}
    history = uw.history_path(store.path)
    assert history.parent == store.path.parent
    weekly = [r for r in uw.load(history) if r.window == "weekly"]
    assert [(r.used_pct, r.source) for r in weekly] == [(50.0, "collector"), (55.0, "collector"), (60.0, "collector")]
    assert _row(history, ("antigravity", "Gemini Models", "5h"))["used_pct"] is None  # switched off: not 0% used


def test_two_buckets_of_one_group_with_the_same_window_keep_their_own_history(tmp_path, monkeypatch) -> None:
    """An answer that gives no window: both buckets would be one row, their readings alternating in one history."""
    store = UsageStore(tmp_path / "ledger.db")
    agy = tmp_path / "agy"
    monkeypatch.setenv("AGY_CLI_PATH", str(agy))
    for at, (fast, slow) in ((AT - 12 * HOUR, (0.4, 0.9)), (AT - 6 * HOUR, (0.3, 0.89)), (AT, (0.2, 0.88))):
        answer = {"status": "SUCCESS", "command": {"data": {"groups": [{"name": "All Models", "buckets": [
            {"id": "fast", "remaining_fraction": fast, "reset_time": "2026-12-19T12:00:00Z"},
            {"id": "slow", "remaining_fraction": slow, "reset_time": "2026-12-19T12:00:00Z"}]}]}}}
        agy.write_text(f"#!/bin/sh\ncat <<'EOF'\n{json.dumps(answer)}\nEOF\n", encoding="utf-8")
        agy.chmod(0o755)
        assert gc.sync(["antigravity"], store=store, now=at, force=True)["antigravity"]["status"] == "ok"
    history = uw.history_path(store.path)
    fast_row = _row(history, ("antigravity", "All Models (fast)", ""))
    slow_row = _row(history, ("antigravity", "All Models (slow)", ""))
    assert (fast_row["used_pct"], fast_row["recent"]["readings"], fast_row["recent"]["used_from_pct"]) == (80.0, 3, 60.0)
    assert (slow_row["used_pct"], slow_row["recent"]["readings"], slow_row["recent"]["used_from_pct"]) == (12.0, 3, 10.0)
    assert fast_row["verdict"] == "running_out" and slow_row["verdict"] == "spare"


def test_a_history_that_cannot_be_written_keeps_the_quota_and_says_so(tmp_path, monkeypatch) -> None:
    store = UsageStore(tmp_path / "ledger.db")
    agy = tmp_path / "agy"
    monkeypatch.setenv("AGY_CLI_PATH", str(agy))
    answer = {"status": "SUCCESS", "command": {"data": {"groups": [{"name": "g", "buckets": [
        {"id": "w", "window": "weekly", "remaining_fraction": 0.5, "reset_time": "2026-12-19T12:00:00Z"}]}]}}}
    agy.write_text(f"#!/bin/sh\ncat <<'EOF'\n{json.dumps(answer)}\nEOF\n", encoding="utf-8")
    agy.chmod(0o755)

    def refuse(*_a, **_k):
        raise PermissionError("read-only")

    monkeypatch.setattr(uw, "record", refuse)
    done = gc.sync(["antigravity"], store=store, now=AT)["antigravity"]
    assert done["status"] == "ok" and "history" in done["detail"]
    assert store.quotas("antigravity")[0]["remaining_pct"] == 50.0


def test_the_route_serves_the_report(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path / "ledger.db"))
    body = TestClient(audit_api.app).get("/audit/usage/windows.json").json()
    assert body["rules"]["min_readings"] == uw.MIN_READINGS and len(body["windows"]) == len(uw.EXPECTED)
    assert all(w["used_pct"] is None for w in body["windows"])


def test_the_command_records_a_reading_and_prints_the_windows(tmp_path, monkeypatch, capsys) -> None:
    import cli

    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path / "ledger.db"))
    soon = (datetime.now(UTC) + timedelta(days=1)).isoformat(timespec="seconds")
    monkeypatch.setattr("sys.argv", ["ai-audit", "provider-usage", "reading", "xai", "weekly", "--used-pct", "40",
                                     "--resets-at", soon])
    cli.main()
    assert "xai · Grok plan · weekly: 60% left" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["ai-audit", "provider-usage", "reading", "xai", "weekly", "--used-pct", "40",
                                     "--resets-at", "tomorrow"])
    with pytest.raises(SystemExit, match="reset time"):
        cli.main()
