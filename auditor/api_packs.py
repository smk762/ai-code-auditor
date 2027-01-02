"""Who may take, close, guard, move or report on a pack, whatever the request's token is allowed to call.

On the protected list (``auditor/protected_paths.py``). ``auditor/api_app.py`` puts these routes on the app.
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from auditor import action_log, untrusted
from auditor.agent_pack import PackStatus
from auditor.api_core import _PERSON_ONLY, _attribution, _output_dir, _person_by, _refuse_if_suspended, _require_mutating_auth
from auditor.api_models import answers
from auditor.api_models.packs import StatusSaved
from auditor.pack_feedback import Category as FeedbackCategory
from auditor.public_errors import public_error
from auditor.routes import UI_TAG

logger = logging.getLogger(__name__)

router = APIRouter()


# The statuses that take a pack for one agent. The shared AI_AUDIT_API_TOKEN may never set them; an agent's own token,
# a person's login or auth code may. "in_progress" is refused too: nothing stops it taking an open pack.
HOLDING_STATUSES = frozenset({"claimed", "in_progress"})
SHARED_TOKEN_CLAIM_REFUSED = ("a pack is claimed only with an agent's own token: send your AI_AUDIT_AGENT_TOKEN as "
                              "X-API-Token (on an MCP connection, in its headers), never the shared "
                              "AI_AUDIT_API_TOKEN.")


class _PackStatusRequest(BaseModel):
    status: PackStatus
    note: str = ""
    # Compare-and-set: apply only if the pack is currently in one of these (else 409).
    expect_status: list[str] | None = None
    # A claim fails with 409 when the pack is already claimed or in progress; force takes it over.
    force: bool = False
    # An agent takes a pack a comparison's fixed sample waits for, which is refused (409) without this: the loop dealt it
    # the pack, or a person named it. Recorded in the action log.
    take_reserved: bool = False
    # An agent takes a pack though its repo has too many open PRs agents can finish (auditor/pr_cap.py), which is
    # refused (409) without one of these: a person named the pack or the loop dealt it; or the pack fixes a red dev,
    # which the server checks. Recorded in the action log.
    take_past_cap: bool = False
    fixes_dev: bool = False
    # "resolved" only: a person's reason for resolving without validate_patch (>= 20 chars), recorded and counted.
    override_reason: str = Field(default="", max_length=1000)


class _ClassGuardRequest(BaseModel):
    repo: str
    commit: str
    proof_test: str
    fixtures: list[str] = []
    note: str = ""


@router.post("/audit/packs/{pack_id}/guard", dependencies=[Depends(_require_mutating_auth)])
def record_class_guard(pack_id: str, request: _ClassGuardRequest) -> JSONResponse:
    """Record a merged guard on a class pack (#54). The nightly run proves it and closes children."""
    from auditor.class_packs import record_guard
    from conductor.publish import public_base_url

    try:
        rec = record_guard(_output_dir(), pack_id, repo=request.repo, commit=request.commit,
                           proof_test=request.proof_test, fixtures=request.fixtures, note=request.note,
                           public_base_url=public_base_url())
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse({"id": pack_id, "repo": request.repo, "guard": rec})


def _past_the_pr_cap(pack_id: str, pack: dict[str, Any], agent: str, request: _PackStatusRequest, *, held: bool) -> str:
    """Refuse (409) a new pack in a repo with too many open PRs *agent* can finish (``auditor/pr_cap.py``), with those to
    clear first. Otherwise why it went through though the repo is over, or uncounted; "" when nothing needs saying."""
    from auditor import pr_cap
    from conductor.publish import agent_api_base

    gate = pr_cap.for_claim(_output_dir(), pack_id, pack, agent, held=held, named=request.take_past_cap,
                            fixes_dev=request.fixes_dev)
    if gate.code not in ("under", "severity", "held_already"):
        action_log.note(pr_cap=gate.code, **({} if gate.count is None else {"agent_prs": gate.count}))
    if gate.capped:
        action_log.refuse("open_pr_cap")
        raise HTTPException(status_code=409, detail={"error": pr_cap.clear_first(gate, agent_api_base()),
                                                     "clear_first": gate.public()})
    return gate.why if gate.code in ("none_workable", "unknown") else ""


@router.post("/audit/packs/{pack_id}/status", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
          responses=answers(StatusSaved))
def set_agent_pack_status(pack_id: str, request: _PackStatusRequest,
                          background_tasks: BackgroundTasks) -> JSONResponse:
    """Update a pack's lifecycle status (persisted in YAML and reflected in INDEX.json). One a person closed moves only
    for a person's own credential."""
    from auditor import clear_packs, person_close
    from auditor.agent_pack import (
        CLAIMABLE_STATUSES,
        BulkWontfixRefused,
        DirectResolveRefused,
        DuplicateKeeperRefused,
        PackStatusConflict,
        PersonClosed,
        load_pack,
        refresh_pack_rag,
    )
    from auditor.proposal_approval import NotApproved, set_status
    from conductor.publish import public_base_url

    action_log.note(to=request.status, force=bool(request.force), override=bool(request.override_reason))
    if action_log.scope() == "work" and (request.force or request.override_reason):
        action_log.refuse("scope_denied")
        raise HTTPException(status_code=403, detail="a work-scoped agent token can't force a status or give an "
                                                    "override_reason; ask a person (admin)", headers=_PERSON_ONLY)
    if action_log.caller().startswith("job:") and (request.status != "open" or not request.expect_status):
        # The host's jobs only release a claim, compare-and-set (pack_loop.Api.release): never take, close or
        # resolve a pack (#310)
        action_log.refuse("job_token_claim" if request.status in HOLDING_STATUSES else "job_token_status")
        raise HTTPException(status_code=403, detail="the host jobs' token only releases a claim (status open, with "
                                                    "expect_status); it can't take a pack or set "
                                                    f"{request.status!r}. {SHARED_TOKEN_CLAIM_REFUSED}")
    if request.status in HOLDING_STATUSES and action_log.caller() == "token":
        # Taking a pack is agent work: on the shared token it credits nobody, so the pack's holder, its
        # validate_patch runs and its PR's merge trust would all be "unknown". Refused whatever the flag says.
        from auditor.agent_tokens import ISSUE_OWN

        action_log.refuse("shared_token_claim")
        raise HTTPException(status_code=403, detail=f"{SHARED_TOKEN_CLAIM_REFUSED} {ISSUE_OWN}")
    cap_note = ""
    if request.status in HOLDING_STATUSES and (agent := action_log.agent()):
        # in_progress on a pack somebody holds already is its holder's next step, not a taking
        pack = load_pack(_output_dir(), pack_id) or {}
        taken = str(pack.get("status") or "open") not in CLAIMABLE_STATUSES
        free = request.status == "claimed" or not taken
        held_for = clear_packs.reserved(_output_dir(), [pack_id]).get(pack_id) if free else None
        if held_for and held_for[1] != agent:
            action_log.note(reserved=held_for[0])
            if not request.take_reserved:
                action_log.refuse("pack_reserved")
                raise HTTPException(status_code=409, detail={
                    "error": f"pack {pack_id} is {clear_packs.reserved_why(*held_for)}; pick another pack. Only if a "
                             "person named this pack to you, send \"take_reserved\": true",
                    "reserved_for": held_for[1], "comparison": held_for[0]})
        if pack and not person_close.record(pack):  # one a person closed is refused below as theirs, cap or no cap
            cap_note = _past_the_pr_cap(pack_id, pack, agent, request, held=taken)
    expect = request.expect_status
    if request.status == "claimed" and not request.force:
        # A caller's expect_status may narrow the claimable set, never widen it: otherwise naming the
        # current holder's status ("claimed") would take the pack over, the same as force.
        expect = CLAIMABLE_STATUSES if expect is None else CLAIMABLE_STATUSES.intersection(expect)
    try:
        updated = set_status(
            _output_dir(),
            pack_id,
            request.status,
            request.note,
            public_base_url=public_base_url(),
            expect=expect,
            override_reason=request.override_reason,
            person=_person_by(),
        )
    except PersonClosed as exc:
        action_log.refuse("person_closed")
        raise HTTPException(status_code=403, detail=str(exc), headers=_PERSON_ONLY) from exc
    except NotApproved as exc:
        action_log.refuse("proposal_not_approved")
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"can't save the status: {public_error(exc)}") from exc
    except DirectResolveRefused as exc:
        action_log.refuse("direct_resolve_refused")
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except BulkWontfixRefused as exc:
        action_log.refuse("bulk_wontfix_refused")
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except DuplicateKeeperRefused as exc:
        action_log.refuse("duplicate_keeper_refused")
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except PackStatusConflict as exc:
        action_log.refuse("pack_held")
        raise HTTPException(status_code=409, detail={
            "error": f"pack {pack_id} is already {exc.current}; pick another pack: packs_bundle lists only "
                     "packs a claim can take",
            # the holder wrote the note
            "status": exc.current, "status_note": untrusted.block(exc.note) if exc.note else "", "status_updated_at": exc.at,
        }) from exc
    if updated is None:
        action_log.refuse("pack_not_found")
        raise HTTPException(status_code=404, detail=f"Pack {pack_id!r} not found.")
    # Retrieval reflects the new status (best-effort), sent after the response so a slow RAG
    # service never holds up the claim.
    background_tasks.add_task(refresh_pack_rag, _output_dir(), updated)
    return JSONResponse({
        "id": pack_id,
        "status": updated["status"],
        "status_note": updated["status_note"],
        "status_updated_at": updated["status_updated_at"],
        "draft_pr_url": (updated.get("repair") or {}).get("draft_pr_url"),
        "attribution": _attribution(),  # a claim is the first call: tell an agent on the shared token now (#503)
        "cap_note": cap_note,
    })


