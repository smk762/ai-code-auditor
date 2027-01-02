"""An agent's word on a PR, recorded under its token's name: opened, reviewed, a finding answered, a lease taken.

On the protected list (``auditor/protected_paths.py``). ``auditor/api_app.py`` puts these routes on the app.
"""
from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from auditor import action_log
from auditor.api_core import _attribution, _output_dir, _refuse_if_suspended, _require_mutating_auth
from auditor.public_errors import unexpected_error

logger = logging.getLogger(__name__)

router = APIRouter()


class _OpenedPrBody(BaseModel):
    model_config = {"extra": "forbid"}
    repo: str = Field(min_length=1, max_length=200)
    pr: int = Field(ge=1, le=100_000_000)


@router.post("/audit/prs/opened", dependencies=[Depends(_require_mutating_auth)])
def post_opened_pr(body: _OpenedPrBody) -> JSONResponse:
    """Record which agent opened a PR (#1022). The agent is this request's token, never the body or the PR text.

    The PR must exist on the forge and be open against ``dev``. The first record stands; a later call appends an
    attempt and changes nothing. Information only: decide, the merge route and grants do not read it. The server
    then labels the PR from the facts (``auditor/pr_labeller.py``, #1456), each call: ``labels`` says what it did.
    ``pr_audit`` says whether the pre-merge audit trial (``auditor/pr_audit.py``, #617) is reading it, and what to do next."""
    from auditor import landing_submissions, opened_prs

    agent = action_log.agent()
    if not agent:
        shared = action_log.caller() == "token"
        action_log.refuse("shared_token_pr_open" if shared else "no_agent_token")
        raise HTTPException(status_code=403, detail="POST /audit/prs/opened takes an agent's own token "
                                                    "(AI_AUDIT_AGENT_TOKEN)"
                                                    + ("; the shared token names no agent" if shared else ""))
    try:
        repo = opened_prs.check_repo(body.repo)
    except ValueError as exc:
        action_log.refuse("bad_repo")
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _refuse_if_suspended(repo)  # the repo is in the body, so the auth step couldn't check it (#273)
    try:
        found = opened_prs.lookup(repo, body.pr)
    except opened_prs.Unavailable as exc:
        action_log.refuse("forge_unavailable")
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except LookupError as exc:
        action_log.refuse("pr_not_found")
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        action_log.refuse("pr_not_open")
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        saved = opened_prs.register(_output_dir(), agent=agent, repo=repo, pr=body.pr, head=found.head,
                                    pack_backed=found.pack_backed, request=action_log.request_id())
    except ValueError as exc:
        action_log.refuse("bad_record")
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        landing_submissions.moved_to_pr(repo, found.packs, body.pr, output_dir=_output_dir())
    except (OSError, ValueError):  # the PR is recorded; its agent is only reminded of the fix once more
        logger.warning("couldn't note PR %s#%s on its landing submissions", repo, body.pr, exc_info=True)
    labels = _label_registered(repo, body.pr, found.reads)
    card = _card_registered(repo, body.pr)
    action_log.note(repo=repo, pr=body.pr, recorded=saved["recorded"], pack_backed=saved["pack_backed"],
                    labels_added=labels.get("added") or [], card_changed=bool(card.get("changed")))
    audit = _audit_registered(repo, body.pr, saved)
    return JSONResponse({**saved, "labels": labels, "card": card, "pr_audit": audit, "attribution": _attribution()})


class _PrAuditAnswer(BaseModel):
    model_config = {"extra": "forbid"}
    id: str = Field(min_length=1, max_length=20)
    answer: Literal["fixed", "dismissed"]
    reason: str = Field(default="", max_length=2000)


class _PrAuditAnswersBody(BaseModel):
    model_config = {"extra": "forbid"}
    repo: str = Field(min_length=1, max_length=200)
    pr: int = Field(ge=1, le=100_000_000)
    answers: list[_PrAuditAnswer] = Field(min_length=1, max_length=500)


