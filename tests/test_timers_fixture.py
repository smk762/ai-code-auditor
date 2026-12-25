"""The timers snapshot the UI reads (GET /audit/timers.json) must not report a median outside its own runs.

web/e2e/mock.ts serves web/fixtures/ops/timers.json as that body. median_s is shown as the usual runtime
(web/src/app/ui/timers/TimersPage.tsx, web/src/app/ui/live/live.ts) and is not recomputed there, so a value
below the shortest run is what the page displays.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

FIXTURE = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "ops" / "timers.json"
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _durations(unit: dict) -> list[int]:
    """duration_s values that populate runs[], in order."""
    return [r["duration_s"] for r in unit["runs"] if r.get("duration_s") is not None]


def _success_durations(unit: dict) -> list[int]:
    """The samples auditor.timers.median_s uses: successful runs that finished."""
    return sorted(r["duration_s"] for r in unit["runs"]
                  if r.get("duration_s") is not None and r.get("result") == "success")


def test_merge_poll_median_s_is_within_its_own_run_durations(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-e5601a3c47: median_s 41 was below every merge-poll duration_s (48..202)."""
    from fastapi.testclient import TestClient

    from auditor import audit_api

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    (tmp_path / "timers.json").write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    snap = TestClient(audit_api.app).get("/audit/timers.json").json()
    assert snap["units"], "fixture did not come back from GET /audit/timers.json"

    for unit in snap["units"]:
        samples = _durations(unit)
        if not samples or unit["median_s"] is None:
            continue
        lo, hi = min(samples), max(samples)
        assert lo <= unit["median_s"] <= hi, (unit["unit"], unit["median_s"], lo, hi)

    unit = next(u for u in snap["units"] if u["unit"] == "ai-audit-merge-poll")
    samples = _success_durations(unit)
    assert samples == list(range(48, 203, 7)) and len(samples) == 23
    median = samples[len(samples) // 2]
    assert median == 125
    assert unit["median_s"] == median
    # the served body is the fixture, not a recomputation: the file itself has to be right
    on_disk = next(u for u in json.loads(FIXTURE.read_text(encoding="utf-8"))["units"]
                   if u["unit"] == "ai-audit-merge-poll")
    assert on_disk["median_s"] == median


def test_a_disabled_job_has_no_runs_and_no_last_start(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-c91244a3a9: ai-audit-wiki-refresh was enabled false / health paused with runs on a
    Thursday and a Friday, against a 'Mon *-*-* 04:30' schedule, and a last_start on the Friday.

    ``auditor/timers.py`` collect() builds ``enabled`` from the timer's UnitFileState and ``last_start``/``runs``
    from the service's own last start and the journal: a timer that is off runs nothing, so the snapshot cannot
    carry runs or a last start for it. The dashboard (web/src/app/ui/timers/TimersPage.tsx) prints the pause
    reason beside those runs, so the fixture would show a paused job that is also actively running.
    """
    from fastapi.testclient import TestClient

    from auditor import audit_api

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    (tmp_path / "timers.json").write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    snap = TestClient(audit_api.app).get("/audit/timers.json").json()  # through the route that serves it
    wiki = next(u for u in snap["units"] if u["unit"] == "ai-audit-wiki-refresh")
    assert wiki["paused"] and wiki["health"] == "paused"

    for unit in snap["units"]:
        if unit["enabled"] or not unit["paused"]:
            continue  # only a job switched off on purpose: its timer fires nothing
        where = unit["unit"]
        assert unit["runs"] == [], f"{where} is paused and off, yet lists runs"
        assert (unit["last_start"], unit["last_exit"], unit["last_trigger"]) == ("", "", ""), where
        assert unit["next_run"] == "" and unit["median_s"] is None, where
        assert set(unit["counts"].values()) == {0}, where

    # and the runs that remain belong to the schedule they claim: a weekday-pinned timer only fires on that day
    for unit in snap["units"]:
        day = unit["schedule"].split()[0] if unit["schedule"].split()[:1] else ""
        if day not in WEEKDAYS:
            continue
        hour = unit["schedule"].split()[-1]
        for run in unit["runs"]:
            started = datetime.fromisoformat(run["started_at"])
            assert WEEKDAYS[started.weekday()] == day, (unit["unit"], run["started_at"], unit["schedule"])
            assert started.strftime("%H:%M") == hour, (unit["unit"], run["started_at"], unit["schedule"])
        if unit["last_start"]:
            started = datetime.fromisoformat(unit["last_start"])
            assert WEEKDAYS[started.weekday()] == day, (unit["unit"], unit["last_start"], unit["schedule"])