class _PackMoveRequest(BaseModel):
    owner_repo: str = Field(..., min_length=1, max_length=100, description="the scanned repo whose code the fix changes")
    reason: str = Field(..., min_length=20, max_length=1000, description="why the fix lives there")
    path: str = Field(default="", max_length=300, description="path[:line] in that repo, when you know it")


@router.post("/audit/packs/{pack_id}/move", dependencies=[Depends(_require_mutating_auth)])
def post_pack_move(pack_id: str, request: _PackMoveRequest, background_tasks: BackgroundTasks) -> JSONResponse:
    """Hand a pack to the scanned repo that owns its fix: a pack there, and this one closed as its duplicate."""
    from auditor import pack_move
    from auditor.agent_pack import PackStatusConflict, load_pack, refresh_pack_rag
    from conductor.publish import public_base_url

    # the move writes in this repo too; it is in the body, so the auth step couldn't check it (#273)
    _refuse_if_suspended(pack_move.repo_name(request.owner_repo))
    try:
        moved = pack_move.move(_output_dir(), pack_id, owner_repo=request.owner_repo, reason=request.reason,
                               path=request.path, public_base_url=public_base_url())
    except LookupError as exc:
        action_log.refuse("pack_not_found")
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PackStatusConflict as exc:
        action_log.refuse("pack_held")
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:  # MoveRefused, and a refused keeper or bulk note
        action_log.refuse("move_refused")
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    out = _output_dir()

    def _refresh(pid: str) -> None:
        try:
            refresh_pack_rag(out, load_pack(out, pid))
        except Exception:  # the move stands; the next emit re-syncs
            logger.warning("post-move RAG refresh failed for %s", pid, exc_info=True)

    for pid in (pack_id, moved["moved_to"]):
        background_tasks.add_task(_refresh, pid)
    return JSONResponse({**moved, "attribution": _attribution()})


