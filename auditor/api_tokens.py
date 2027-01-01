"""Issuing, revoking and rotating agent tokens (#512): a person's alone, the token shown once.

On the protected list (``auditor/protected_paths.py``). ``auditor/api_app.py`` puts these routes on the app.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from auditor.api_core import _NO_STORE, _output_dir, _require_admin_auth, _require_person_auth
from auditor.api_models import answers
from auditor.api_models.agents import TokenIssued, TokenReport, TokenRotated, TokensRevoked
from auditor.routes import UI_TAG

router = APIRouter()


# ── agent tokens (#512): admin only, the token shown once ───────────────────

def _store_unwritable(exc: OSError) -> HTTPException:
    return HTTPException(status_code=503, detail=f"agent token store not writable ({type(exc).__name__}): the API needs "
                                                 "the agents directory mounted read-write (docker compose up -d --build "
                                                 "audit-api)")


class _TokenIssue(BaseModel):
    tool: str = Field(default="claude-code", min_length=1, max_length=48)
    model: str = Field(default="", max_length=80)
    scope: Literal["read", "work", "admin"] = "work"
    expires_days: float | None = Field(default=90, gt=0, le=3650)
    label: str = Field(default="", max_length=64)
    note: str = Field(default="", max_length=200)
    confirm_admin: bool = False


class _TokenRevoke(BaseModel):
    sha_prefix: str = Field(default="", max_length=64, pattern=r"^(.{8,})?$",
                            description="8 characters or more of a token's sha256; empty: not a filter")
    agent: str = Field(default="", max_length=100)
    label: str = Field(default="", max_length=64)


class _TokenRotate(BaseModel):
    grace_hours: float | None = Field(default=None, ge=0, le=720)


@router.get("/audit/agents/tokens.json", dependencies=[Depends(_require_admin_auth)], tags=[UI_TAG],
         responses=answers(TokenReport))
def get_agent_tokens_json(model: str = "", scope: str = "", label: str = "", agent: str = "") -> JSONResponse:
    """Every agent token without the token: agent, tool, model, scope, label, created, expires, last used (from the
    action log), revoked and a sha256 prefix; filtered by model, scope, label, agent. Admin only. Same as
    ``ai-audit agent-token list --json`` (that has no last use)."""
    from auditor import agent_tokens

    try:
        report = agent_tokens.report(_output_dir(), model=model, scope=scope, label=label, agent=agent)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=f"token store unreadable: {type(exc).__name__}") from exc
    return JSONResponse(report, headers=_NO_STORE)


@router.post("/audit/agents/tokens", dependencies=[Depends(_require_person_auth)], tags=[UI_TAG],
          responses=answers(TokenIssued))
def post_agent_token(body: _TokenIssue) -> JSONResponse:
    """Issue a token: returned once, with the line for that machine's Argus suite file. ``admin`` needs
    ``confirm_admin``; a scope above ``tokens.max_scope_by_model``, or ``work`` for a model not in
    ``agent_tokens.LISTED_MODELS``, is refused. Same as ``ai-audit agent-token add``."""
    from auditor import agent_tokens, trailers

    if body.scope == "admin" and not body.confirm_admin:
        raise HTTPException(status_code=422, detail="an admin token can decide and override: "
                                                    "send confirm_admin: true to issue one")
    try:
        agent = trailers.agent_id(body.tool, body.model)
        agent_tokens.check_listed(agent, body.scope)
        token = agent_tokens.add(agent, body.scope, expires_days=body.expires_days, note=body.note.strip(),
                                 label=body.label, by="api")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        raise _store_unwritable(exc) from exc
    var = agent_tokens.suite_var(agent, body.scope)
    return JSONResponse({
        "token": token, "sha256": agent_tokens.digest(token)[:agent_tokens.SHA_SHOWN], "agent": agent,
        "scope": body.scope, "label": body.label.strip(), "suite_var": var, "suite_line": f"{var}={token}",
        "suite_file": agent_tokens.suite_file(agent),
        "shown_once": "This is the only time the token is shown: the store keeps its sha256.",
    }, headers=_NO_STORE)


@router.post("/audit/agents/tokens/revoke", dependencies=[Depends(_require_person_auth)], tags=[UI_TAG],
          responses=answers(TokensRevoked))
def post_agent_token_revoke(body: _TokenRevoke) -> JSONResponse:
    """Revoke every live token matching all the filters given: a sha256 prefix (8+), an agent, a label (a
    machine). Refused from the next request on. Same as ``ai-audit agent-token revoke``."""
    from auditor import agent_tokens

    try:
        shas = agent_tokens.revoke_matching(agent=body.agent.strip(), sha_prefix=body.sha_prefix,
                                            label=body.label.strip(), by="api")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        raise _store_unwritable(exc) from exc
    return JSONResponse({"revoked": shas, "count": len(shas)})


@router.post("/audit/agents/tokens/{sha_prefix}/rotate", dependencies=[Depends(_require_person_auth)], tags=[UI_TAG],
          responses=answers(TokenRotated))
def post_agent_token_rotate(sha_prefix: str, body: _TokenRotate | None = None) -> JSONResponse:
    """Issue a replacement (same agent, scope, label, expiry length), returned once with its suite file line; the
    old token keeps working for ``grace_hours`` (default ``tokens.rotate_grace_hours``). Same as
    ``ai-audit agent-token rotate``."""
    from auditor import agent_tokens

    try:
        token, new = agent_tokens.rotate(sha_prefix, grace_hours=(body.grace_hours if body else None), by="api")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        raise _store_unwritable(exc) from exc
    var = agent_tokens.suite_var(new["agent"], new["scope"])
    return JSONResponse({**new, "token": token, "suite_var": var, "suite_line": f"{var}={token}",
                         "suite_file": agent_tokens.suite_file(new["agent"]),
                         "shown_once": "This is the only time the token is shown: the store keeps its sha256."},
                        headers=_NO_STORE)
