"""The usage page's figures, added up from SQL's 15-minute buckets, equal the row-by-row sum (``usage_oracle``)."""
from __future__ import annotations

import random
import sqlite3
import time
import zoneinfo
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from auditor import spend_ledger, usage_dashboard
from auditor.spend_ledger import SpendLedger, cost_usd, get_ledger
from tests.usage_oracle import usage_by_rows

RANGES = ("month", "7d", "14d", "30d", "90d")
# Money is shown rounded to $0.0001. Adding the same amounts in another order moves a sum by about 1e-12, which can
# tip that rounding by one step and no further. Everything that isn't a float must be equal.
TOLERANCE = 1e-4 + 1e-9

MODELS = ("claude-opus-5-5", "claude-haiku-5-5", "xai/grok-4.7", "gemini/gemini-3.8-flash", "openrouter/some/model",
          "vertex_ai/claude-opus-5-5", "ollama/qwen3", "claude-nobody-priced-9", "manual")
LANES = ("audit", "audit_batch", "pack_loop", "eval")
NOTES = ("", "argus-cortex", "baseline:sweep", "security:t1", "wiki", *(f"repo-{i}" for i in range(12)))

# (zone, now there): a half-hour and a quarter-hour offset, clocks going back in the range (by an hour, and by half an
# hour), and a budget month that started today.
CLOCKS = [
    ("UTC", datetime(2026, 12, 25, 14, 10)),
    ("UTC", datetime(2026, 12, 1, 9, 5)),
    ("Asia/Kolkata", datetime(2026, 12, 25, 14, 10)),
    ("Asia/Kathmandu", datetime(2026, 12, 25, 0, 20)),
    ("America/New_York", datetime(2026, 11, 5, 23, 50)),
    ("Australia/Lord_Howe", datetime(2027, 4, 9, 12, 0)),
]


def differences(got: Any, want: Any, at: str = "") -> list[str]:
    """Every place *got* isn't *want*: keys and their order, list order, types and values; floats to TOLERANCE."""
    if isinstance(want, dict) and isinstance(got, dict):
        if list(got) != list(want):
            return [f"{at}: keys {list(got)} != {list(want)}"]
        return [d for k in want for d in differences(got[k], want[k], f"{at}.{k}")]
    if isinstance(want, list) and isinstance(got, list):
        if len(got) != len(want):
            return [f"{at}: {len(got)} entries, not {len(want)}"]
        return [d for i, w in enumerate(want) for d in differences(got[i], w, f"{at}[{i}]")]
    if isinstance(want, float) and isinstance(got, float):
        return [] if abs(got - want) <= TOLERANCE else [f"{at}: {got} != {want}"]
    return [] if type(got) is type(want) and got == want else [f"{at}: {got!r} != {want!r}"]