@router.post("/audit/prs/audit/answers", dependencies=[Depends(_require_mutating_auth)])
def post_pr_audit_answers(body: _PrAuditAnswersBody) -> JSONResponse:
    """Answer a pre-merge audit's findings (#617): ``fixed``, or ``dismissed`` with a reason. The agent is this
    request's token. All or none are recorded; a later answer replaces an earlier one. Information only: decide, the
    merge route and merge trust do not read them."""
    from auditor import opened_prs, pr_audit

    agent = action_log.agent()
    if not agent:
        shared = action_log.caller() == "token"
        action_log.refuse("shared_token_pr_audit" if shared else "no_agent_token")
        raise HTTPException(status_code=403, detail="POST /audit/prs/audit/answers takes an agent's own token "
                                                    "(AI_AUDIT_AGENT_TOKEN)"
                                                    + ("; the shared token names no agent" if shared else ""))
    try:
        repo = opened_prs.check_repo(body.repo)
    except ValueError as exc:
        action_log.refuse("bad_repo")
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _refuse_if_suspended(repo)  # the repo is in the body, so the auth step couldn't check it (#273)
    try:
        saved = pr_audit.answer(_output_dir(), repo, body.pr, agent=agent, answers=[a.model_dump() for a in body.answers])
    except LookupError as exc:
        action_log.refuse("no_pr_audit")
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        action_log.refuse("bad_answer")
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    action_log.note(repo=repo, pr=body.pr, recorded=saved["recorded"])
    return JSONResponse({**saved, "attribution": _attribution()})


class _ReviewedPrBody(BaseModel):
    model_config = {"extra": "forbid"}
    repo: str = Field(min_length=1, max_length=200)
    pr: int = Field(ge=1, le=100_000_000)
    head: str = Field(pattern=r"^[0-9a-f]{40}$")
    fix_head: str = Field(default="", pattern=r"^([0-9a-f]{40})?$")
    level: Literal["high", "xhigh", "max"] = "high"
    findings: list[dict[str, Any]] | None = Field(default=None, max_length=1000)


@router.post("/audit/prs/reviewed", dependencies=[Depends(_require_mutating_auth)])
def post_reviewed_pr(body: _ReviewedPrBody) -> JSONResponse:
    """Record that this request's agent reviewed one head of a PR (#713). The reviewer is this request's token, never
    the body or the PR text; the PR's author is the agent recorded as having opened it.

    The PR must be open against ``dev`` on the forge and the commits named its own. A review by the
    agent that opened the PR is recorded with ``same_agent`` true and a ``note``: a token can't show whether it was the
    same session. Information only: the ``pre-merge review`` status,
    decide, the merge route and grants do not read it, and it posts no marker."""
    from auditor import opened_prs, review_records

    agent = action_log.agent()
    if not agent:
        shared = action_log.caller() == "token"
        action_log.refuse("shared_token_pr_review" if shared else "no_agent_token")
        raise HTTPException(status_code=403, detail="POST /audit/prs/reviewed takes an agent's own token "
                                                    "(AI_AUDIT_AGENT_TOKEN)"
                                                    + ("; the shared token names no agent" if shared else ""))
    try:
        repo = opened_prs.check_repo(body.repo)
    except ValueError as exc:
        action_log.refuse("bad_repo")
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _refuse_if_suspended(repo)  # the repo is in the body, so the auth step couldn't check it (#273)
    try:
        saved = review_records.record(_output_dir(), agent=agent, repo=repo, pr=body.pr, head=body.head,
                                      fix_head=body.fix_head, level=body.level, findings=body.findings)
    except review_records.Refused as exc:
        action_log.refuse(exc.code)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except review_records.Unavailable as exc:
        action_log.refuse("unavailable")
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except LookupError as exc:
        action_log.refuse("pr_not_found")
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        action_log.refuse("pr_not_open")
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    action_log.note(repo=repo, pr=body.pr, recorded=saved["recorded"], outcome=saved["record"]["outcome"])
    return JSONResponse({**saved, "attribution": _attribution()})


def _audit_registered(repo: str, pr: int, saved: dict[str, Any]) -> dict[str, Any]:
    """Deal the PR into the pre-merge audit trial (#617) and queue its audit. Best effort, as the labels are."""
    from auditor import pr_audit
    from conductor.publish import agent_api_base

    try:
        return pr_audit.start(_output_dir(), repo, pr, agent=saved["agent"], pack_backed=saved["pack_backed"],
                              base_url=agent_api_base())
    except Exception as exc:  # reported in the answer; the registration stands
        logger.warning("pre-merge audit of %s#%s not queued", repo, pr, exc_info=True)
        return {"state": "error", "problem": f"{type(exc).__name__}: {unexpected_error(exc)}"[:300]}


def _label_registered(repo: str, pr: int, reads: Any) -> dict[str, Any]:
    """Put the PR's labels on (#1456), from the *reads* that confirmed the PR (``opened_prs.PrReads``, or None) when
    they include its diff. Best effort: the registration stands whatever the forge says, the answer says what went
    wrong, and the nightly sweep (``pr_labeller.sweep``) labels the PR then."""
    from auditor import pr_labeller

    if not pr_labeller.enabled():
        return {"skipped": "AI_AUDIT_PR_LABELS=0"}
    try:
        shared: dict[str, Any] = {"fetch": reads.pull, "current": reads.labels()} if reads and reads.has_diff else {}
        r = pr_labeller.label_pr(repo, pr, _output_dir(), **shared)
    except Exception as exc:  # reported in the answer; the nightly sweep labels it
        logger.warning("labels for %s#%s not put on", repo, pr, exc_info=True)
        return {"error": f"{type(exc).__name__}: {unexpected_error(exc)}"[:300]}
    return {"added": r["added"], "removed": r["removed"], **({"problem": r["problem"]} if r.get("problem") else {})}


