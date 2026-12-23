"""The failed-runs fixture must explain each failure, and its counts must match the documented filter semantics.

Body of GET /audit/runs.json?status=failed (web/fixtures/runs/index.json). web/e2e/mock.ts serves this file
unchanged, and the runs page treats status, stage_status and errors as recorded.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

# Same mapping the e2e mock uses: the request, then the file that answers it.
INDEX = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "runs" / "index.json"
REQUEST = "/audit/runs.json?status=failed"


def _failed_runs_body() -> dict:
    index = json.loads(INDEX.read_text(encoding="utf-8"))
    name = next(file for file, path in index.items() if path == REQUEST)
    return json.loads((INDEX.parent / name).read_text(encoding="utf-8"))


def _error_text(error: object) -> str:
    return error if isinstance(error, str) else json.dumps(error)


def _elapsed_ms(started_at: str, finished_at: str) -> int:
    # Same formula as auditor.persistence.record_run_finish.
    started = datetime.fromisoformat(started_at)
    finished = datetime.fromisoformat(finished_at)
    return int((finished - started).total_seconds() * 1000)


def test_failed_runs_record_a_failing_stage_and_a_matching_error() -> None:
    problems = []
    for run in _failed_runs_body()["runs"]:
        assert run["status"] == "failed", run["run_id"]
        failed_stages = [name for name, status in (run.get("stage_status") or {}).items() if status == "failed"]
        errors = [_error_text(error) for error in (run.get("errors") or [])]
        if not failed_stages:
            problems.append((run["run_id"], "no stage_status is failed"))
        if not errors:
            problems.append((run["run_id"], "errors is empty"))
        elif failed_stages and not any(stage in text for stage in failed_stages for text in errors):
            problems.append((run["run_id"], "no error names the failing stage"))
    assert not problems, problems


def test_failed_runs_counts_are_filtered_total_and_unfiltered_facets() -> None:
    """``total`` counts the runs that match the filters; ``statuses`` and ``pipelines`` count every run.

    Documented on ``auditor.ui_runs.runs_data``. This page is filtered to status=failed, so total is the
    listed page (and statuses['failed']), while the two facets still sum to the same unfiltered run count.
    """
    body = _failed_runs_body()
    assert body["filters"]["status"] == "failed"
    assert body["filters"]["pipeline"] == ""
    assert body["total"] == len(body["runs"])
    assert body["statuses"]["failed"] == body["total"]
    unfiltered = sum(body["statuses"].values())
    assert sum(body["pipelines"].values()) == unfiltered
    assert unfiltered > body["total"]


def test_failed_runs_duration_ms_matches_wall_clock_and_stage_timings() -> None:
    """duration_ms is finished_at minus started_at, and is not shorter than the stage timings.

    The e2e mock serves this body unchanged, and the runs page shows duration_ms as stored
    (it does not recompute it from the timestamps). A finished run's wall clock cannot be
    shorter than the sum of its stage timings.
    """
    mismatches = []
    for run in _failed_runs_body()["runs"]:
        started, finished = run.get("started_at"), run.get("finished_at")
        if not started or not finished:
            continue
        expected = _elapsed_ms(started, finished)
        stages = sum(int(v) for v in (run.get("stage_timings_ms") or {}).values())
        duration = run.get("duration_ms")
        if duration != expected or not isinstance(duration, int) or duration < stages:
            mismatches.append((run["run_id"], duration, expected, stages))
    assert not mismatches, mismatches
