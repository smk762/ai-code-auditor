"""The failed-runs fixture must explain each failure, and its counts must match the documented filter semantics.

Body of GET /audit/runs.json?status=failed (web/fixtures/runs/index.json). web/e2e/mock.ts serves this file
unchanged, and the runs page treats status, stage_status and errors as recorded.
"""
from __future__ import annotations

import json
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
