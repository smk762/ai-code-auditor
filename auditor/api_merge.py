"""What merges and tags: decide, the merge and tag routes, the landing queue, and a person's grants for them.

On the protected list (``auditor/protected_paths.py``). ``auditor/api_app.py`` puts these routes on the app.
"""
from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from auditor import action_log
from auditor.api_core import (
    _PERSON_ONLY,
    _attribution,
    _output_dir,
    _refuse_if_suspended,
    _require_mutating_auth,
    _require_person,
    _require_person_auth,
)
from auditor.api_models import answers
from auditor.api_models.review import LandingHoldAnswer, LandingSubmissionsReport, LandingSubmissionView
from auditor.api_models.trust import GrantRevoked, MergeGrant, MergeGrants, TagGrant, TagGrants
from auditor.merge_grants import MAX_DAYS
from auditor.risk import Tier
from auditor.routes import UI_TAG

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/audit/autonomy/decide")
def get_autonomy_decide(
    repo: str = Query(..., min_length=1, max_length=100),
    pr: int | None = Query(default=None, ge=1, description="the PR's number: everything else is derived from it"),
    agent: str = Query(default="", max_length=100, description="ignored: the agent is the validate_patch token's"),
    finding_class: str = Query(default="", alias="class", max_length=100, description="ignored: derived"),
    paths: str = Query(default="", max_length=8000, description="ignored: the PR's diff on GitHub is used"),
    title: str = Query(default="", max_length=500, description="ignored: the PR's title on GitHub is used"),
) -> JSONResponse:
    """The rank the agent behind PR *pr* may act at (#546), so it knows whether it may merge its own green PR: only
    at ``merge`` (``may_merge``). ``level`` repeats the answer in the four levels before ranks (``pr`` is
    ``ready_pr``, ``merge`` is ``auto_merge``) for older callers. Derived on the server
    (``auditor/merge_trust.py``): the paths, title and draft state from GitHub, the packs, their tier and class and the
    agent from the validate_patch run that resolved packs on that exact diff and the token that called it. ``agent``,
    ``class``, ``paths`` and ``title`` are accepted from older callers and ignored (listed in ``ignored``); without
    ``pr`` nothing can be derived and the answer fails closed. Read-only, no auth: the answer grants nothing the
    merge itself doesn't still need.

    ``route`` is apart from all that: whether the merge route (``POST /audit/autonomy/merge``) would merge this PR
    now, worked out by the route's own steps (``server_merge.preview``), a person's live merge grant included, on
    the same read of the PR, for the agent decide credits: nothing is merged or minted. ``may_merge`` and ``level`` stay the rank's alone: a grant
    lets the route merge. Either way the route is the only way an agent merges (the house rules): ``route.would_merge``
    true means ask it, and ``route.lands`` says whether it merges at once or goes to the landing queue. What only the route checks on GitHub (PR state,
    mergeable, CI on the head) is listed under ``route.not_checked``."""
    from auditor import autonomy, server_merge

    sent = {"agent": agent, "class": finding_class, "paths": paths, "title": title}
    ignored = sorted(k for k, v in sent.items() if v)
    try:
        cfg = autonomy.load_config()
    except autonomy.ConfigRefused as exc:  # fail closed: no rank and no merge, said why, never a 500
        logger.warning("autonomy decide: %s", exc)  # the full text names server paths: the log, not this no-auth answer
        why = server_merge.CONDITIONS["policy_untracked"]
        d = autonomy.Decision("report", f"fail closed: {why}", "")
        derived, route = None, {"would_merge": False, "agent": None, "grant": None, "rank": None,
                                "codes": ["policy_untracked"], "reasons": [why], "not_checked": {}}
    else:
        d, derived, route = _decide_with(repo, pr, cfg)
    body: dict[str, Any] = {**d.as_dict(), "derived": derived, "route": route}
    if ignored:
        body["ignored"] = {"params": ignored, "why": "class, paths, title and agent are derived on the server from "
                           "the PR and validate_patch's record; the values sent were not used"}
    return JSONResponse(body)


def _decide_with(repo: str, pr: int | None, cfg: Any) -> tuple[Any, dict[str, Any] | None, dict[str, Any]]:
    """Decide's rank, derived change and route answer for *pr* under *cfg* (:func:`get_autonomy_decide`)."""
    from auditor import autonomy, server_merge

    if pr is None:
        d = autonomy._capped(autonomy.decide(repo, output_dir=_output_dir(), cfg=cfg), "pr",
                             "fail closed (no pr= given: the server derives the change from the PR)")
        derived: dict[str, Any] | None = None
        route: dict[str, Any] = {"would_merge": False, "agent": None, "grant": None, "rank": None, "codes": [],
                                 "reasons": ["no pr= given: the merge route merges one PR"], "not_checked": {}}
    else:
        fetch = server_merge.cached_fetch(None)  # one GitHub read of the PR for decide and the route's answer
        d, got = autonomy.decide_pr(repo, pr, output_dir=_output_dir(), cfg=cfg, fetch=fetch)
        derived = got.as_dict()
        route = server_merge.preview(repo, pr, output_dir=_output_dir(), cfg=cfg, fetch=fetch)
    return d, derived, route


