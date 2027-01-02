"""Work: a repo's packs to hand to an agent, its history, and the pack loop. The hand-off itself
(``GET /audit/work/handoff``) is in ``audit_api``: agents and other pages read it too."""
from __future__ import annotations

import re
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse, PlainTextResponse

from auditor.api_models import answers
from auditor.api_models.work import ClearFirst, ClearPacks, PackLoop, Triage, Unblock, WorkHistory, WorkPack, WorkQueue
from auditor.public_errors import public_error
from auditor.routes import UI_TAG, output_dir

router = APIRouter(tags=[UI_TAG])


@router.get("/audit/work/queue.json", responses=answers(WorkQueue))
def get_work_queue_json(
    repo: str = Query(default="", max_length=200, description="omit: every repo"),
    show: str = Query(default="", max_length=200, description="comma-separated groups: todo, in_flight, unverified, "
                                                              "resolved, wontfix, duplicate, obsolete; empty: all"),
    kind: str = Query(default="", max_length=100, description="a kind's label, e.g. Finding"),
    severity: str = Query(default="", max_length=100, description="comma-separated severities"),
    q: str = Query(default="", max_length=200, description="text in a title, id, path or repo"),
    cls: str = Query(default="", max_length=100, description="a finding class: its packs and its class pack"),
    layer: str = Query(default="", max_length=20, description="specialist (the work, default) or world_model"),
    sort: Literal["severity", "updated", "found"] = Query(default="severity"),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    out_dir: str = Depends(output_dir),
) -> JSONResponse:
    """One page of the packs of a repo or of every repo, counts per status group, and the open ones a hand-off would
    take first (``GET /audit/work.json`` answers every pack at once)."""
    from auditor.work import queue

    return JSONResponse(queue(out_dir, repo.strip(), show=show, kind=kind, severity=severity, q=q, cls=cls,
                              layer=layer, sort=sort, limit=limit, offset=offset))


@router.get("/audit/work/history.json", responses=answers(WorkHistory))
def get_work_history_json(repo: str = Query(default="", max_length=200),
                          out_dir: str = Depends(output_dir)) -> JSONResponse:
    """A repo's packs closed per week by outcome, and its open packs counted each night."""
    from auditor.work import history

    return JSONResponse(history(out_dir, repo.strip()))


