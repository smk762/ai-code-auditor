"""The timers snapshot the UI reads (GET /audit/timers.json) must not report a median outside its own runs.

web/e2e/mock.ts serves web/fixtures/ops/timers.json as that body. median_s is shown as the usual runtime
(web/src/app/ui/timers/TimersPage.tsx, web/src/app/ui/live/live.ts) and is not recomputed there, so a value
below the shortest run is what the page displays.
"""
from __future__ import annotations

import json
from pathlib import Path

FIXTURE = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "ops" / "timers.json"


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
        expected = _success_durations(unit)
        assert expected, (unit["unit"], "no successful samples")
        assert unit["median_s"] == expected[len(expected) // 2], (unit["unit"], unit["median_s"], expected)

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
