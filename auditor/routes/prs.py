"""PRs an agent registered opening (#1022): the list the pull requests page shows, and the instruction it copies; and
what became of the sessions sent to blocked agent PRs (``auditor/pr_fixes.py``).

The write is ``POST /audit/prs/opened`` in ``audit_api``: it needs the agent's own token. So does
``POST /audit/prs/reviewed``, whose records (who reviewed or corrected a PR, #713) are listed here.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, PlainTextResponse

from auditor.api_models import answers
from auditor.api_models.prs import Approvals, CleanupStatus, FixOutcome, OpenedHandoff, OpenedPrs, PrAuditHandoff, PrAuditTrial, PrFixes, ReviewRecords
from auditor.routes import UI_TAG, output_dir

router = APIRouter(tags=[UI_TAG])


@router.get("/audit/prs/opened.json", responses=answers(OpenedPrs))
def get_opened_prs(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """PRs an agent registered opening, newest first. Read-only, no auth: the record names the agent, never a token."""
    from auditor.opened_prs import listing

    return JSONResponse(listing(out_dir))


@router.get("/audit/prs/reviews.json", responses=answers(ReviewRecords))
def get_review_records(
    repo: str = Query(default="", max_length=200, description="omit: every repo"),
    pr: int = Query(default=0, ge=0, le=100_000_000, description="0: every PR"),
    limit: int = Query(default=200, ge=1, le=200),
    out_dir: str = Depends(output_dir),
) -> JSONResponse:
    """Who reviewed or corrected a PR, newest first: the reviewing agent, the level, the commit it read, the commit
    holding its fixes, and the agent that opened the PR. Counts only, never a finding's words. Read-only, no auth,
    no forge call. Information only: nothing decides by it."""
    from auditor.review_records import listing

    return JSONResponse(listing(out_dir, repo=repo, pr=pr, limit=limit))


@router.get("/audit/prs/reviewed/handoff", responses=answers(OpenedHandoff))
def get_reviewed_handoff(
    repo: str = Query(..., min_length=1, max_length=200),
    pr: int = Query(..., ge=1, le=100_000_000),
    format: Literal["json", "text"] = Query(default="json"),  # query-parameter name
):
    """The instruction for recording a review of one PR: what a page copies, and what an agent fetches.

    Read-only, no auth. The POST it describes takes the reviewing agent's own token."""
    from auditor.review_records import handoff
    from conductor.publish import agent_api_base

    try:
        res = handoff(agent_api_base(), repo, pr)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if format == "text":
        return PlainTextResponse(res["prompt"])
    return JSONResponse(res)


@router.get("/audit/prs/approvals.json", responses=answers(Approvals))
def get_approvals(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """The PRs held for a person with nothing else missing, each with the steps to land it, and what every other held PR
    still misses (``auditor/approval_list.py``). Read-only, no auth: an approval is the owner's label on GitHub, and no
    route here sets it."""
    from auditor import approval_list

    return JSONResponse(approval_list.build(out_dir))


@router.get("/audit/prs/fixes.json", responses=answers(PrFixes))
def get_pr_fixes(
    days: int = Query(default=30, ge=1, le=365),
    agent: str = Query(default="", max_length=200, description="the agent the session ran as; omit: every agent"),
    outcome: FixOutcome | Literal[""] = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    out_dir: str = Depends(output_dir),
) -> JSONResponse:
    """The fix and review sessions on red, conflicting and unreviewed agent PRs, newest first, each with what became of
    the PR; the totals and rates per agent over *days* (the filters narrow only ``fixes``); and where each of
    the cleanup crew's bots stands. Read-only, no auth, no forge call."""
    from auditor.pr_fixes import report
    from auditor.pr_scanner import status

    return JSONResponse({**report(out_dir, days=days, agent=agent, outcome=outcome, limit=limit, offset=offset),
                         "bots": status(out_dir)})


@router.get("/audit/cleanup.json", responses=answers(CleanupStatus))
def get_cleanup(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Each bot of the cleanup crew (``auditor/pr_scanner.py``): on or off, its standing, and its last pass with why
    each PR it left has no session. Read-only, no auth, no forge call."""
    from auditor.pr_scanner import status

    return JSONResponse({"bots": status(out_dir)})


@router.get("/audit/prs/opened/handoff", responses=answers(OpenedHandoff))
def get_opened_handoff(
    repo: str = Query(..., min_length=1, max_length=200),
    pr: int = Query(..., ge=1, le=100_000_000),
    format: Literal["json", "text"] = Query(default="json"),  # query-parameter name
):
    """The instruction for registering one PR: what the pull requests page copies, and what an agent fetches.

    Read-only, no auth. The POST it describes takes the agent's own token."""
    from auditor.opened_prs import handoff
    from conductor.publish import agent_api_base

    base = agent_api_base()
    try:
        res = handoff(base, repo, pr)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if format == "text":
        return PlainTextResponse(res["prompt"])
    return JSONResponse(res)


@router.get("/audit/prs/audit.json", responses=answers(PrAuditTrial))
def get_pr_audit_trial(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """The pre-merge audit trial (#617, ``auditor/pr_audit.py``): each arm's PRs and the MEDIUM+ findings the
    post-merge audit credits to them per 1,000 added lines, and what became of the findings handed over. Counts only."""
    from auditor.pr_audit import report

    return JSONResponse(report(out_dir))


@router.get("/audit/prs/audit/handoff", responses=answers(PrAuditHandoff))
def get_pr_audit_handoff(
    repo: str = Query(..., min_length=1, max_length=200),
    pr: int = Query(..., ge=1, le=100_000_000),
    format: Literal["json", "text"] = Query(default="json"),  # query-parameter name
    out_dir: str = Depends(output_dir),
):
    """One PR's pre-merge audit for the session that wrote it: its state, the findings, and how to answer them.

    Read-only, no auth. The answers (``POST /audit/prs/audit/answers``) take the agent's own token."""
    from auditor.pr_audit import handoff
    from conductor.publish import agent_api_base

    try:
        res = handoff(out_dir, agent_api_base(), repo, pr)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if format == "text":
        return PlainTextResponse(res["prompt"])
    return JSONResponse(res)