class _MergeRequest(BaseModel):
    repo: str = Field(..., min_length=1, max_length=100)
    pr: int = Field(..., ge=1)


@router.post("/audit/autonomy/merge", dependencies=[Depends(_require_mutating_auth)])
def post_autonomy_merge(body: _MergeRequest) -> JSONResponse:
    """The server merges PR *pr* itself (``auditor/server_merge.py``), with its own GitHub identity, when decide
    allows it for the caller's own agent (or a live grant does), the PR is open, not a draft, based on dev, mergeable,
    green on the head decide judged, and the repo's CI counts as a merge signal; the merge is pinned to that head.
    200 with ``merged: true`` and the merge sha; 202 with ``outcome: queued`` where the landing queue lands the repo's PRs
    and now has this one; else 409 with every reason. Work scope: an agent's own token."""
    from auditor import server_merge

    o = server_merge.merge(body.repo, body.pr, agent=action_log.agent(), output_dir=_output_dir())
    out = {**o.as_dict(), "attribution": _attribution()}
    if o.merged:
        return JSONResponse(out)
    if o.outcome == "queued":
        return JSONResponse(status_code=202, content=out)
    return JSONResponse(status_code=409, content={"detail": {**out, "error": "not merged: " + "; ".join(o.reasons)}})


@router.post("/audit/landing/run", dependencies=[Depends(_require_mutating_auth)])
def post_landing_run() -> JSONResponse:
    """One pass of the landing queue (``auditor/landing_queue.py``): test the PRs a person labelled ``approved-to-land``
    and those the merge route queued together on current dev, and merge a batch that passed. The caller decides nothing and names no PR: the host's timer
    calls it."""
    from auditor import landing_queue

    return JSONResponse(landing_queue.run(_output_dir()))


@router.get("/audit/landing.json")
def get_landing() -> JSONResponse:
    """What the landing queue holds and tests, why each PR waits, and the trial's numbers. Read-only, no auth."""
    from auditor import landing_queue

    return JSONResponse(landing_queue.status(_output_dir()))


class LandingSubmitRequest(BaseModel):
    repo: str
    patch: str
    base_sha: str
    title: str
    message: str = ""


class LandingHoldRequest(BaseModel):
    id: str
    hold: bool = True
    reason: str = ""


@router.post("/audit/landing/submit", dependencies=[Depends(_require_mutating_auth)])
def post_landing_submit(body: LandingSubmitRequest) -> JSONResponse:
    """Stage 2 PR-free submission (#2660): verify exact-diff ``validate_patch`` evidence, ``LOW`` tier, ``<= 100`` added
    lines, non-sensitive paths, and ``merge`` rank, then split by deterministic pack hash or queue for batch testing."""
    from auditor import landing_submissions

    _refuse_if_suspended(body.repo)
    res = landing_submissions.submit(
        body.repo,
        patch=body.patch,
        base_sha=body.base_sha,
        title=body.title,
        message=body.message,
        agent=action_log.agent(),
        output_dir=_output_dir(),
    )
    out = {**res, "attribution": _attribution()}
    if res.get("accepted"):
        landed = res["submission"]["state"] == "landed"
        out["next"] = "This fix already landed. If it was reverted since, open a PR for it." if landed else (
                       f"Queued, not landed: GET /audit/landing/submissions/{res['submission']['id']} says when it is. If it "
                       "leaves the queue, the next pack you ask for comes with what to do (`unlanded`).")
        return JSONResponse(status_code=202, content=out)
    return JSONResponse(status_code=409, content={"detail": {**out, "error": "not queued: " + "; ".join(res.get("reasons") or [])}})


@router.post(
    "/audit/landing/hold",
    tags=["ui"],
    responses=answers(LandingHoldAnswer),
    dependencies=[Depends(_require_person_auth)],
)
def post_landing_hold(
    body: LandingHoldRequest,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    """Hold or release an unlanded Stage 2 submission (#2660). Person-only: every agent token is refused."""
    from auditor import landing_submissions

    by = "person"
    if action_log.caller() == "jwt":
        from auditor.auth import verify_jwt_token

        by = verify_jwt_token((authorization or "").strip()[7:].strip()).subject or "person"
    try:
        view = landing_submissions.set_hold(
            body.id,
            hold=body.hold,
            by=by,
            reason=body.reason,
            output_dir=_output_dir(),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc), headers=_PERSON_ONLY) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return JSONResponse({"ok": True, "submission": view})


