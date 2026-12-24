"""Findings: a run's list, the trend over runs, one finding, and what the scan dropped."""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.responses import JSONResponse

from auditor.api_models import answers
from auditor.api_models.findings import (
    DroppedFindings,
    FindingDetail,
    FindingsList,
    FindingsTrends,
    WontfixFindings,
)
from auditor.routes import UI_TAG, output_dir

router = APIRouter(tags=[UI_TAG])


@router.get("/audit/findings/list.json", responses=answers(FindingsList))
def get_findings_list_json(
    run_id: str = Query(default="", description="default: newest finished run with findings stored"),
    repo: str = Query(default=""),
    severity: str = Query(default="", description="comma-separated, e.g. CRITICAL,HIGH"),
    source: str = Query(default=""),
    type: str = Query(default=""),
    q: str = Query(default="", description="substring of title or file path"),
    change: Literal["all", "new", "fixed"] = Query(default="all"),
    pack_status: str = Query(default="", description="comma-separated pack statuses; 'none' = no pack"),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    out_dir: str = Depends(output_dir),
) -> JSONResponse:
    """One page of a run's findings, filtered, with the run's severity × repo matrix and the ids of the open packs
    to hand over. ``/audit/findings.json`` is the same with the runs in full and every point of the history."""
    from auditor.ui_findings import findings_list

    out = findings_list(run_id, repo=repo, severity=severity, source=source, type=type, q=q, change=change,
                        pack_status=pack_status, limit=limit, offset=offset, output_dir=out_dir)
    if out is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found.")
    return JSONResponse(out)


@router.get("/audit/findings/trends.json", responses=answers(FindingsTrends))
def get_findings_trends_json(
    run_id: str = Query(default="", description="the last run shown; default: the newest with findings stored"),
    out_dir: str = Depends(output_dir),
) -> JSONResponse:
    """Findings per repo and severity after each of the last runs, and the pack work on the last one's findings."""
    from auditor.ui_findings import findings_trends

    out = findings_trends(run_id, output_dir=out_dir)
    if out is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found.")
    return JSONResponse(out)


@router.get("/audit/findings/wontfix.json", responses=answers(WontfixFindings))
def get_findings_wontfix_json(
    run_id: str = Query(default="", description="default: the newest finished run with findings stored"),
    out_dir: str = Depends(output_dir),
) -> JSONResponse:
    """The wontfix findings counted after a run (each repo at its latest audit, as in the trends), and why each is."""
    from auditor.ui_findings import findings_wontfix

    out = findings_wontfix(run_id, output_dir=out_dir)
    if out is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found.")
    return JSONResponse(out)


@router.get("/audit/findings/{finding_id}/detail.json", responses=answers(FindingDetail))
def get_finding_json(finding_id: Annotated[int, Path(ge=1, le=2**31 - 1)], out_dir: str = Depends(output_dir)) -> JSONResponse:
    """One stored finding: its run, pack and wiki pages, and the same finding in the run before and the newest one."""
    from auditor.ui_findings import finding_detail

    out = finding_detail(finding_id, out_dir)
    if out is None:
        raise HTTPException(status_code=404, detail=f"Finding {finding_id} not found: its run may have been removed.")
    return JSONResponse(out)


@router.get("/audit/dropped-findings.json", responses=answers(DroppedFindings))
def get_dropped_findings_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Candidate findings the newest nightly scan dropped, per repo, stage and reason, with a few examples
    each (#166). Reads the file the run wrote; never a findings row."""
    from auditor import dropped_findings

    rep = dropped_findings.latest(out_dir)
    if rep is None:
        raise HTTPException(status_code=404, detail="no dropped-findings record yet; the nightly scan writes one")
    return JSONResponse(rep)
