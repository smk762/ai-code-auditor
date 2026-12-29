from datetime import datetime, timezone, timedelta
import os
import time
from auditor import pr_scanner

def test_day_start_recomputes_offset_across_dst(monkeypatch) -> None:
    old_tz = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        # March 8, 2026 is DST transition in America/New_York (spring forward).
        # At 3:30 AM, local time has offset -04:00 (EDT), but midnight (0:00) had offset -05:00 (EST).
        dt = datetime(2026, 3, 8, 3, 30)
        started = pr_scanner.day_start(dt)
    finally:
        if old_tz is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", old_tz)
        time.tzset()

    # Midnight of that day should be 2026-03-08 00:00:00-05:00
    assert started.hour == 0
    assert started.minute == 0
    assert started.tzinfo is not None
    assert started == datetime(2026, 3, 8, 0, 0, tzinfo=timezone(timedelta(hours=-5)))