@router.get("/audit/landing/submissions", tags=["ui"], responses=answers(LandingSubmissionsReport))
def get_landing_submissions(repo: str = "") -> JSONResponse:
    """List Stage 2 PR-free submissions and landed commits (#2660). Read-only."""
    from auditor import landing_submissions

    return JSONResponse(landing_submissions.list_submissions(repo=repo, output_dir=_output_dir()))


@router.get("/audit/landing/submissions/{submission_id}", tags=["ui"], responses=answers(LandingSubmissionView))
def get_landing_submission(submission_id: str) -> JSONResponse:
    """Inspect one Stage 2 PR-free submission (#2660). Read-only."""
    from auditor import landing_submissions

    got = landing_submissions.get_submission(submission_id, output_dir=_output_dir())
    if got is None:
        raise HTTPException(status_code=404, detail=f"no submission {submission_id!r}")
    return JSONResponse(got)


def _grantor(claimed: str, person: str) -> tuple[str, str]:
    """``(by, recorded_by)`` for a grant change. When the credential names a person (an admin JWT's subject), that
    person is the grantor and a ``by`` naming anyone else is refused (403): nobody records a grant in another's
    name. The shared token and an auth code name nobody, so their ``by`` stands. *recorded_by* is how the request
    authenticated, never a generic stand-in."""
    how = action_log.caller()
    if not how:
        raise HTTPException(status_code=401, detail="a grant change needs an authenticated person")
    if not person:
        return claimed, how
    if claimed.strip() != person:
        raise HTTPException(status_code=403, detail=f"by {claimed.strip()!r} isn't the authenticated person "
                                                    f"{person!r}: a grant is recorded only in its giver's name")
    return person, f"{how}:{person}"


_GRANT_EXPIRES = Field(..., min_length=10, max_length=40, json_schema_extra={"format": "date-time"},
                       description=f"ISO time, at most {MAX_DAYS} days ahead: a later one is refused (422)")


class _GrantAdd(BaseModel):
    agent: str = Field(..., min_length=1, max_length=100, description="<tool>[:<model>], or * for any agent")
    repos: list[str] = Field(..., min_length=1, max_length=50)
    reason: str = Field(..., min_length=20, max_length=1000)
    by: str = Field(..., min_length=1, max_length=80, description="the person giving the grant")
    expires: str = _GRANT_EXPIRES
    tier_ceiling: Literal[Tier, ""] = Field(default="", description="empty for any tier")


class _GrantRevoke(BaseModel):
    reason: str = Field(..., min_length=20, max_length=1000)
    by: str = Field(..., min_length=1, max_length=80)


@router.get("/audit/autonomy/grants.json", tags=[UI_TAG], responses=answers(MergeGrants))
def get_merge_grants() -> JSONResponse:
    """The live merge grants (``auditor/merge_grants.py``). Read-only, no auth: the policy page lists them too."""
    from auditor import merge_grants

    return JSONResponse({"grants": merge_grants.live(_output_dir()), "max_days": merge_grants.MAX_DAYS,
                         "min_reason": merge_grants.MIN_REASON})


@router.post("/audit/autonomy/grants", tags=[UI_TAG], responses=answers(MergeGrant))
def post_merge_grant(body: _GrantAdd, person: str = Depends(_require_person)) -> JSONResponse:
    """Record a merge grant: a person's standing permission for the merge route, with a required expiry (at most
    30 days). It never beats the sensitive list, policy paths, a suspension, the validated-diff match, green CI or
    the merge signal. Same as ``ai-audit merge-grant add``."""
    from auditor import merge_grants

    by, recorded_by = _grantor(body.by, person)
    try:
        row = merge_grants.add(agent=body.agent, repos=body.repos, reason=body.reason, by=by,
                               expires=body.expires, tier_ceiling=body.tier_ceiling, output_dir=_output_dir(),
                               recorded_by=recorded_by)
    except merge_grants.GrantError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    action_log.note(grant=row["id"])
    return JSONResponse(row)


@router.post("/audit/autonomy/grants/{grant_id}/revoke", tags=[UI_TAG], responses=answers(GrantRevoked))
def post_merge_grant_revoke(grant_id: str, body: _GrantRevoke,
                            person: str = Depends(_require_person)) -> JSONResponse:
    """End a live merge grant now. Same as ``ai-audit merge-grant revoke``."""
    from auditor import merge_grants

    by, recorded_by = _grantor(body.by, person)
    try:
        row = merge_grants.revoke(grant_id, reason=body.reason, by=by, output_dir=_output_dir(),
                                  recorded_by=recorded_by)
    except merge_grants.GrantError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse(row)


