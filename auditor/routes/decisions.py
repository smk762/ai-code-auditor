"""Decisions: the packs agents refused, which wait for a person (``auditor/pack_decisions.py``, ``/ui/decisions``).

The reads are open, as every pack's are. The two writes are a person's alone: ``api_app`` passes the person check in
and ``api_core.PERSON_ROUTES`` lists both.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from auditor import action_log, pack_decisions
from auditor.api_models import answers
from auditor.api_models.decisions import DecisionItem, DecisionQueue, SavedDecision, WithdrawnDecision
from auditor.public_errors import public_error
from auditor.routes import UI_TAG, output_dir


class DecisionRequest(BaseModel):
    answer: pack_decisions.Answer
    note: str = Field(max_length=2000, description="which way to fix it, or why not to")
    version: str = Field(max_length=64, description="the pack's `version` as it was read: an older one is refused")


def _told(call: Callable[[], Any]) -> Any:
    """What *call* answers, or its refusal as the status a caller can act on."""
    try:
        return call()
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except pack_decisions.Unreadable as exc:
        raise HTTPException(status_code=503, detail=f"What waits for a decision is unknown: {public_error(exc)}") from exc


def build_router(*, person_auth: Callable[..., Any]) -> APIRouter:
    router = APIRouter(tags=[UI_TAG])

    @router.get("/audit/decisions.json", responses=answers(DecisionQueue))
    def get_decisions_json(repo: str = Query(default="", max_length=200, description="omit: every repo"),
                           out_dir: str = Depends(output_dir)) -> JSONResponse:
        """The packs that wait for a person's decision, most severe and longest waiting first, and the last answers."""
        return JSONResponse(_told(lambda: pack_decisions.queue(out_dir, repo.strip())))

    @router.get("/audit/packs/{pack_id}/decision", responses=answers(DecisionItem))
    def get_pack_decision(pack_id: str, out_dir: str = Depends(output_dir)) -> JSONResponse:
        """One pack to decide on: the finding, every report on it, packs near it, and its answer if it has one."""
        from conductor.publish import public_base_url

        return JSONResponse(_told(lambda: pack_decisions.item(out_dir, pack_id, link_base=public_base_url())))

    @router.post("/audit/packs/{pack_id}/decision", dependencies=[Depends(person_auth)], responses=answers(SavedDecision))
    def post_pack_decision(pack_id: str, body: DecisionRequest, background_tasks: BackgroundTasks,
                           out_dir: str = Depends(output_dir)) -> JSONResponse:
        """A person's answer: fix it, not a defect, or leave it. A 409 says why the pack takes none now."""
        from conductor.publish import public_base_url

        action_log.note(answer=body.answer)
        return _changed(out_dir, pack_id, background_tasks, lambda: pack_decisions.answer(
            out_dir, pack_id, answer=body.answer, note=body.note, by=action_log.caller() or "person",
            version=body.version, public_base_url=public_base_url()))

    @router.delete("/audit/packs/{pack_id}/decision", dependencies=[Depends(person_auth)],
                   responses=answers(WithdrawnDecision))
    def delete_pack_decision(pack_id: str, background_tasks: BackgroundTasks,
                             out_dir: str = Depends(output_dir)) -> JSONResponse:
        """Take an answer back, while nothing has acted on it: the pack waits for a person again."""
        from conductor.publish import public_base_url

        return _changed(out_dir, pack_id, background_tasks, lambda: pack_decisions.undo(
            out_dir, pack_id, by=action_log.caller() or "person", public_base_url=public_base_url()))

    return router


def _changed(out_dir: str, pack_id: str, background_tasks: BackgroundTasks, write: Callable[[], dict[str, Any]]) -> JSONResponse:
    """Run *write*, and index the pack's new status for search after the answer."""
    from auditor.agent_pack import PackStatusConflict, load_pack, refresh_pack_rag

    try:
        saved = _told(write)
    except (pack_decisions.NotWaiting, PackStatusConflict) as exc:
        action_log.refuse("not_waiting")
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:  # a bad note, a bulk or keeper refusal
        action_log.refuse("decision_refused")
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except pack_decisions.HalfSaved as exc:
        raise HTTPException(status_code=503, detail=public_error(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"can't write the answer: {type(exc).__name__}") from exc
    background_tasks.add_task(refresh_pack_rag, out_dir, load_pack(out_dir, pack_id))
    return JSONResponse(saved)