class _PackFeedbackRequest(BaseModel):
    category: FeedbackCategory  # auditor/pack_feedback.py: one list for the route, MCP and the hand-off
    message: str = Field(..., min_length=10, max_length=2000)
    agent: str = Field(default="", max_length=100, description="who is reporting: <tool>[:<model>] (#61)")
    copied_from: str = Field(default="", max_length=300,
                             description="repo-relative path[:line] of the pattern the flagged code copies "
                                         "(needed for root_example)")
    blocked_on: str = Field(default="", max_length=300,
                            description="with blocked_on_repo: the GitHub PR or issue that unblocks the pack, as its "
                                        "URL or owner/repo#number")
    owner_repo: str = Field(default="", max_length=140,
                            description="with blocked_on_repo: the repo the fix waits on, when there is no PR or issue "
                                        "to name. For a repo scanned here, move the pack instead")
    evidence: str = Field(default="", max_length=500,
                          description="with reconsider: what the person didn't have when they closed the pack: a commit, a "
                                      "PR or issue, path:line")
    evidence_at: str = Field(default="", max_length=40,
                             description="with reconsider: when that came about (ISO date or time). Needed once they have "
                                         "said to keep it closed: it must be newer than that")


@router.post("/audit/packs/{pack_id}/feedback", dependencies=[Depends(_require_mutating_auth)])
def post_pack_feedback(pack_id: str, request: _PackFeedbackRequest) -> JSONResponse:
    """Record why an agent couldn't fix a pack (#242). Never changes the pack's status or any gate."""
    from auditor import pack_feedback, work
    from auditor.agent_pack import pack_file_path
    from conductor.publish import agent_api_base

    action_log.note(category=request.category)
    if not pack_file_path(_output_dir(), pack_id).exists():
        raise HTTPException(status_code=404, detail=f"Pack {pack_id!r} not found.")
    if request.category == "blocked_on_repo" and not (request.blocked_on.strip() or request.owner_repo.strip()):
        raise HTTPException(status_code=422, detail="blocked_on_repo needs blocked_on (the PR or issue it waits for) or "
                                                    "owner_repo. If the fix lives in a repo scanned here, move the pack "
                                                    f"there instead: POST /audit/packs/{pack_id}/move")
    if request.category == pack_feedback.DECIDED:  # whoever asks: the person's own route checks the pack's state too
        action_log.refuse("decided_by_feedback")
        raise HTTPException(status_code=403, detail="decided is a person's answer, and only they record it: point the "
                                                    f"user at {work.decision_page(agent_api_base(), pack_id)}. With "
                                                    "nobody to ask, send needs_human with the question, the options "
                                                    "and what each costs")
    if request.category == pack_feedback.RECONSIDER:
        from auditor import reconsider

        try:
            entry = reconsider.ask(_output_dir(), pack_id, message=request.message, evidence=request.evidence,
                                   evidence_at=request.evidence_at, agent=action_log.agent() or request.agent)
        except ValueError as exc:
            action_log.refuse("reconsider_refused")
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return JSONResponse({**entry, "waits_for": work.decision_page(agent_api_base(), pack_id)})
    try:
        entry = pack_feedback.record(_output_dir(), pack_id, category=request.category,
                                     message=request.message, agent=action_log.agent() or request.agent,
                                     copied_from=request.copied_from, blocked_on=request.blocked_on,
                                     owner_repo=request.owner_repo, evidence=request.evidence,
                                     evidence_at=request.evidence_at)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse({**entry, "count": len(pack_feedback.for_pack(_output_dir(), pack_id))})