def _card_registered(repo: str, pr: int) -> dict[str, Any]:
    """Put the PR's status card on (``auditor/pr_card.py``), after its labels: the card's rows read them. Best
    effort, as the labels are: the answer says what went wrong, and the nightly sweep cards the PR then."""
    from auditor import pr_card

    try:
        return pr_card.sync_pr(repo, pr, _output_dir())
    except Exception as exc:  # reported in the answer; the nightly sweep cards it
        logger.warning("status card for %s#%s not put on", repo, pr, exc_info=True)
        return {"changed": False, "problem": f"{type(exc).__name__}: {unexpected_error(exc)}"[:300]}


def _unblock_target(route: str, repo: str, pr: int) -> tuple[str, str]:
    """This request's agent and the checked repo name, for the unblock lease routes. 403 for the shared token or
    none, 422 for a bad repo or PR number."""
    from auditor import opened_prs

    agent = action_log.agent()
    if not agent:
        action_log.refuse("no_agent_token")
        raise HTTPException(status_code=403, detail=f"POST {route} takes an agent's own token (AI_AUDIT_AGENT_TOKEN)")
    try:
        repo = opened_prs.check_repo(repo)
        if not 1 <= pr <= 100_000_000:
            raise ValueError("pr must be a PR number")
    except ValueError as exc:
        action_log.refuse("bad_repo")
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return agent, repo


@router.post("/audit/work/unblock/{repo}/{pr}/claim", dependencies=[Depends(_require_mutating_auth)])
def post_unblock_claim(repo: str, pr: int) -> JSONResponse:
    """Take the lease on a blocked agent PR (``auditor/unblock.py``): compare-and-set, so two agents can't both hold
    it. A CI fix or a conflict is the PR's author's alone, a review any agent's: 403 for another agent on a fix, 404 when the PR isn't blocked or isn't
    an agent's, 409 while another session holds it."""
    from auditor import pr_lease, unblock

    agent, repo = _unblock_target("/audit/work/unblock/{repo}/{pr}/claim", repo, pr)
    _refuse_if_suspended(repo)
    url = unblock.url_for(_output_dir(), repo, pr)
    item = next((i for i in unblock.selection(_output_dir()) if i["url"] == url), None)
    if item is None:
        action_log.refuse("not_blocked")
        raise HTTPException(status_code=404, detail=f"{repo}#{pr} is not a blocked agent PR")
    if not unblock.may_take(agent, item):
        action_log.refuse("not_author")
        raise HTTPException(status_code=403, detail=f"{repo}#{pr} was opened by {item['author']}: only that agent "
                                                    "fixes its CI or its conflicts; a review is anyone's")
    try:
        lease = pr_lease.claim(_output_dir(), item["url"], agent)
    except pr_lease.Held as exc:
        action_log.refuse("lease_held")
        raise HTTPException(status_code=409, detail=f"{repo}#{pr}: {exc}") from exc
    action_log.note(repo=repo, pr=pr, state=item["state"])
    # the token is in this answer alone: release needs it, and no list shows it
    return JSONResponse({"item": {**item, "lease": lease}, "token": lease["token"], "attribution": _attribution()})


class _LeaseRelease(BaseModel):
    token: str = Field(min_length=8, max_length=64, description="The lease's token, from the claim's answer")


@router.post("/audit/work/unblock/{repo}/{pr}/release", dependencies=[Depends(_require_mutating_auth)])
def post_unblock_release(repo: str, pr: int, body: _LeaseRelease) -> JSONResponse:
    """Drop the lease this session's claim took on a PR: its token is the claim's. 409 for any other lease (another
    agent's, another session's, or one that expired and was claimed again), which is never dropped."""
    from auditor import pr_lease, unblock

    agent, repo = _unblock_target("/audit/work/unblock/{repo}/{pr}/release", repo, pr)
    url = unblock.url_for(_output_dir(), repo, pr)
    if not url or not pr_lease.release(_output_dir(), url, agent, body.token):
        action_log.refuse("no_lease")
        raise HTTPException(status_code=409, detail=f"{agent} holds no lease on {repo}#{pr}")
    action_log.note(repo=repo, pr=pr)
    return JSONResponse({"released": True, "attribution": _attribution()})
