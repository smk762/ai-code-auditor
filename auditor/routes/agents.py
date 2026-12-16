"""Usage per agent. The token list and its writes stay in ``audit_api``, beside the auth they need."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from auditor.api_models import answers
from auditor.api_models.agents import AgentUsage
from auditor.routes import UI_TAG, output_dir

router = APIRouter(tags=[UI_TAG])


@router.get("/audit/agents/usage.json", responses=answers(AgentUsage))
def get_agent_usage_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """The per-agent table (``auditor/agent_usage.py``) for this budget month and the last 7 days, with each
    column's source and caveats, as stored by the nightly run, the pack loop or ``POST /audit/actions/refresh``
    (its ``generated_at`` says when): building it is seconds of CPU, never done in this process. A live one:
    ``ai-audit agents usage --json``."""
    from auditor import usage_store

    rep = usage_store.load_usage(out_dir)
    if rep is None:
        raise HTTPException(status_code=404, detail="No stored agent usage yet: it is written by the nightly run and "
                                                    "the pack loop, or POST /audit/actions/refresh.")
    return JSONResponse(rep)
