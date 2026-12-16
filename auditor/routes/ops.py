"""Operations: the night summary, the pack loop's session errors, and the host's timers."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from auditor.api_models import answers
from auditor.api_models.ops import Night, ProviderErrors, Timers
from auditor.routes import UI_TAG, output_dir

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


@router.get("/audit/timers.json", responses=answers(Timers))
def get_timers(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """The host's timers and jobs as ``ai-audit timers`` last wrote them (``auditor/timers.py``). Read-only, no auth."""
    from auditor.timers import REPORT_NAME

    try:
        return JSONResponse(json.loads((Path(out_dir) / REPORT_NAME).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        raise HTTPException(status_code=404, detail="no timers snapshot yet (ai-audit timers writes it)") from None
