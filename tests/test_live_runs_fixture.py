"""The live runs fixture's duration_ms must be each run's started_at to finished_at span."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

# Body of GET /audit/runs.json?status=failed,success&limit=50 (web/fixtures/live/index.json).
# web/e2e/mock.ts serves this file unchanged, and the UI shows duration_ms as stored.
FIXTURE = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "live" / "runs-recent.json"


def _elapsed_ms(started_at: str, finished_at: str) -> int:
    # Same formula as auditor.persistence.record_run_finish.
    started = datetime.fromisoformat(started_at)
    finished = datetime.fromisoformat(finished_at)
    return int((finished - started).total_seconds() * 1000)


def test_runs_recent_duration_ms_matches_timestamps() -> None:
    body = json.loads(FIXTURE.read_text(encoding="utf-8"))
    mismatches = []
    for run in body["runs"]:
        started, finished = run.get("started_at"), run.get("finished_at")
        if not started or not finished:
            continue
        expected = _elapsed_ms(started, finished)
        if run.get("duration_ms") != expected:
            mismatches.append((run["run_id"], run.get("duration_ms"), expected))
    assert not mismatches, mismatches


def test_failed_runs_have_failure_details() -> None:
    body = json.loads(FIXTURE.read_text(encoding="utf-8"))
    failed = [run for run in body["runs"] if run["status"] == "failed"]

    assert failed
    for run in failed:
        assert run["errors"]
        assert "failed" in run["stage_status"].values()