class _TagGrantAdd(BaseModel):
    repo: str = Field(..., min_length=1, max_length=100)
    level: Literal["nightly", "rc", "release"]
    reason: str = Field(..., min_length=20, max_length=1000)
    by: str = Field(..., min_length=1, max_length=80, description="the person giving the grant")
    expires: str = _GRANT_EXPIRES


@router.get("/audit/autonomy/tag-grants.json", tags=[UI_TAG], responses=answers(TagGrants))
def get_tag_grants() -> JSONResponse:
    """The live tag grants (``auditor/tag_grants.py``), each with the tag route's answer for its repo at its level
    (``server_tag.decide``: reads the forge with the read token, creates nothing). Read-only, no auth: the policy
    page lists them."""
    from auditor import merge_grants, server_tag, tag_grants

    out = _output_dir()
    grants = tag_grants.live(out)
    return JSONResponse({"grants": [{**g, "decide": server_tag.decide(g["repo"], g["level"], output_dir=out)}
                                    for g in grants],
                         "levels": list(tag_grants.LEVELS), "max_days": merge_grants.MAX_DAYS,
                         "min_reason": merge_grants.MIN_REASON})


@router.post("/audit/autonomy/tag-grants", tags=[UI_TAG], responses=answers(TagGrant))
def post_tag_grant(body: _TagGrantAdd, person: str = Depends(_require_person)) -> JSONResponse:
    """Record a tag grant: a person's standing permission for the tag route in one repo at one level (and those
    below it), with a required expiry (at most 30 days). It tags nothing by itself. Same as ``ai-audit tag-grant
    add``."""
    from auditor import tag_grants

    by, recorded_by = _grantor(body.by, person)
    try:
        row = tag_grants.add(repo=body.repo, level=body.level, reason=body.reason, by=by, expires=body.expires,
                             output_dir=_output_dir(), recorded_by=recorded_by)
    except tag_grants.GrantError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    action_log.note(grant=row["id"])
    return JSONResponse(row)


@router.post("/audit/autonomy/tag-grants/{grant_id}/revoke", tags=[UI_TAG], responses=answers(GrantRevoked))
def post_tag_grant_revoke(grant_id: str, body: _GrantRevoke,
                          person: str = Depends(_require_person)) -> JSONResponse:
    """End a live tag grant now. Same as ``ai-audit tag-grant revoke``."""
    from auditor import tag_grants

    by, recorded_by = _grantor(body.by, person)
    try:
        row = tag_grants.revoke(grant_id, reason=body.reason, by=by, output_dir=_output_dir(),
                                recorded_by=recorded_by)
    except tag_grants.GrantError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse(row)


@router.get("/audit/autonomy/tag/decide")
def get_tag_decide(
    repo: str = Query(..., min_length=1, max_length=100),
    level: str = Query(..., min_length=1, max_length=20, description="nightly, rc or release"),
) -> JSONResponse:
    """Whether ``POST /audit/autonomy/tag`` would tag *repo* at *level* now, and why or why not
    (``server_tag.decide``): every condition of the level, read from the forge with the read token and from the
    server's own records. Nothing is minted, created or logged; what only the act checks is ``not_checked``.
    Read-only, no auth."""
    from auditor import server_tag

    return JSONResponse(server_tag.decide(repo, level, output_dir=_output_dir()))


class _TagRequest(BaseModel):
    repo: str = Field(..., min_length=1, max_length=100)
    level: str = Field(..., min_length=1, max_length=20)


@router.post("/audit/autonomy/tag", dependencies=[Depends(_require_mutating_auth)])
def post_autonomy_tag(body: _TagRequest) -> JSONResponse:
    """The server tags *repo* at *level* itself (``auditor/server_tag.py``), with its own GitHub identity, when a
    person's live tag grant covers it and every condition of the level holds now, read from the forge and the
    server's records. It never merges. 200 with ``tagged: true``, the tag and the commit, else 409 with every
    reason. Who asks decides nothing (the grant scopes it): an agent's work token or a person's credential, recorded
    as the caller."""
    from auditor import server_tag

    who = action_log.agent() or action_log.caller() or "unknown"
    o = server_tag.tag(body.repo, body.level, caller=who, output_dir=_output_dir())
    out = o.as_dict()
    if o.tagged:
        return JSONResponse(out)
    return JSONResponse(status_code=409, content={"detail": {**out, "error": "not tagged: " + "; ".join(o.reasons)}})
