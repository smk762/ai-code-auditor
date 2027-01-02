"""The API's app object, its middleware, and who may call what: every check on a request's credential.

``auditor/api_app.py`` puts the routes on ``app``; the protected routes are in the ``api_*`` modules beside this one and
the ordinary ones in ``audit_api``. Each module takes the auth dependencies from here, so there is one of each.

On the protected list (``auditor/protected_paths.py``): a change here can decide whose write is taken.
"""
from __future__ import annotations

import hmac
import logging
import os
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from typing import TYPE_CHECKING, Any, get_args

from argus_cortex.server import env_flag
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel

from auditor import action_log
from auditor.config import load_ecosystem_config

if TYPE_CHECKING:
    from auditor.agent_tokens import Grant

logger = logging.getLogger(__name__)

try:
    _VERSION = _pkg_version("ai-code-auditor")  # the release, in /openapi.json
except PackageNotFoundError:  # a source tree that was never installed
    _VERSION = "0+unknown"


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Queue again the pre-merge audits the last stop cut (#1871). Best effort: the API starts whatever the log holds."""
    from auditor import pr_audit, validation_progress

    try:
        validation_progress.forget_runs(_output_dir())
    except Exception:
        logger.warning("the validations the last stop cut still count as running", exc_info=True)
    try:
        if again := pr_audit.resume(_output_dir()):
            logger.info("pre-merge audits queued again after a restart: %s", ", ".join(f"{r}#{n}" for r, n in again))
    except Exception:
        logger.warning("pre-merge audits not queued again after a restart", exc_info=True)
    yield


app = FastAPI(title="ai-code-auditor API", version=_VERSION, lifespan=_lifespan)
app.state.output_dir = lambda: _output_dir()  # what the web app's read routes read it through (auditor/routes)


# ── slow-request monitor ─────────────────────────────────────────────────────
# Every request over AI_AUDIT_SLOW_REQUEST_MS is logged and counted per route, and /audit/health
# reports the counts, so a hot path that degrades shows up without someone noticing a stall.
# Routes that are slow by design (they run test suites, start jobs or stream) are exempt.
# /mcp wraps those routes (its tool calls are timed again under their own route), so it is exempt too.
# /audit/actions/refresh and /audit/cost/refresh wait on the child process that builds the stored records or the cost
# report: none of that time is in this process.
SLOW_BY_DESIGN = frozenset({"/audit/validate_patch", "/audit/runs/{run_id}/stream", "/mcp", "/audit/actions/refresh",
                            "/audit/cost/refresh"})
_slow_lock = threading.Lock()
_slow_requests: dict[str, dict[str, Any]] = {}


def _slow_threshold_ms() -> float:
    try:
        return float(os.getenv("AI_AUDIT_SLOW_REQUEST_MS", "1000"))
    except ValueError:
        return 1000.0


@app.middleware("http")
async def _time_requests(request: Request, call_next):
    started = time.perf_counter()
    response = await call_next(request)
    ms = (time.perf_counter() - started) * 1000
    route = getattr(request.scope.get("route"), "path", None) or "(unmatched)"
    if ms >= _slow_threshold_ms() and route not in SLOW_BY_DESIGN:
        logger.warning("slow request: %s %s took %.0f ms", request.method, route, ms)
        key = f"{request.method} {route}"
        with _slow_lock:
            s = _slow_requests.setdefault(key, {"count": 0, "max_ms": 0.0, "last_ms": 0.0, "last_at": ""})
            s["count"] += 1
            s["max_ms"] = round(max(s["max_ms"], ms))
            s["last_ms"] = round(ms)
            s["last_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return response


# ── revalidate what a person opens ───────────────────────────────────────────
# The HTML files served here (the generated reports and the old topology map) change under one address. With only an
# etag and last-modified a browser may keep its copy, so they are sent `no-cache`: it asks each time, and gets the file
# again (a FileResponse never answers 304). A route that sets its own Cache-Control keeps it. The web app's pages are
# its own server's.
REVALIDATE = "no-cache"


@app.middleware("http")
async def _revalidate_html(request: Request, call_next):
    response = await call_next(request)
    if "cache-control" not in response.headers and response.headers.get("content-type", "").startswith("text/html"):
        response.headers["Cache-Control"] = REVALIDATE
    return response


def _route_template(request: Request) -> str:
    """The route's template, never the raw path (which carries whatever the caller put in it). Plain
    Starlette routes such as /mcp don't set ``scope["route"]``, so they are matched here."""
    if path := getattr(request.scope.get("route"), "path", None):
        return path
    from starlette.routing import Match

    for r in request.app.routes:
        if r.matches(request.scope)[0] == Match.FULL and getattr(r, "path", None):
            return r.path
    return "(unmatched)"


def _declared_fields(route: object) -> frozenset[str]:
    """Every field name the route declares: its path, query, header and body parameters and, walking the body
    models' annotations, their fields at any depth. A validation ``loc`` part outside this set is a key the
    caller chose (``action_log.invalid_fields``)."""
    names: set[str] = set()
    seen: set[type] = set()

    def walk(tp: object) -> None:
        if isinstance(tp, type) and issubclass(tp, BaseModel):
            if tp in seen:
                return
            seen.add(tp)
            for name, f in tp.model_fields.items():
                names.add(name)
                if f.alias:
                    names.add(f.alias)
                walk(f.annotation)
        for arg in get_args(tp):
            walk(arg)

    dep = getattr(route, "dependant", None)
    stack = [dep] if dep is not None else []
    while stack:
        d = stack.pop()
        stack.extend(d.dependencies)
        for group in (d.path_params, d.query_params, d.header_params, d.cookie_params, d.body_params):
            for f in group:
                names.update({f.name, f.alias})
                walk(f.field_info.annotation)
    return frozenset(n for n in names if n)


# A body or query the route's model rejects, logged before FastAPI answers it.
@app.exception_handler(RequestValidationError)
async def _log_invalid_request(request: Request, exc: RequestValidationError):
    """A body or query the route's model rejects: logged as ``invalid_request`` with the failing fields, then
    answered exactly as FastAPI would."""
    action_log.refuse("invalid_request")
    action_log.note(invalid=action_log.invalid_fields(exc.errors(), _declared_fields(request.scope.get("route"))))
    return await request_validation_exception_handler(request, exc)


# ── action log (#269) ────────────────────────────────────────────────────────
# One append-only line per write request, refused ones included (auditor/action_log.py). Added after the
# timer, so it is the outer middleware and sees every status, a crash's 500 too.
@app.middleware("http")
async def _log_actions(request: Request, call_next):
    if request.method in action_log.READ_METHODS:
        return await call_next(request)
    rid, token = action_log.new_request()
    started = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        response.headers["X-Request-Id"] = rid
        return response
    finally:
        cur = action_log.current() or {}
        action_log.close_refusal(cur, status)
        action_log.end_request(token)
        action_log.append(action_log.entry(
            method=request.method, route=_route_template(request),
            path_params=dict(request.path_params or {}), caller=cur.get("caller", ""),
            client_host=request.client.host if request.client else None, status=status,
            ms=(time.perf_counter() - started) * 1000, rid=rid, token_sha=cur.get("token_sha", ""),
            changes=cur.get("changes"), origin=request.headers.get(action_log.ORIGIN_HEADER),
            session=request.headers.get(action_log.SESSION_HEADER), ua=request.headers.get("user-agent"),
            detail=cur.get("detail")), _output_dir())


def slow_requests() -> dict[str, dict[str, Any]]:
    """Requests over the threshold since the server started, per ``METHOD /route``."""
    with _slow_lock:
        return {k: dict(v) for k, v in sorted(_slow_requests.items())}


# Off by default. On, the shared token is refused on the agent work routes (claim/status, feedback,
# validate_patch, a cycle proposal), so only agent tokens use them. The work page's and the pack loop's own calls
# there still send the shared token, so it stays off until they have moved too (#270). Taking a pack (a claim or
# in_progress) is refused to the shared token whatever this says: set_agent_pack_status, HOLDING_STATUSES.
# Read once, at startup: a value that is neither on nor off stops the API there, naming the variable. Read per request,
# a typo would either leave the protection off without a word or answer 500 on every work route (#952).
REFUSE_SHARED_ON_WORK_ROUTES = "AI_AUDIT_REFUSE_SHARED_TOKEN_ON_WORK_ROUTES"
app.state.refuse_shared_on_work_routes = env_flag(REFUSE_SHARED_ON_WORK_ROUTES)


def _secret_equal(given: str, expected: str) -> bool:
    """Constant-time compare, so response time doesn't leak how much of a secret matched."""
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


def _require_mutating_auth(
    request: Request,
    authorization: str | None = Header(default=None),
    x_auth_code: str | None = Header(default=None, alias="X-Auth-Code"),
    x_api_token: str | None = Header(default=None, alias="X-API-Token"),
) -> None:
    """The write routes' dependency: ``_check_mutating_auth`` for this request's method and route."""
    _check_mutating_auth(authorization, x_auth_code, x_api_token,
                         method=request.method, route=_route_template(request), repo=_path_repo(request))
    _refuse_other_agent(request.headers.get("X-Audit-Agent"))  # agent_tokens.AGENT_HEADER


def _refuse_other_agent(declared: str | None) -> None:
    """403 when an agent's write says it is one agent (``X-Audit-Agent``) and its token is another's: a settings file
    or MCP header serves every model a person runs, so work was credited to whichever model's token it held. Read
    from the token, never from the header, which only ever refuses. Nothing sent, or a person's or the host jobs'
    token: no check."""
    from auditor import agent_tokens, trailers

    who = action_log.agent()
    if not who or declared is None:
        return
    said = trailers.parse_agent(declared)
    if said and said == trailers.parse_agent(who):
        return
    action_log.refuse("agent_mismatch")
    if ":" not in said:  # the hand-off's placeholder, a bare model name or a blank: the token may well be the right one
        raise HTTPException(status_code=403, detail=(
            f"{agent_tokens.AGENT_HEADER} doesn't name an agent (<tool>:<model>): nothing was changed. This token is "
            f"{who}'s. If that is the model you are running as, send that id in {agent_tokens.AGENT_HEADER}; if not, send "
            f"your own model's token and id. {agent_tokens.SAME_COMMAND}"))
    raise HTTPException(status_code=403, detail=(
        f"{agent_tokens.AGENT_HEADER} says {said}, but this token is {who}'s: nothing was changed. Send the token of the "
        f"model you are running as. {agent_tokens.SAME_COMMAND}"))


# On a refusal of an agent's token that a person's gets past (a person's route, a scope, a suspension): the web app
# forgets that token and asks for a person's (web/src/lib/api.ts). A 401 would read as a bad token, and this one is
# good, only not a person's.
_PERSON_ONLY = {"X-Person-Only": "1"}


def _person_by() -> str:
    """Who this request is, when it carries a person's own credential (as :func:`_require_person_auth` takes), else "".
    An API left open for local dev names no person."""
    who = action_log.caller()
    return who if who in ("token", "auth_code", "jwt") and not action_log.agent() else ""


def _agent_grant(x_api_token: str | None) -> Grant | None:
    """The grant of the agent token given, None when it is no agent's; 401 for one that may not act."""
    from auditor import agent_tokens

    try:
        return agent_tokens.resolve(x_api_token or "")
    except agent_tokens.TokenRefused as exc:
        action_log.refuse("token_refused")
        raise HTTPException(status_code=401, detail=str(exc)) from exc


def _require_person_auth(
    request: Request,
    _auth: None = Depends(_require_mutating_auth),
    x_api_token: str | None = Header(default=None, alias="X-API-Token"),
) -> None:
    """A person only: the shared token, an auth code or an admin JWT. Every agent token is refused, an admin one
    included. For a person's own decisions (``PERSON_ROUTES``): a harm label (#546), agent token management, a
    timeout circuit clear, a credit reading and an extraction decision. Builds on ``_require_mutating_auth``."""
    grant = _agent_grant(x_api_token)
    if grant is not None or action_log.agent():
        action_log.refuse("agent_not_person")
        who = grant.agent if grant is not None else action_log.agent()
        raise HTTPException(status_code=403, detail=f"{who}'s token can't call {request.method} "
                                                    f"{_route_template(request)}: only a person does (the shared "
                                                    "token or an admin login)", headers=_PERSON_ONLY)


def _is_person(request: Request) -> bool:
    """Whether *request* carries a credential :func:`_require_person_auth` would take. For the open reads that tell a
    person more; nothing is refused or logged, so anything else, an unreadable token store included, is False. An API
    left open for local dev (``AI_AUDIT_AUTH_OPEN``) takes writes from anyone, which names no person."""
    from auditor import agent_tokens
    from auditor.auth import verify_jwt_token

    given = request.headers.get("x-api-token", "").strip()
    shared = os.getenv("AI_AUDIT_API_TOKEN", "").strip()
    if shared and _secret_equal(given, shared):
        return True
    try:
        if agent_tokens.resolve(given) is not None:
            return False
        cfg = load_ecosystem_config()
        code = os.getenv(cfg.auth_code_env or "AI_AUDIT_AUTH_CODE", "") if cfg.auth_mode else ""
        if code and _secret_equal(request.headers.get("x-auth-code", ""), code):
            return True
        scheme, _, bearer = request.headers.get("authorization", "").strip().partition(" ")
        return scheme.lower() == "bearer" and "admin" in verify_jwt_token(bearer.strip()).roles
    except Exception:  # a refused or bad credential, or a store that can't be read: the public answer, not an error
        logger.debug("a read's credential was not taken for a person's", exc_info=True)
        return False


app.state.is_person = _is_person  # what auditor.routes.person reads it through


# Routes only a person calls: every agent token is refused, admin scope included (_require_person_auth; the grant
# routes do the same through _require_person). test_audit_api_person_routes checks each one refuses an admin token.
PERSON_ROUTES = frozenset({
    ("POST", "/audit/trust/harm-labels"),
    ("POST", "/audit/introduced-labels"),
    ("POST", "/audit/agents/tokens"),
    ("POST", "/audit/agents/tokens/revoke"),
    ("POST", "/audit/agents/tokens/{sha_prefix}/rotate"),
    ("POST", "/audit/validate/circuits/clear"),
    ("POST", "/audit/usage/credit"),
    ("POST", "/audit/extraction/{candidate_id}/decision"),
    ("DELETE", "/audit/extraction/{candidate_id}/decision"),
    ("POST", "/audit/autonomy/grants"),
    ("POST", "/audit/autonomy/grants/{grant_id}/revoke"),
    ("POST", "/audit/autonomy/tag-grants"),
    ("POST", "/audit/autonomy/tag-grants/{grant_id}/revoke"),
    ("POST", "/audit/chancellor/defer"),
    ("POST", "/audit/chancellor/reject"),
    ("POST", "/audit/landing/hold"),
    ("POST", "/audit/packs/{pack_id}/decision"),
    ("DELETE", "/audit/packs/{pack_id}/decision"),
})


def _path_repo(request: Request) -> str:
    """The repo a route's ``pack_id`` belongs to, or "" (unknown) when it names none."""
    pid = (request.path_params or {}).get("pack_id")
    if not pid:
        return ""
    from auditor.agent_pack import load_pack

    try:
        return str(((load_pack(_output_dir(), str(pid)) or {}).get("repo") or {}).get("name") or "")
    except Exception:  # an unreadable pack is the route's error to give; here the repo is unknown
        logger.info("suspension check: could not read pack %s's repo", pid, exc_info=True)
        return ""


def _refuse_if_suspended(repo: str = "") -> None:
    """423 for a per-agent token's write while a suspension covers its agent and repo (#273). The shared
    token (a person) and reads are never refused. An unknown repo is covered only by an every-repo one."""
    from auditor import suspension

    who = action_log.agent()
    if who and (sus := suspension.covering(repo, "", who, output_dir=_output_dir())):
        action_log.refuse("suspended")
        raise HTTPException(status_code=423, detail=f"autonomy is suspended for {who}"
                                                    f"{' in ' + repo if repo else ''} ({sus['id']}): {sus['reason']}",
                            headers=_PERSON_ONLY)


def _check_mutating_auth(
    authorization: str | None = None,
    x_auth_code: str | None = None,
    x_api_token: str | None = None,
    *,
    method: str = "",
    route: str = "",
    repo: str = "",
) -> None:
    """Gate write endpoints (git mutate, validate_patch, run, ingest, cancel).

    Accepts Bearer JWT (admin), ``X-Auth-Code``, ``X-API-Token`` (the shared token or an agent's).
    With nothing configured (no ``AI_AUDIT_AUTH_MODE``, ``AI_AUDIT_API_TOKEN`` or agent tokens) every
    write is refused, unless ``AI_AUDIT_AUTH_OPEN=1`` opts a local dev API into taking them unauthenticated:
    a token that went missing must not open the write routes.
    """
    from auditor import agent_tokens

    cfg = load_ecosystem_config()
    api_token = os.getenv("AI_AUDIT_API_TOKEN", "").strip()
    if not cfg.auth_mode and not api_token and not agent_tokens.configured():
        if os.getenv("AI_AUDIT_AUTH_OPEN", "").strip().lower() in ("1", "true", "yes"):
            action_log.set_caller("open")
            return
        action_log.refuse("no_auth_configured")
        raise HTTPException(status_code=401, detail="Writes need auth, and none is configured: set "
                                                    "AI_AUDIT_API_TOKEN (or AI_AUDIT_AUTH_OPEN=1 for a local dev API).")

    if api_token and _secret_equal((x_api_token or "").strip(), api_token):
        # the shared token: people and the CLI, admin until it is retired (#270). Logged as caller "token", apart
        # from every agent token's "agent:<id>".
        action_log.set_caller("token")
        if (method, route) in agent_tokens.WORK_ROUTES and app.state.refuse_shared_on_work_routes:
            action_log.refuse("shared_token_on_work_route")
            raise HTTPException(status_code=403, detail=f"{method} {route} takes an agent's own token "
                                                        f"(AI_AUDIT_AGENT_TOKEN), not the shared one")
        return

    # A per-agent token (#270): the server decides who the agent is and what it may call.
    try:
        grant = agent_tokens.resolve(x_api_token or "")
    except agent_tokens.TokenRefused as exc:
        action_log.refuse("token_refused")
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    if grant is not None and agent_tokens.is_job(grant.agent):
        # The host's own jobs (#310): logged apart from the shared token, but never an agent, so nothing they
        # validate or merge is credited to anyone, and no suspension (an agent's) applies.
        action_log.set_caller(f"job:{grant.agent}", scope=grant.scope, token_sha=grant.sha)
        if not agent_tokens.allows(grant, method, route):
            action_log.refuse("scope_denied")
            raise HTTPException(status_code=403, detail=f"the host jobs' token doesn't allow {method} {route}")
        return
    if grant is not None:
        action_log.set_caller(f"agent:{grant.agent}", agent=grant.agent, scope=grant.scope, token_sha=grant.sha)
        if not agent_tokens.allows(grant, method, route):
            action_log.refuse("scope_denied")
            raise HTTPException(status_code=403, detail=f"{grant.agent}'s token has scope {grant.scope!r}, "
                                                        f"which doesn't allow {method} {route}", headers=_PERSON_ONLY)
        _refuse_if_suspended(repo)
        return

    if cfg.auth_mode:
        expected_env = cfg.auth_code_env or "AI_AUDIT_AUTH_CODE"
        expected = os.getenv(expected_env, "")
        if expected and _secret_equal(x_auth_code or "", expected):
            action_log.set_caller("auth_code")
            return

    bearer = (authorization or "").strip()
    if bearer.lower().startswith("bearer "):
        token = bearer[7:].strip()
        if token:
            try:
                from auditor.auth import enforce_role

                enforce_role(token, "admin", "api:mutating")
                action_log.set_caller("jwt")
                return
            except PermissionError as exc:
                action_log.refuse("jwt_refused")
                raise HTTPException(status_code=401, detail="Invalid or unauthorized JWT") from exc

    action_log.refuse("no_credentials")
    raise HTTPException(
        status_code=401,
        detail="Mutating endpoint requires X-API-Token, X-Auth-Code, or Bearer admin JWT",
    )


def _output_dir() -> str:
    try:
        return load_ecosystem_config().output_dir
    except Exception:  # any config error falls back to the default reports dir
        from auditor.profile import active

        if active() is not None:
            raise  # an audit profile's API never falls back to the suite's reports (auditor/profile.py)
        return "reports"


def _require_admin_auth(
    _auth: None = Depends(_require_mutating_auth),
    x_api_token: str | None = Header(default=None, alias="X-API-Token"),
) -> None:
    """The token list: a person (the shared token, an auth code, an admin JWT) or an ``admin`` agent token (issuing,
    revoking and rotating are a person's only: ``_require_person_auth``). A ``work`` or ``read`` token gets 403, no credentials 401. Builds on ``_require_mutating_auth``
    (which already refuses a non-admin agent token here: no token route is a work route) and checks the scope again."""
    grant = _agent_grant(x_api_token)
    if grant is not None and grant.scope != "admin":
        action_log.refuse("scope_denied")
        raise HTTPException(status_code=403, detail=f"{grant.agent}'s token has scope {grant.scope!r}; "
                                                    "the token list needs admin")


_NO_STORE = {"Cache-Control": "no-store"}


def _attribution() -> dict[str, str]:
    """Who the server credits for this request (#503): the per-agent token's agent, or "" with a warning. An
    agent can't tell from its side which token its connection (an MCP header, say) carries, and a run made with
    the shared token never counts toward merge trust, so every work-route answer says which it was."""
    agent = action_log.agent()
    if agent:
        return {"agent": agent}
    caller = (action_log.current() or {}).get("caller") or "none"
    if caller.startswith("job:"):  # the host's own jobs (#310): rightly credit nobody, so no advice to switch
        return {"agent": "", "caller": caller, "warning": JOB_NO_AGENT_NOTE}
    return {"agent": "", "caller": caller, "warning": NO_AGENT_WARNING}


JOB_NO_AGENT_NOTE = ("the host jobs' own token (AI_AUDIT_JOB_TOKEN, #310): it credits no agent by design, so nothing this "
                     "run proves counts toward any agent's merge trust.")
NO_AGENT_WARNING = ("this request carried no per-agent token (the shared AI_AUDIT_API_TOKEN, or none), so no agent "
                    "is credited: a validate_patch run made this way never counts toward merge trust and "
                    "/audit/autonomy/decide answers agent \"unknown\" for its PR. Send your own "
                    "AI_AUDIT_AGENT_TOKEN as X-API-Token (on an MCP connection, in its headers).")


def _require_person(
    _auth: None = Depends(_require_mutating_auth),
    x_api_token: str | None = Header(default=None, alias="X-API-Token"),
    authorization: str | None = Header(default=None),
) -> str:
    """A person only (the shared token, an auth code, an admin JWT): every agent token is refused, admin included,
    so no agent can grant itself anything. Returns the person the credential names: an admin JWT's subject, or ""
    for the shared token and an auth code, which name nobody."""
    grant = _agent_grant(x_api_token)
    if grant is not None or action_log.agent():
        action_log.refuse("agent_not_person")
        raise HTTPException(status_code=403, detail="merge and tag grants are a person's: no agent token may add or "
                                                    "revoke one (admin included); use the shared token or an admin JWT",
                            headers=_PERSON_ONLY)
    if action_log.caller() != "jwt":
        return ""
    from auditor.auth import verify_jwt_token

    return verify_jwt_token((authorization or "").strip()[7:].strip()).subject  # verified by _require_mutating_auth


# What the contract (auditor/ui_contract.py) reads each route's credentials from.
app.state.write_auth = _require_mutating_auth
app.state.person_auth = frozenset({_require_person_auth, _require_person})