@router.get("/audit/work/pack.json", responses=answers(WorkPack))
def get_work_pack_json(id: str = Query(..., min_length=1, max_length=200),  # query-parameter name
                       out_dir: str = Depends(output_dir)) -> JSONResponse:
    """One pack: its row in the queue, and its brief with what agents reported on it, rendered to HTML ("" when its
    file is gone)."""
    from auditor import pack_feedback, ui
    from auditor.agent_pack import AgentCodingPack, load_pack
    from auditor.work import pack_row
    from conductor.publish import public_base_url

    row = pack_row(out_dir, id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Pack {id!r} not found.")
    data = load_pack(out_dir, id)
    brief = ""
    if data:
        # the panel's heading is the title already, so the brief's own "# ..." line goes
        brief = re.sub(r"\A# [^\n]*\n", "", AgentCodingPack.from_dict(data, fallback_id=id).to_brief_md(
            link_base=public_base_url()))
        brief += pack_feedback.brief_section(pack_feedback.for_pack(out_dir, id))
    return JSONResponse({"pack": row, "brief_html": ui.render_markdown(brief, id_prefix="brief-")})


@router.get("/audit/work/clear-packs", responses=answers(ClearPacks))
def get_work_clear_packs(
    severity: str = Query(default="all", max_length=20, description="critical, high, medium, low or all"),
    count: str = Query(default="", max_length=10, description="packs to take; empty or all: until none is left"),
    repo: str = Query(default="", max_length=200, description="omit: the agent takes it from its own checkout"),
    format: Literal["json", "text"] = Query(default="json"),  # query-parameter name
    out_dir: str = Depends(output_dir),
):
    """The clear-packs loop for an interactive agent (``auditor/clear_packs.py``): the text the MCP prompt
    ``clear_packs`` gives and the work page's form copies a line fetching. Read-only, no auth: every step it describes
    needs the agent's token."""
    from auditor import clear_packs
    from conductor.publish import agent_api_base

    try:  # arguments first, so `help` (or a typo) answers the usage, not "no such repo"
        res = clear_packs.instructions(agent_api_base(), repo=repo.strip(),
                                       severity=severity, count=count)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if repo.strip() and repo.strip() not in clear_packs.known_repos(out_dir):
        raise HTTPException(status_code=404, detail=f"the ai-code-auditor has no packs for a repo named {repo.strip()!r}")
    if format == "text":
        return PlainTextResponse(res["prompt"])
    return JSONResponse(res)


@router.get("/audit/work/clear-first", responses=answers(ClearFirst))
def get_work_clear_first(
    repo: str = Query(..., min_length=1, max_length=200),
    format: Literal["json", "text"] = Query(default="json"),  # query-parameter name
    x_api_token: str | None = Header(default=None),
    out_dir: str = Depends(output_dir),
):
    """A repo's open PRs agents can finish, against the cap on them, and which to clear before a new pack
    (``auditor/pr_cap.py``). With an agent's token, ``yours`` marks those it may take and ``capped`` says whether its
    claim on a pack below HIGH would be refused. Read-only, no auth: a PR is picked up through the unblock flow."""
    from auditor import agent_tokens, clear_packs, pr_cap
    from conductor.publish import agent_api_base

    if repo.strip() not in clear_packs.known_repos(out_dir):
        raise HTTPException(status_code=404, detail=f"the ai-code-auditor has no packs for a repo named {repo.strip()!r}")
    try:
        grant = agent_tokens.resolve(x_api_token or "")
    except agent_tokens.TokenRefused as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    agent = grant.agent if grant is not None and not agent_tokens.is_job(grant.agent) else ""
    res = pr_cap.answer(out_dir, repo.strip(), agent, agent_api_base())
    return PlainTextResponse(res["prompt"]) if format == "text" else JSONResponse(res)


@router.get("/audit/work/triage", responses=answers(Triage))
def get_work_triage(
    repo: str = Query(default="", max_length=200, description="omit: every repo"),
    kind: Literal["", "urgent", "file", "person", "decide"] = Query(default="", description="one kind of task; empty: all"),
    sort: Literal["", "expires", "oldest"] = Query(default="", description="expires: the soonest to expire first; oldest: "
                                                                            "the longest since last reported; empty: the "
                                                                            "most worth doing"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    format: Literal["json", "text"] = Query(default="json", description="text: a list for an agent to read. In both forms the "
                                                                        "repo's and agents' words are in untrusted blocks"),
    out_dir: str = Depends(output_dir),
):
    """The tasks worth a daytime session, per repo (``auditor/triage.py``): each urgent pack, each file with many open
    packs, what only a person may change, and each pack agents refused until a person decides. Read-only, no auth: a task is picked up through the hand-off its ``url``
    names, and an agent claims its packs there."""
    from auditor import comparisons, triage
    from conductor.publish import agent_api_base

    try:
        got = triage.listing(out_dir, repo.strip(), kind=kind, base_url=agent_api_base(), limit=limit, offset=offset,
                             sort=sort)
    except comparisons.ComparisonsError as exc:  # which packs a sample holds is unknown: list none, and say why
        raise HTTPException(status_code=503, detail=f"config/comparisons.yaml can't be read: {public_error(exc)}") from exc
    return PlainTextResponse(triage.as_text(got)) if format == "text" else JSONResponse(triage.as_json(got))


@router.get("/audit/work/unblock", responses=answers(Unblock))
def get_work_unblock(
    format: Literal["json", "text"] = Query(default="json"),  # query-parameter name
    x_api_token: str | None = Header(default=None),
    out_dir: str = Depends(output_dir),
):
    """The agent PRs that are red, conflicting or waiting on the pre-merge review, and the instructions for
    unblocking them (``auditor/unblock.py``). With an agent's token: only the PRs that agent opened, always (like
    works on like). With no agent token (a person's page, the shared token): every one, read-only. A claim takes the
    author's own token (``POST /audit/work/unblock/{repo}/{pr}/claim``)."""
    from auditor import agent_tokens, unblock
    from conductor.publish import agent_api_base

    base = agent_api_base()
    if format == "text":
        return PlainTextResponse(unblock.instructions(base)["prompt"])
    caller = ""
    if x_api_token:
        try:
            grant = agent_tokens.resolve(x_api_token)
        except agent_tokens.TokenRefused as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        caller = grant.agent if grant is not None and not agent_tokens.is_job(grant.agent) else ""
    return JSONResponse(unblock.listing(out_dir, base, caller=caller))


@router.get("/audit/pack-loop.json", responses=answers(PackLoop))
def get_pack_loop(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """The nightly pack loop's last run and its recent days (``auditor/pack_loop.status``). Read-only, no auth."""
    from auditor.pack_loop import status

    return JSONResponse(status(out_dir))
