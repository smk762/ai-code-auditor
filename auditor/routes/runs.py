"""Runs of every pipeline: the list and one run's summary."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from auditor.api_models import answers
from auditor.api_models.runs import RunsList, RunSummary
from auditor.routes import UI_TAG, output_dir

router = APIRouter(tags=[UI_TAG])


@router.get("/audit/runs.json", responses=answers(RunsList))
def get_runs_json(
    pipeline: str = Query(default="", description="ecosystem-audit | repo-audit | …"),
    status: str = Query(default="", description="comma-separated statuses"),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> JSONResponse:
    """Runs of every pipeline (``GET /audit/runs`` lists ecosystem runs only), plus facet counts."""
    from auditor.ui_runs import runs_data

    return JSONResponse(runs_data(pipeline=pipeline, status=status, limit=limit, offset=offset))


@router.get("/audit/runs/{run_id}/summary.json", responses=answers(RunSummary))
def get_run_summary_json(run_id: str, out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Run + per-repo rows + findings by severity and delta vs the previous comparable run."""
    from auditor.ui_runs import run_summary

    out = run_summary(run_id, out_dir)
    if out is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found.")
    return JSONResponse(out)