@pytest.fixture(params=CLOCKS, ids=lambda c: f"{c[0]}-{c[1]:%m-%d}")
def now(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[datetime]:
    zone, at = request.param

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at

    class Day(date):
        @classmethod
        def today(cls):
            return at.date()

    with monkeypatch.context() as m:
        m.setenv("TZ", zone)
        time.tzset()
        m.setattr(usage_dashboard, "datetime", Clock)
        m.setattr(spend_ledger, "date", Day)
        yield at
    time.tzset()


def _seed(now: datetime) -> int:
    """A ledger of three profiles' rows over 100 days, thick around every boundary the page draws; returns its size."""
    rng = random.Random(7)
    today = datetime(now.year, now.month, now.day)
    month = today.replace(day=1)
    stamps = [now.timestamp() - rng.random() * 100 * 86400 for _ in range(1500)]
    # busy buckets, as a batch harvest writes them: many calls of one kind within minutes
    stamps += [now.timestamp() - rng.randrange(20) * 86400 - rng.random() * 300 for _ in range(1500)]
    for midnight in (today, today - timedelta(days=1), today - timedelta(days=6), today - timedelta(days=13),
                     today - timedelta(days=29), today - timedelta(days=89), month, month - timedelta(days=1)):
        t = midnight.timestamp()
        stamps += [t + d for d in (-1800, -900, -899.5, -60, -1, -1e-6, 0, 1e-6, 1, 60, 899.5, 900, 1800, 3600)
                   for _ in range(6)]
    rows = []
    for t in stamps:
        if t > now.timestamp():
            continue
        lane, model = rng.choice(LANES), rng.choice(MODELS)
        note, batch = rng.choice(NOTES) if rng.random() < 0.5 else "argus-cortex", rng.random() < 0.3
        tin, tout = rng.randrange(200_000), rng.randrange(20_000)
        usd = rng.random() * 3 if model == "manual" else cost_usd(model, tin, tout, batch=batch)
        rows.append((t, lane, model, tin, tout, int(batch), usd, note or rng.choice([None, ""]),
                     rng.choice(["", "", "client", "other"])))
    # each model's latest bucket holds three calls, so "last used" isn't also its first
    rows += [(now.timestamp() - ago, "pack_loop", model, 1000, 100, 0, 0.01, "security:t1", "")
             for ago in (240, 120, 0) for model in MODELS]
    with sqlite3.connect(get_ledger().path) as conn:
        conn.executemany("INSERT INTO spend (ts, lane, model, input_tokens, output_tokens, batch, cost_usd, note, "
                         "profile) VALUES (?,?,?,?,?,?,?,?,?)", rows)
    conn.close()
    # readings of the prepaid balance: one at the very time of some rows (spend counts from after it), one an hour ago
    get_ledger().record_credit("anthropic", 900, ts=(today - timedelta(days=6)).timestamp())
    get_ledger().record_credit("gemini", 40, ts=now.timestamp() - 3600)
    return len(rows)


@pytest.mark.parametrize("scope", ["", "client"])
def test_the_whole_usage_document_equals_the_row_by_row_one(now, scope, monkeypatch, set_limits) -> None:
    set_limits({"spend.total_usd": 500, "spend.lanes.audit_usd": 20, "spend.reset_day": 1})
    _seed(now)
    monkeypatch.setattr(SpendLedger, "scope", staticmethod(lambda: scope))
    for key in RANGES:
        want = usage_by_rows(key, now)
        assert want["range_totals"]["calls"] and want["month"]["other_profiles"]  # the seed reaches them
        assert {a["id"] for a in want["accounts"] if a["credit"]} == {"anthropic", "gemini"}
        assert differences(usage_dashboard.usage_data(key), want, key) == []


def test_a_bucket_is_many_calls_and_none_is_lost(now) -> None:
    n = _seed(now)
    buckets = get_ledger().usage_buckets(0)
    assert sum(b[8] for b in buckets) == n > len(buckets)
    for first, *_mid, last, _profile in buckets:
        a, b = datetime.fromtimestamp(first), datetime.fromtimestamp(last)
        assert (a.date(), a.hour) == (b.date(), b.hour)


def test_the_page_does_not_read_the_ledger_row_by_row(monkeypatch) -> None:
    """A month is over 100,000 rows. Dating each took seconds, and beside a busy thread each fetch waits its turn."""
    get_ledger().record("audit", "claude-haiku-5-5", 1_000_000, 0, note="forge")
    get_ledger().record_credit("anthropic", 50)

    def refuse(*_a: Any, **_k: Any) -> None:
        raise AssertionError("usage_data read single rows: sum them in SQL")

    monkeypatch.setattr(SpendLedger, "rows_since", refuse)
    monkeypatch.setattr(SpendLedger, "all_rows_since", refuse)
    assert usage_dashboard.usage_data("month")["range_totals"]["calls"] == 1


def test_every_time_zone_is_whole_quarter_hours_from_utc() -> None:
    """What lets a 15-minute bucket be dated by its first call. A zone that breaks it needs a finer bucket."""
    zones = zoneinfo.available_timezones()
    assert zones
    days = [datetime(y, m, 15, tzinfo=UTC) for y in range(2026, 2032) for m in range(1, 13)]
    odd = {z for z in zones for d in days
           if (off := d.astimezone(zoneinfo.ZoneInfo(z)).utcoffset()) is None or off % timedelta(minutes=15)}
    assert odd == set()
