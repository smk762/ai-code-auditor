"""Architecture (violations, extraction candidates, module cycles, patterns) and the ecosystem map.

``GET /audit/architecture.json`` (in ``audit_api``) still answers with all four parts at once; each route here reads
only what one page shows. The decisions and their auth are in ``audit_api`` too."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, PlainTextResponse

from auditor.api_models import answers
from auditor.api_models.structure import (
    CandidateDetail,
    CandidateList,
    CycleDetail,
    CycleHandoff,
    CycleList,
    Patterns,
    TopologyMap,
    Violations,
)
from auditor.config import load_ecosystem_config
from auditor.routes import UI_TAG, output_dir

router = APIRouter(tags=[UI_TAG])


def _repo_names() -> list[str]:
    return [r.name for r in load_ecosystem_config().repos]


@router.get("/audit/architecture/violations.json", responses=answers(Violations))
def get_violations_json(
    rule: str = Query(default=""),
    repo: str = Query(default=""),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    out_dir: str = Depends(output_dir),
) -> JSONResponse:
    """Architecture-rule violations from the latest ecosystem run, each with the pack filed for it."""
    from auditor.ui_arch import violations_data

    return JSONResponse(violations_data(out_dir, _repo_names(), rule=rule, repo=repo, limit=limit, offset=offset))


@router.get("/audit/architecture/patterns.json", responses=answers(Patterns))
def get_patterns_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Usage patterns seen across repos that could be standardised."""
    from auditor.ui_arch import patterns_data

    return JSONResponse(patterns_data(out_dir))


@router.get("/audit/extraction.json", responses=answers(CandidateList))
def get_extraction_json(
    view: Literal["", "open", "approved", "dismissed"] = Query(default="", description="open = still to decide"),
    repo: str = Query(default="", description="only candidates with a copy in this repo"),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    out_dir: str = Depends(output_dir),
) -> JSONResponse:
    """Extraction candidates (logic duplicated across repos), the likeliest to be copied again first, without their
    copies; ``GET /audit/extraction/{id}`` has those."""
    from auditor.ui_arch import extraction_list

    return JSONResponse(extraction_list(out_dir, view=view, repo=repo, limit=limit, offset=offset))


@router.get("/audit/extraction/{candidate_id}", responses=answers(CandidateDetail))
def get_extraction_candidate(candidate_id: str, out_dir: str = Depends(output_dir)) -> JSONResponse:
    """One extraction candidate: every copy, why it was proposed, its decision and how far its pack is."""
    from auditor.ui_arch import extraction_one

    out = extraction_one(out_dir, candidate_id, _repo_names())
    if out is None:
        raise HTTPException(status_code=404, detail=f"No extraction candidate {candidate_id!r} is reported or decided.")
    return JSONResponse(out)


@router.get("/audit/cycles.json", responses=answers(CycleList))
def get_cycles_json(
    repo: str = Query(default=""),
    proposal: str = Query(default="", description="none | offered | review | leave | stale"),
    out_dir: str = Depends(output_dir),
) -> JSONResponse:
    """Every module cycle with its decision and ``proposal_state``: ``none`` (no agent wrote one),
    ``offered`` (fills the note box), ``review`` (a fix below high confidence), ``leave`` or ``stale``."""
    from auditor.structure_packs import listing

    try:
        out = listing(out_dir, repo=repo.strip(), proposal=proposal.strip())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse(out or {"at": None, "cycles": [], "unread": [], "decisions_error": ""})


@router.get("/audit/cycles/{cycle_id}/proposal", responses=answers(CycleDetail))
def get_cycle_proposal(cycle_id: str, out_dir: str = Depends(output_dir)) -> JSONResponse:
    """One cycle with its imports and ``edges_key`` (what a proposal must be written for), its decision,
    and the stored proposal with ``stale``/``offered``; ``proposal`` is null when none was written."""
    from auditor.structure_packs import one

    out = one(out_dir, cycle_id)
    if out is None:
        raise HTTPException(status_code=404, detail=f"No cycle {cycle_id!r} is reported or decided.")
    return JSONResponse(out)


@router.get("/audit/cycles/{cycle_id}/handoff", responses=answers(CycleHandoff))
def get_cycle_handoff(
    cycle_id: str,
    agent: str = Query(..., min_length=1, max_length=200, description="a listed agent id, e.g. claude-code:claude-opus-5.6"),
    format: Literal["json", "text"] = Query(default="json"),  # query-parameter name
    out_dir: str = Depends(output_dir),
):
    """The instruction asking one agent to propose a fix for a cycle: what the page copies, and what the agent fetches.

    Read-only, no auth: it starts no session. The POST it describes takes the agent's own token."""
    from auditor.structure_packs import one
    from auditor.structure_proposals import handoff
    from conductor.publish import agent_api_base

    cycle = one(out_dir, cycle_id)
    if cycle is None:
        raise HTTPException(status_code=404, detail=f"No cycle {cycle_id!r} is reported or decided.")
    try:
        res = handoff(agent_api_base(), cycle, agent)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if format == "text":
        return PlainTextResponse(res["prompt"])
    return JSONResponse(res)


@router.get("/audit/topology/map.json", responses=answers(TopologyMap))
def get_topology_map_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Nodes and edges for the ecosystem map (documented flow, code imports, service use, violations)."""
    from auditor.ui_topology import topology_data

    return JSONResponse(topology_data(out_dir, isolate=True))
