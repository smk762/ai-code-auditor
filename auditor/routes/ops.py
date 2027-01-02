"""Operations: the night summary, the pack loop's session errors, the host's timers, and the standing agents."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, PlainTextResponse

from auditor.api_models import answers
from auditor.api_models.ops import (
    Alerts,
    Night,
    NightClassCoverage,
    ProviderErrors,
    StandingAgents,
    StandingHandoff,
    Timers,
)
from auditor.public_errors import public_error
from auditor.routes import UI_TAG, output_dir, person

logger = logging.getLogger(__name__)

router = APIRouter(tags=[UI_TAG])


@router.get("/audit/night.json", responses=answers(Night))
def get_night_json(run: str = Query(default="", description="rest session id; default: newest"),
                   out_dir: str = Depends(output_dir)) -> JSONResponse:
    """One rest session in detail (missions, problems, decisions, spend) plus recent sessions."""
    from auditor.ui_night import night_data

    out = night_data(out_dir, run)
    if out is None:
        raise HTTPException(status_code=404, detail=f"Rest session {run!r} not found.")
    return JSONResponse(out)


@router.get("/audit/night/provider-errors.json", responses=answers(ProviderErrors))
def get_night_provider_errors(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """The errors the pack loop's sessions ended in over the last 30 days, grouped per provider by their masked text,
    with first and last seen (``auditor/provider_errors.py``). Reads the loop's own log; writes nothing."""
    from auditor.provider_errors import provider_errors

    return JSONResponse(provider_errors(out_dir))


@router.get("/audit/night/class-coverage.json", responses=answers(NightClassCoverage))
def get_night_class_coverage(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Per-class guard coverage, open baseline size, weekly new findings, and shared-helper adoption
    (``auditor/class_night.py``, #771). Read-only, no auth."""
    from auditor.class_night import class_coverage_report

    return JSONResponse(class_coverage_report(out_dir))


@router.get("/audit/timers.json", responses=answers(Timers))
def get_timers(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """The host's timers and jobs as ``ai-audit timers`` last wrote them (``auditor/timers.py``). Read-only, no auth."""
    from auditor.timers import REPORT_NAME

    try:
        return JSONResponse(json.loads((Path(out_dir) / REPORT_NAME).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        raise HTTPException(status_code=404, detail="no timers snapshot yet (ai-audit timers writes it)") from None


@router.get("/audit/alerts.json", responses=answers(Alerts))
def get_alerts(out_dir: str = Depends(output_dir), detail: bool = Depends(person)) -> JSONResponse:
    """Services, jobs and checks the hourly watchdog last found down or failing, worst first, each with what it affects
    and the next step (``auditor/alerts.py``). Read-only, no auth; the agent box's failing check is named in full only
    to a person's credential."""
    from auditor.alerts import open_alerts

    try:
        return JSONResponse(open_alerts(out_dir, detail=detail), headers={"Cache-Control": "no-store"})
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # no auth here: the exception's text (paths, report keys) stays in the log
        logger.exception("the watchdog's report can't be read")
        raise HTTPException(status_code=500, detail="the watchdog's report can't be read") from exc


@router.get("/audit/standing-agents.json", responses=answers(StandingAgents))
def get_standing_agents(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Every recurring agent job, where it stands and its recorded runs (``auditor/standing_agents.py``). Read-only,
    no auth."""
    from auditor import standing_agents

    try:
        return JSONResponse({"agents": standing_agents.overview(out_dir)})
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=public_error(exc)) from exc


@router.get("/audit/standing-agents/{agent_id}/handoff", responses=answers(StandingHandoff))
def get_standing_agent_handoff(
    agent_id: str,
    format: Literal["json", "text"] = Query(default="json"),  # query-parameter name
    out_dir: str = Depends(output_dir),
):
    """One run's instructions for a recurring agent job: what its schedule fetches, and what the timers page copies a
    line fetching. Read-only, no auth; a stopped or ended job's say not to run.

    The fetch URL is on ``publish.agent_api_base``, never on the request's Host: this route has no auth, and that
    header is the caller's."""
    from auditor import standing_agents
    from conductor.publish import agent_api_base

    try:
        res = standing_agents.handoff(agent_id, out_dir, agent_api_base())
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc.args[0])) from exc
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=public_error(exc)) from exc
    if format == "text":
        return PlainTextResponse(res["prompt"])
    return JSONResponse(res)
