"""The merge refresh: the GitHub webhook, which checks its own signature, and the same refresh asked for by token.

On the protected list (``auditor/protected_paths.py``). ``auditor/api_app.py`` puts these routes on the app.
"""
from __future__ import annotations

import json
from typing import Any

from argus_cortex import limits as cortex_limits
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from auditor import action_log
from auditor.api_core import _require_mutating_auth

router = APIRouter()


class _MergeRefreshRequest(BaseModel):
    repo: str
    before: str = ""
    after: str = ""
    ref: str = ""
    force: bool = False  # skip debounce (still serialised behind any running job)
    sync_mirror: bool = True



def merge_scheduler() -> Any:
    """This process's merge-hook scheduler, running pack GC after each audited merge (``pack_gc.after_merge``)."""
    from auditor import pack_gc
    from auditor.merge_hook import get_scheduler

    sched = get_scheduler()
    sched.after_audit = pack_gc.after_merge
    return sched

@router.get("/audit/merge")
def merge_hook_status() -> JSONResponse:
    """Pending / running / recent lightweight merge-to-dev refreshes."""
    from auditor.merge_hook import get_scheduler

    return JSONResponse(get_scheduler().status())


@router.post("/audit/merge", status_code=202, dependencies=[Depends(_require_mutating_auth)])
def schedule_merge_refresh(request: _MergeRefreshRequest) -> JSONResponse:
    """Queue a single-repo mirror sync + diff pack/RAG refresh after a merge to ``dev``.

    Close pushes to the same repo are coalesced for ``AI_AUDIT_MERGE_DEBOUNCE_S``
    (default 900s). Distinct repos wait ``AI_AUDIT_MERGE_GLOBAL_GAP_S`` (default 120s)
    between runs. Pass ``force=true`` to skip the per-repo quiet window; it never overrides
    ``AI_AUDIT_MERGE_HOOK_ENABLED=0``.
    """
    from auditor.merge_hook import MergeEvent, merge_hook_enabled

    if not merge_hook_enabled():
        raise HTTPException(status_code=503, detail="Merge hook disabled (AI_AUDIT_MERGE_HOOK_ENABLED=0)")

    action_log.note(repo=request.repo.strip(), before=(request.before or "")[:12], after=(request.after or "")[:12],
                    force=bool(request.force))
    event = MergeEvent(
        repo=request.repo.strip(),
        before=request.before,
        after=request.after,
        ref=request.ref,
        source="api",
        force=bool(request.force),
        sync_mirror=bool(request.sync_mirror),
    )
    result = merge_scheduler().enqueue(event)
    if not result.get("accepted"):
        raise HTTPException(status_code=400, detail=result.get("reason") or "rejected")
    return JSONResponse(result, status_code=202)


# GitHub sends no webhook payload over 25 MB, so nothing it delivers is refused by this.
GITHUB_WEBHOOK_MAX_BYTES = 25 * 1024 * 1024


@router.post("/audit/hooks/github")
async def github_merge_webhook(
    request: Request,
    x_hub_signature_256: str | None = Header(default=None, alias="X-Hub-Signature-256"),
    x_github_event: str | None = Header(default=None, alias="X-GitHub-Event"),
) -> JSONResponse:
    """GitHub push webhook → debounced merge refresh when ``refs/heads/<branch>``.

    Auth: ``AI_AUDIT_MERGE_WEBHOOK_SECRET`` via ``X-Hub-Signature-256``, checked before the body is
    parsed. With the secret unset the route refuses every request (401), ``AI_AUDIT_AUTH_OPEN`` included:
    it is the one route meant to face the internet, and GitHub can't send the API token anyway
    (``POST /audit/merge`` is the token-authenticated way to schedule a refresh). The body is read only
    once the secret is known to be set, and never past ``GITHUB_WEBHOOK_MAX_BYTES`` (413).
    """
    from auditor.merge_hook import (
        merge_hook_enabled,
        merge_webhook_secret,
        parse_github_push_event,
        verify_github_signature,
    )

    secret = merge_webhook_secret()
    if not secret:
        raise HTTPException(status_code=401, detail="GitHub webhook disabled: set AI_AUDIT_MERGE_WEBHOOK_SECRET "
                                                    "(POST /audit/merge schedules a refresh with the API token)")
    try:
        body = await cortex_limits.read_body(request, GITHUB_WEBHOOK_MAX_BYTES, what="webhook body")
    except cortex_limits.TooLarge as exc:
        raise HTTPException(status_code=413, detail=str(exc), headers={"Connection": "close"}) from exc
    except cortex_limits.BadInput as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not verify_github_signature(body, x_hub_signature_256, secret):
        raise HTTPException(status_code=401, detail="Invalid GitHub webhook signature")

    if not merge_hook_enabled():
        return JSONResponse({"accepted": False, "reason": "merge hook disabled"})

    event_name = (x_github_event or "").strip().lower()
    if event_name and event_name != "push":
        return JSONResponse({"accepted": False, "reason": f"ignored event {event_name}"})

    try:
        payload = json.loads(body.decode("utf-8") or "{}")
    except ValueError as exc:  # JSONDecodeError, and UnicodeDecodeError for a non-UTF-8 body
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Webhook payload must be a JSON object")

    event = parse_github_push_event(payload)
    if event is None:
        return JSONResponse(
            {
                "accepted": False,
                "reason": "ignored (not push to configured merge branch, or missing repo)",
            }
        )

    result = merge_scheduler().enqueue(event)
    return JSONResponse(result, status_code=202 if result.get("accepted") else 200)
