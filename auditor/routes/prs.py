"""PRs an agent registered opening (#1022): the list the pull requests page shows, and the instruction it copies.

The write is ``POST /audit/prs/opened`` in ``audit_api``: it needs the agent's own token.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from auditor.api_models import answers
from auditor.api_models.prs import OpenedHandoff, OpenedPrs
from auditor.routes import UI_TAG, output_dir

router = APIRouter(tags=[UI_TAG])


@router.get("/audit/prs/opened.json", responses=answers(OpenedPrs))
def get_opened_prs(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """PRs an agent registered opening, newest first. Read-only, no auth: the record names the agent, never a token."""
    from auditor.opened_prs import listing

    return JSONResponse(listing(out_dir))


@router.get("/audit/prs/opened/handoff", responses=answers(OpenedHandoff))
def get_opened_handoff(
    request: Request,
    repo: str = Query(..., min_length=1, max_length=200),
    pr: int = Query(..., ge=1, le=100_000_000),
    format: Literal["json", "text"] = Query(default="json"),  # query-parameter name
):
    """The instruction for registering one PR: what the pull requests page copies, and what an agent fetches.

    Read-only, no auth. The POST it describes takes the agent's own token."""
    from auditor.opened_prs import handoff
    from conductor.publish import public_base_url

    base = public_base_url() or str(request.base_url).rstrip("/")
    try:
        res = handoff(base, repo, pr)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if format == "text":
        return PlainTextResponse(res["prompt"])
    return JSONResponse(res)
