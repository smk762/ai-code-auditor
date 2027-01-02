"""FastAPI service exposing the ai-code-auditor as a submit-poll HTTP API.

It serves no pages: those are the web app's (``web/``), and their old addresses here lead to it
(``auditor/routes/moved.py``). The routes the app reads are in ``auditor/routes``, their shapes in ``auditor/api_models``
and ``web/openapi.json``; the list below is the rest.

Endpoints
---------
GET  /audit/health                    Liveness, the active run, slow requests
POST /audit/run                       Start a new audit run; returns {run_id} immediately (capped: scan.api_run_max_hours)
GET  /audit/runs                      List recent runs from PostgreSQL (newest first)
GET  /audit/runs/{run_id}             Poll run status and aggregate results (live metadata mid-run)
GET  /audit/runs/{run_id}/repos       Per-repo rows (status, errors) updated during the run
GET  /audit/runs/{run_id}/stream      SSE: snapshot events until the run leaves pending/running
POST /audit/runs/{run_id}/cancel      Stop an in-flight run (pending/running); idempotent if cancelled
DELETE /audit/runs/{run_id}           Remove a finished run and related DB rows (not while active)
GET  /audit/reports/{run_id}          Return combined markdown report for a completed run
GET  /audit/topology                  Redirect to /ui/topology (generated HTML: /audit/topology/legacy)
GET  /audit/topology.json             Return the latest service topology JSON sidecar
GET  /audit/summary.json             Landing-page headline numbers (last run, findings, packs, spend, PRs) and what needs attention
GET  /audit/usage/<section>.json     One page's part of it: budget, burn, lanes or models (the last two: ?range=)
GET  /audit/usage/forecast.json      Scheduled paid runs in the next 7 days against the caps they draw on
POST /audit/usage/credit             Record a provider account's prepaid-credit reading (a person only: no agent token)
POST /audit/agents/tokens            Issue an agent token, shown once with its suite file line (a person only)
POST /audit/agents/tokens/revoke     Revoke by sha256 prefix, agent or label (a person only)
POST /audit/agents/tokens/{sha}/rotate  Replace a token; the old one stops after the grace period (a person only)
GET  /audit/dropped-findings.json    Candidates the newest scan dropped, per repo, stage and reason (#166)
GET  /audit/work/queue.json           One page of packs, a repo's or every repo's (?repo=&show=&kind=&severity=&q=&cls=&layer=&sort=&limit=&offset=), counts and the next to hand over
GET  /audit/work/history.json         A repo's closures per week and nightly backlog (?repo=)
GET  /audit/work/pack.json            One pack's row and its brief as HTML (?id=)
GET  /audit/work/handoff              Agent instructions for chosen packs (?ids=[&repo=][&format=text][&loop=1]): what the work and findings pages copy
GET  /audit/work/clear-packs          The clear-packs loop for an interactive agent (?severity=&count=&repo=[&format=text]): MCP prompt clear_packs
GET  /audit/work/triage               The tasks worth a daytime session, per repo: urgent packs, files with many, a person's (?repo=&kind=&limit=&offset=)
GET  /audit/work/next                 The next pack an interactive agent takes in a repo (?repo=&severity=&skip=), its brief and what is left; claims nothing
POST /audit/wiki/{repo}/regenerate   Rebuild stale (or all, force=1) pages + publish (auth); GET /audit/wiki/refresh
POST /audit/wiki/{repo}/ask           Answer a question from the repo's wiki + notes, cited (auth; ask lane)
GET  /audit/night/provider-errors.json  Errors the pack loop's sessions ended in, per provider, with first-seen dates
GET  /audit/architecture/violations.json  Architecture-rule violations and their packs (?rule=&repo=&limit=&offset=)
GET  /audit/architecture/patterns.json  Usage patterns that could be standardised
GET  /audit/extraction.json           Extraction candidates without their copies (?view=open|approved|dismissed&repo=&limit=&offset=)
GET  /audit/extraction/{id}           One candidate: its copies, why it was proposed, its decision and pack
POST /audit/extraction/{id}/decision  Approve or dismiss an extraction candidate (writes its pack; a person only)
DELETE /audit/extraction/{id}/decision  Withdraw that decision (a person only)
POST /audit/cycles/{id}/decision      Approve (with a note on what to move) or dismiss a module cycle (auth)
DELETE /audit/cycles/{id}/decision    Withdraw that decision (auth)
POST /audit/cycles/{id}/proposal      Store an agent's proposed fix for a cycle; decides nothing (auth)
GET  /audit/cycles/{id}/proposal      One cycle's imports, edges_key, decision and stored proposal
GET  /audit/cycles/{id}/handoff       The instruction asking an agent to propose a fix (?agent=[&format=text])
GET  /audit/cycles.json               Cycles and where each one's agent proposal stands (?repo=, ?proposal=)
GET  /audit/runs.json                 All pipelines' runs + facets (pipeline, status filters)
GET  /audit/runs/{run_id}/summary.json  Run summary with findings delta vs the previous run
GET  /audit/findings.json             Filtered findings + severity × repo matrix for a run
GET  /audit/findings/list.json        One page of the same, without the history (the web app's list)
GET  /audit/findings/trends.json      Findings per repo and severity after each of the last runs
GET  /audit/findings/wontfix.json     Findings closed as wontfix as of a run, each with its reason
GET  /audit/findings/{id}/detail.json  One finding: run, pack, wiki pages, and itself in the runs before and since
POST /audit/packs/gc                 Close stale finding packs as obsolete (auth; dry run unless ?dry_run=0)
GET  /audit/trust/eval.json           Reliability gates and the epic's exit criteria (#63)
GET  /audit/trust/policy.json         The trust policy, built from what the code loads (#546); each item names its source
GET  /audit/trust/ranks.json          Where each agent stands per tier (#546): rank and why, the run toward the next, what
                                     broke the last, unlocks, prior, cost beside it, recent merges (?agent=&tier=)
GET  /audit/trust/tagging.json        What the tag route would do next per granted repo and level, or why not (#608; cached)
GET  /audit/trust/comparisons.json    The hash-split comparisons' paired report (#546 task 6); informs a person, moves no rank
GET  /audit/trust/finders.json        What each model of the finders mix found, per model and per pair (#1636); moves no rank
GET  /audit/trust/comparisons/assign  Which comparison and arm a pack falls in, and why (?pack=)
POST /audit/trust/comparisons/refresh  Rebuild the stored comparisons report in a child process (auth; 409 while one runs)
GET  /audit/trust/{units,headline,history,evidence,activity,gates}.json  Parts of trust.json, ranks.json and eval.json, as the
                                     trust pages show them (auditor/ui_trust.py); also trust/tagging/state.json
GET  /audit/trust/policy/{rules,merge,tag}.json  Parts of policy.json, the same way
GET  /audit/trust/harness-changes.json  Harness change log (#223): each change, its metric and verdict (?state=&limit=&offset=)
GET  /audit/actions.json             Write requests and refusals per route per day, from the action log (#269)
GET  /audit/actions/records.json     The action record (#546): each agent action with model, tier, outcome, tokens,
                                     backed cost (agent, model, tier, action_type, repo, since, until, limit, offset;
                                     group_by= for summary rows)
GET  /audit/actions/summary.json     The action record grouped (group_by=, default action_type,model,tier)
POST /audit/actions/refresh          Rebuild the stored action record and agent usage in a child process (auth; 409 while
                                     one runs). The GETs serve what the nightly run, the pack loop or this wrote
POST /audit/cost/refresh             Rebuild that report now, in a child process (auth; 409 while one runs)
GET  /audit/test-env.json             Test-env readiness: can validate_patch collect each project's tests
GET  /audit/readiness.json            Agent readiness per repo (#164): levels, failing checks, level vs. waived/unverified rates
GET  /audit/prose-rules.json          Rules in each repo's agent docs and the check enforcing each (#59; report-only)
GET  /audit/verification-targets.json Where each repo would gain from a property test or a formal check, with the tool
                                     and property per language (#917; report-only; ?repo=)
GET  /audit/trust.json                Trust metrics (?history=1 for the trend); POST /audit/trust/refresh (auth)
GET  /audit/labelling.json            How many items wait in each labelling queue below. Outcome, repro, recurrence, harm
                                     and introduced queues: ?index=1 ids and labels only, ?id= one item
GET  /audit/outcome-labels.json       Its queue (no rule causes); POST /audit/outcome-labels (auth) saves one label
GET  /audit/repro-labels.json         Its queue; POST /audit/repro-labels (auth) saves one label
GET  /audit/recurrence-labels.json    Its queue (no distances); POST /audit/recurrence-labels (auth) saves one label.
                                     ?round=recheck (both): the #336 blind recheck, its own pairs and labels file
GET  /audit/trust/harm-candidates.json Its list (?all=1 includes labelled ones; the commit diff as untrusted data);
                                     POST /audit/trust/harm-labels (a person only: every agent token is refused)
GET  /audit/introduced-labels.json    Its sample (?size=, default 60) with code and PR, labels and the precision summary;
                                     POST /audit/introduced-labels (a person only: every agent token is refused)
GET  /audit/class-relabel.json        Its queue; POST /audit/class-relabel (auth) saves one relabel
GET  /audit/class-gold.json           Its queue (text only); POST /audit/class-gold (auth) saves one label
GET  /reports/mithrandir/LATEST.json  Atomic rest-session status for mithrandir (Jarrah)
GET  /reports/mithrandir/LATEST.md    TTS-safe companion briefing for Holly
POST /audit/ingest                    Trigger RAG briefing ingest to the audit_docs collection
GET  /audit/jump.json                 Packs, repos, runs and wiki pages by name, for the web app's search box (q; no model)
GET  /audit/search                    Search audit_docs (wiki sections, packs) via rag-chat (q, repo, kind, top_k)
POST /audit/merge                     Schedule lightweight merge-to-dev pack/RAG refresh (debounced)
GET  /audit/merge                     Pending/running merge-hook status
POST /audit/hooks/github              GitHub push webhook (dev branch → merge refresh)
GET  /audit/packs                     List/search agent coding packs (repo, severity, kind, layer, status, q)
GET  /audit/packs/bundle              Mission bundle: world model + ranked specialists, token-capped briefs
GET  /audit/packs/{pack_id}/detail.json  What the pack page shows: brief as HTML, evidence, history, related items
GET  /audit/packs/{pack_id}           Full agent coding pack (YAML-backed JSON)
GET  /audit/packs/{pack_id}/brief     Markdown brief for coding agents
GET  /audit/packs/{pack_id}/similar   Earlier findings near it by meaning (pgvector; repo, status, time, distance); candidates only.
                                     Each match has area_recurrence (same file, close, resolved before; #336)
GET  /audit/area-recurrence.json      Active packs in a file where a close finding was resolved before, plus the gate
POST /audit/packs/{pack_id}/status    Set pack lifecycle status (open|claimed|in_progress|unverified|wontfix|obsolete; resolved only via validate_patch or a person's override_reason)
GET|POST /mcp                         MCP server (streamable HTTP): the agent pack loop as tools (#239, docs/mcp.md)
POST /audit/packs/{pack_id}/move      Hand a pack to the scanned repo that owns its fix: a pack there, this one its duplicate (auth)
POST /audit/packs/{pack_id}/feedback  Agent feedback on a pack: category + message (auth; never moves the pack, #242)
GET  /audit/decisions.json            The packs agents refused, which wait for a person's decision (?repo=)
GET|POST|DELETE /audit/packs/{pack_id}/decision  One of them; a person's answer, or taking it back (no agent token)
GET  /audit/feedback.json             Agent feedback across packs: counts by category and pack, latest first
GET  /audit/house-rules               Agent house rules: worktree, PR, CI, conflicts, merge, release (markdown)
GET  /audit/prs/opened.json           PRs an agent registered opening, newest first (info only; no merge trust)
GET  /audit/prs/fixes.json            Sessions sent to blocked agent PRs, and whether each unblocked its PR (?days=&agent=&outcome=)
GET  /audit/cleanup.json              The cleanup crew's bots: on or off, standing, last pass and what each left
POST /audit/cleanup/{bot}/run         Ask for a bot's next pass (within 5 minutes) to skip its retry wait
GET  /audit/prs/opened/handoff        The instruction the pull requests page copies (?repo=&pr=[&format=text])
GET  /audit/prs/audit.json             The pre-merge audit trial (#617): both arms' introduced findings per 1,000 lines
GET  /audit/prs/audit/handoff         A PR's pre-merge audit for its author: state, findings, how to answer (?repo=&pr=[&format=text])
POST /audit/prs/audit/answers         Answer a pre-merge audit's findings: fixed, or dismissed with a reason (info only)
POST /audit/prs/opened                Record which agent opened a PR (its own token; open against dev; no merge trust)
GET  /audit/prs/reviews.json          Who reviewed or corrected a PR, newest first (?repo=&pr=; info only; no merge trust)
GET  /audit/prs/reviewed/handoff      The instruction for recording a review (?repo=&pr=[&format=text])
POST /audit/prs/reviewed              Record that the token's agent reviewed a PR head (info only; no merge trust)
GET  /audit/agent-flow?repo=<name>    The pack flow for one repo (markdown): what each repo's AGENTS.md stub fetches
GET  /audit/autonomy/decide           The rank (and old level) an agent may act at for its PR, and whether the merge route would merge it (route)
POST /audit/autonomy/merge            The server merges an agent's PR itself, queues it to land, or refuses why (#546 task 5; work token)
POST /audit/landing/run               One pass of the landing queue: test and merge the PRs a person labelled (#2660)
GET  /audit/landing.json              The landing queue: what is queued, what is being tested, and the trial's numbers
GET  /audit/autonomy/grants.json      Live merge grants: a person's standing permission, with an expiry
POST /audit/autonomy/grants           Record a merge grant (a person only: no agent token, admin included)
POST /audit/autonomy/grants/{id}/revoke  End a live merge grant (a person only)
GET  /audit/autonomy/tag/decide       Whether the tag route would tag a repo at a level now, and why or why not (#608)
POST /audit/autonomy/tag              The server tags a repo nightly, rc or release itself, or refuses why (#608)
GET  /audit/autonomy/tag-grants.json  Live tag grants: a person's standing permission per repo and level
POST /audit/autonomy/tag-grants       Record a tag grant (a person only: no agent token, admin included)
POST /audit/autonomy/tag-grants/{id}/revoke  End a live tag grant (a person only)
GET  /audit/alerts.json               What is down or failing now: services, jobs, checks, what each affects, the next step
GET  /audit/watchdog.json             The last early-warning run (#364): each check, ok/warn/fail, why and the next step
GET  /audit/validate/circuits.json    The timeout circuit: (repo, base commit)s whose validate_patch runs keep timing out
POST /audit/validate/circuits/clear   A person (no agent token) closes a repo's timeout circuits
GET  /audit/timers.json               The host's timers and jobs: health, schedule, next run, recent runs, results
GET  /audit/standing-agents.json      Recurring agent jobs: where each stands and its recorded runs
GET  /audit/standing-agents/{id}/handoff  One run's instructions for a recurring agent job (?format=text)
GET  /audit/pack-loop.json            The nightly pack loop: its last run (each pack's result, cost, PR) and recent days

Start:
    .venv/bin/uvicorn auditor.audit_api:app --host 0.0.0.0 --port 8765
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Annotated, Any, Literal, get_args
from urllib.parse import urlsplit

from dataclasses import asdict

from argus_cortex import limits as cortex_limits
from argus_cortex.fs import PathRefused, safe_join
from argus_cortex.server import env_flag
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auditor import action_log, governance_surfaces, limits, mcp_server, providers, untrusted, validate_slots
from auditor.pack_feedback import Category as FeedbackCategory
from auditor.api_models import answers
from auditor.api_models.agents import TokenIssued, TokenReport, TokenRotated, TokensRevoked
from auditor.api_models.handoff import HandoffMany, HandoffPart
from auditor.api_models.labelling import (
    SavedGoldLabel, SavedHarmLabel, SavedIntroducedLabel, SavedPackLabel, SavedPairLabel, SavedRelabel)
from auditor.api_models.packs import StatusSaved
from auditor.api_models.review import (
    LandingHoldAnswer,
    LandingSubmissionsReport,
    LandingSubmissionView,
    PrReport,
)
from auditor.api_models.search import SearchAnswer
from auditor.api_models.spend import Account
from auditor.api_models.structure import CycleDecided, DecisionStatus, DecisionWithdrawn, ExtractionDecided
from auditor.api_models.trust import GrantRevoked, MergeGrant, MergeGrants, TagGrant, TagGrants
from auditor.api_models.wiki import AskAnswer, AskRefused, RegenerateStarted, ReportedBug
from auditor.agent_pack import (
    BUNDLE_STATUSES, CHARS_PER_TOKEN, DEFAULT_BUNDLE_TOKEN_BUDGET, PACK_DISCOVERY, PackStatus)
from auditor.config import load_ecosystem_config
from auditor.db import AuditRun, FindingRecord, PipelineCheckpoint, RepoRun, db_session, utcnow
from auditor.locks import release_lock
from auditor.merge_grants import MAX_DAYS
from auditor.proc import release, stop
from auditor.risk import Tier
from auditor.run_views import SUCCESS_STATUSES, repo_run_to_dict
from auditor.routes import UI_TAG, person
from auditor.routes import agents as agents_routes
from auditor.routes import decisions as decisions_routes
from auditor.routes import findings as findings_routes
from auditor.routes import labelling as labelling_routes
from auditor.routes import moved as moved_routes
from auditor.routes import ops as ops_routes
from auditor.routes import packs as packs_routes
from auditor.routes import prs as prs_routes
from auditor.routes import review as review_routes
from auditor.routes import runs as runs_routes
from auditor.routes import search as search_routes
from auditor.routes import spend as spend_routes
from auditor.routes import structure as structure_routes
from auditor.routes import trust as trust_routes
from auditor.routes import wiki as wiki_routes
from auditor.routes import work as work_routes
from auditor.run_views import run_to_dict as _row_to_dict
from auditor.textio import LENIENT_TEXT

if TYPE_CHECKING:
    from auditor.agent_tokens import Grant

logger = logging.getLogger(__name__)

try:
    _VERSION = _pkg_version("ai-code-auditor")  # the release, in /openapi.json
except PackageNotFoundError:  # a source tree that was never installed
    _VERSION = "0+unknown"

UI_ROUTERS = (runs_routes.router, labelling_routes.router, trust_routes.router, spend_routes.router, ops_routes.router, findings_routes.router, packs_routes.router, structure_routes.router, review_routes.router, wiki_routes.router, work_routes.router, agents_routes.router, search_routes.router, prs_routes.router,)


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
# The web app's read routes (auditor/routes). Added as plain routes: FastAPI keeps an included router as one opaque
# entry, so the checks that walk ``app.routes`` (every write route's auth, the action log's route names) would miss it.
for _router in (*UI_ROUTERS, moved_routes.router):
    app.router.routes.extend(_router.routes)
app.state.output_dir = lambda: _output_dir()  # what they read it through (auditor/routes)
mcp_server.mount(app)  # the agent pack loop as MCP tools at /mcp (#239), calling the routes below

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
app.router.routes.extend(governance_surfaces.build_router(person_auth=_require_person_auth).routes)
app.router.routes.extend(decisions_routes.build_router(person_auth=_require_person_auth).routes)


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


# ---------------------------------------------------------------------------
# Active-run tracking (in-memory, single slot)
# ---------------------------------------------------------------------------

_active_run_id: str | None = None
_active_process: subprocess.Popen | None = None
_PIPELINE_REAP_S = 10  # a killed pipeline is gone at once; longer means the kill didn't land, and waiting won't help
_active_run_lock = threading.Lock()
_cancel_event = threading.Event()


def _output_dir() -> str:
    try:
        return load_ecosystem_config().output_dir
    except Exception:  # any config error falls back to the default reports dir
        from auditor.profile import active

        if active() is not None:
            raise  # an audit profile's API never falls back to the suite's reports (auditor/profile.py)
        return "reports"


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def _db_insert_pending(run_id: str) -> None:
    with db_session() as session:
        session.add(
            AuditRun(
                run_id=run_id,
                pipeline="ecosystem-audit",
                started_at=utcnow(),
                finished_at=None,
                status="pending",
                metadata_json={},
            )
        )


def _db_update_status(run_id: str, status: str) -> None:
    with db_session() as session:
        row = session.execute(
            select(AuditRun).where(AuditRun.run_id == run_id)
        ).scalar_one_or_none()
        if row is not None:
            row.status = status
            if status in ("completed", "failed", "cancelled"):
                row.finished_at = utcnow()


def _db_claim_pending_run(run_id: str) -> bool:
    """Set ``pending`` → ``running``.  False if missing, not pending, or lost the race to cancel.

    One conditional UPDATE, so a cancel that lands mid-claim is never overwritten and two
    workers can't both claim the run."""
    with db_session() as session:
        result = session.execute(
            update(AuditRun)
            .where(AuditRun.run_id == run_id, AuditRun.status == "pending")
            .values(status="running")
        )
        return result.rowcount == 1


def _db_finish_run_cancelled(run_id: str, note: str = "Run cancelled.") -> None:
    with db_session() as session:
        row = session.execute(
            select(AuditRun).where(AuditRun.run_id == run_id)
        ).scalar_one_or_none()
        if row is None:
            return
        if row.status not in ("pending", "running"):
            return
        row.status = "cancelled"
        row.finished_at = utcnow()
        meta = dict(row.metadata_json or {})
        errs = list(meta.get("errors", []))
        if note and (not errs or errs[-1] != note):
            errs.append(note)
        meta["errors"] = errs
        meta["current_stage"] = "cancelled"
        row.metadata_json = meta


def _db_finish_run_timed_out(run_id: str, cap_h: float, stderr_tail: str) -> None:
    """Record a run the cap stopped. Only a ``running`` row moves: a cancel, or a result the pipeline recorded just
    before the kill, stands."""
    with db_session() as session:
        row = session.execute(
            select(AuditRun).where(AuditRun.run_id == run_id)
        ).scalar_one_or_none()
        if row is None:
            return
        meta = dict(row.metadata_json or {})
        stage = meta.get("current_stage")
        errs = [*meta.get("errors", []),
                f"Timed out: stopped at the {cap_h:g} h cap (scan.api_run_max_hours in config/limits.yaml)"
                + (f" during {stage}." if stage else ".")]
        if stderr_tail:
            errs.append(f"Pipeline output before the stop: {stderr_tail[-1500:]}")
        session.execute(
            update(AuditRun)
            .where(AuditRun.run_id == run_id, AuditRun.status == "running")
            .values(status="timed_out", finished_at=utcnow(),
                    metadata_json={**meta, "errors": errs, "current_stage": "timed_out"})
            .execution_options(synchronize_session=False)
        )


def _db_merge_cancelled_stderr(run_id: str, stderr_tail: str) -> None:
    if not stderr_tail:
        return
    with db_session() as session:
        row = session.execute(
            select(AuditRun).where(AuditRun.run_id == run_id)
        ).scalar_one_or_none()
        if row is None or row.status != "cancelled":
            return
        meta = dict(row.metadata_json or {})
        errs = list(meta.get("errors", []))
        msg = f"Pipeline output after cancel: {stderr_tail[-1500:]}"
        if msg not in errs:
            errs.append(msg)
        meta["errors"] = errs
        row.metadata_json = meta


def _db_delete_run_cascade(run_id: str) -> bool:
    """Delete ``audit_runs`` row and related ``repo_runs`` / ``findings`` / checkpoints."""
    with db_session() as session:
        row = session.execute(
            select(AuditRun).where(AuditRun.run_id == run_id)
        ).scalar_one_or_none()
        if row is None:
            return False
        session.execute(delete(FindingRecord).where(FindingRecord.run_id == run_id))
        session.execute(delete(RepoRun).where(RepoRun.run_id == run_id))
        session.execute(delete(PipelineCheckpoint).where(PipelineCheckpoint.run_id == run_id))
        session.execute(delete(AuditRun).where(AuditRun.run_id == run_id))
    return True


def _db_get_run(run_id: str) -> dict[str, Any] | None:
    with db_session() as session:
        row = session.execute(
            select(AuditRun).where(AuditRun.run_id == run_id)
        ).scalar_one_or_none()
        if row is None:
            return None
        return _row_to_dict(row)


def _db_list_runs(limit: int) -> list[dict[str, Any]]:
    with db_session() as session:
        rows = session.execute(
            select(AuditRun)
            .where(AuditRun.pipeline == "ecosystem-audit")
            .order_by(AuditRun.started_at.desc())
            .limit(limit)
        ).scalars().all()
        return [_row_to_dict(r) for r in rows]


def _db_list_repo_runs(run_id: str) -> list[dict[str, Any]]:
    with db_session() as session:
        rows = session.execute(
            select(RepoRun).where(RepoRun.run_id == run_id).order_by(RepoRun.updated_at.asc())
        ).scalars().all()
        return [repo_run_to_dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Background pipeline worker
# ---------------------------------------------------------------------------

def _run_pipeline(run_id: str, cap_h: float) -> None:
    """Run the ecosystem pipeline for *run_id*, for *cap_h* hours at most (``scan.api_run_max_hours``)."""
    global _active_run_id, _active_process
    pipeline_script = Path(__file__).resolve().parents[1] / "pipelines" / "ecosystem_audit.py"
    env = {**os.environ, "AI_AUDIT_RUN_ID": run_id,
           "AI_AUDIT_API_PID": str(os.getpid())}  # the pipeline ends when this process does (proc.end_with_parent)
    stderr = ""
    rc: int | None = None
    timed_out = False

    proc: subprocess.Popen | None = None
    try:
        if not _db_claim_pending_run(run_id):
            return

        # Check, spawn and publish under the lock cancel_run takes, so a cancel either stops
        # the spawn or finds the process to terminate; never neither.
        with _active_run_lock:
            if _cancel_event.is_set():
                # HTTP handler already moved the row to ``cancelled``.
                return
            proc = subprocess.Popen(
                [sys.executable, str(pipeline_script)],
                stdout=subprocess.DEVNULL,  # unused; only stderr is kept (for the error tail)
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",  # a kill can cut its last character in half
                env=env,
                start_new_session=True,  # its own process group, so the cap can kill all it started
            )
            _active_process = proc
            if _cancel_event.is_set():
                proc.terminate()
        try:
            _stdout, stderr = proc.communicate(timeout=cap_h * 3600)
        except subprocess.TimeoutExpired:
            # A pipeline that had already ended, with something it started still holding its stderr, is judged by
            # its exit code.
            still_running = proc.poll() is None
            _stdout, stderr = stop(proc)
            release(proc)
            stderr = stderr or ""
            timed_out = still_running and proc.returncode != 0
            logger.warning("Audit pipeline %s reached its %g h cap (exit code %s)", run_id, cap_h, proc.returncode)
        rc = proc.returncode
    except BaseException as exc:
        logger.exception("Audit pipeline thread raised: %s", exc)
        if proc is not None and proc.poll() is None:
            # don't leave the pipeline running untracked and uncancellable
            proc.kill()
            try:
                proc.wait(timeout=_PIPELINE_REAP_S)
            except subprocess.TimeoutExpired:  # the failure being handled is the one to report
                logger.warning("Audit pipeline %s (pid %s) not reaped %ss after its kill", run_id, proc.pid,
                               _PIPELINE_REAP_S)
        if not _cancel_event.is_set():
            _db_update_status(run_id, "failed")
        if not isinstance(exc, Exception):
            raise
    finally:
        try:
            # A killed pipeline (the cap, a cancel) can't free its Redis lock, and the next run would be refused
            # until its TTL ends. One the kill didn't end (no exit code) still holds it by right.
            if proc is not None and proc.returncode:
                release_lock("ecosystem-audit", run_id)
        finally:
            with _active_run_lock:
                _active_process = None
                _active_run_id = None

    if rc is None and not timed_out:
        return

    # The outcome decides, not the event alone: a cancel that lands after the pipeline exited
    # cleanly (terminate() on a finished process) stopped nothing, and the run did its work.
    if _cancel_event.is_set() and rc != 0:
        _db_merge_cancelled_stderr(run_id, stderr)
        return

    try:
        if timed_out:
            _db_finish_run_timed_out(run_id, cap_h, stderr)
        elif rc == 0:
            _db_update_status(run_id, "completed")
        else:
            stderr_tail = stderr[-2000:] if stderr else ""
            with db_session() as session:
                row = session.execute(
                    select(AuditRun).where(AuditRun.run_id == run_id)
                ).scalar_one_or_none()
                if row is not None:
                    meta = dict(row.metadata_json or {})
                    errs = list(meta.get("errors", []))
                    errs.append(f"Pipeline exit {rc}: {stderr_tail}")
                    meta["errors"] = errs
                    row.metadata_json = meta
                    row.status = "failed"
                    row.finished_at = utcnow()
    except Exception:
        logger.exception("Failed to finalize audit run status for %s", run_id)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

def _open_circuits() -> list[str]:
    from auditor import validate_circuit

    try:
        return [f"{e['repo']}@{e['sha'][:12]}" for e in validate_circuit.open_circuits(_output_dir())]
    except Exception as exc:  # liveness never fails on a report
        logger.warning("health: timeout circuit state unreadable: %s", exc, exc_info=True)
        return []


@app.get("/audit/health")
def health() -> JSONResponse:
    """Liveness (the compose healthcheck), the active run and slow requests. GPU capacity is argus-iris's."""
    with _active_run_lock:
        active = _active_run_id

    body: dict[str, Any] = {
        "status":        "ok",
        "active_run_id": active,
        # Requests over AI_AUDIT_SLOW_REQUEST_MS since start; should stay empty (see _time_requests)
        "slow_requests": slow_requests(),
        # (repo, base commit)s validate_patch refuses at once: their tests timed out run after run
        "validate_circuits_open": _open_circuits(),
    }
    return JSONResponse(body)


@app.post("/audit/run", status_code=202, dependencies=[Depends(_require_mutating_auth)])
def start_run() -> JSONResponse:
    """Start a new ecosystem audit run.

    Returns ``{run_id}`` immediately.  The run_id is written to PostgreSQL
    as ``status=pending`` before the subprocess starts, so
    ``GET /audit/runs/{run_id}`` is usable immediately.
    Rejects with 409 if a run is already active. A run still going after ``scan.api_run_max_hours``
    (``config/limits.yaml``) is stopped and ends as ``timed_out``; a bad value there starts no run.
    """
    global _active_run_id
    try:
        cap_h = limits.number("scan.api_run_max_hours")
    except limits.LimitsError as exc:
        raise HTTPException(status_code=500, detail=f"the limits config is invalid: {exc}") from exc
    with _active_run_lock:
        if _active_run_id is not None:
            raise HTTPException(
                status_code=409,
                detail=f"Run {_active_run_id!r} is already active.",
            )
        _cancel_event.clear()
        run_id = f"ecosystem-audit-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}"
        _active_run_id = run_id

    try:
        _db_insert_pending(run_id)
        t = threading.Thread(
            target=_run_pipeline,
            args=(run_id, cap_h),
            daemon=True,
            name=f"audit-{run_id[-12:]}",
        )
        t.start()
    except Exception:
        # Nothing will run, so free the slot; else every later start gets 409 until a restart.
        with _active_run_lock:
            if _active_run_id == run_id:
                _active_run_id = None
        raise

    return JSONResponse({"run_id": run_id}, status_code=202)


@app.get("/audit/runs")
def list_runs(limit: int = Query(default=20, ge=1, le=200)) -> JSONResponse:
    """Return the most recent audit runs from PostgreSQL, newest first."""
    runs = _db_list_runs(limit)
    # If there's an active run and it isn't reflected in the DB yet, inject it.
    with _active_run_lock:
        active = _active_run_id
    if active and (not runs or runs[0]["run_id"] != active):
        live = _db_get_run(active)
        if live:
            runs = [r for r in runs if r["run_id"] != active]
            runs.insert(0, live)
    return JSONResponse(runs[:limit])


@app.get("/audit/runs/{run_id}/repos")
def list_run_repos(run_id: str) -> JSONResponse:
    """Per-repository status rows, updated as the pipeline processes each repo."""
    if _db_get_run(run_id) is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found.")
    return JSONResponse(_db_list_repo_runs(run_id))


# An SSE stream closes after this long with a ``timeout`` event; the client reconnects.
STREAM_MAX_S = 1800.0


@app.get("/audit/runs/{run_id}/stream")
def stream_run(
    run_id: str,
    request: Request,
    interval: float = Query(default=1.0, ge=0.25, le=5.0, description="Poll interval in seconds."),
) -> StreamingResponse:
    """Server-Sent Events: repeated ``snapshot`` events with the same JSON as ``GET /audit/runs/{run_id}``.

    Emits ``snapshot`` whenever the payload changes, then ``terminal`` when the run is no longer
    ``pending`` or ``running``, then closes the stream. Sends ``error`` and closes if the run id
    is unknown, and ``timeout`` after ``STREAM_MAX_S`` (reconnect to keep watching).

    The generator is async: it sleeps on the event loop and borrows a worker thread only for each
    DB read, so open streams don't hold the threadpool the sync endpoints share.
    """
    import anyio

    async def event_generator():
        last_payload: str | None = None
        deadline = time.monotonic() + STREAM_MAX_S
        while True:
            if await request.is_disconnected():
                return
            row = await anyio.to_thread.run_sync(_db_get_run, run_id)
            if row is None:
                yield f"event: error\ndata: {json.dumps({'detail': f'Run {run_id!r} not found.'})}\n\n"
                return
            payload = json.dumps(row, separators=(",", ":"))
            if payload != last_payload:
                last_payload = payload
                yield f"event: snapshot\ndata: {payload}\n\n"
            else:
                # Comment frame keeps proxies (nginx, docker networks) from
                # closing the idle stream during long LLM calls.
                yield ": keepalive\n\n"
            if row["status"] not in ("pending", "running"):
                yield f"event: terminal\ndata: {json.dumps({'status': row['status']})}\n\n"
                return
            if time.monotonic() >= deadline:
                yield f"event: timeout\ndata: {json.dumps({'status': row['status']})}\n\n"
                return
            await asyncio.sleep(interval)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/audit/runs/{run_id}")
def get_run(run_id: str) -> JSONResponse:
    """Return status and results for a specific run."""
    row = _db_get_run(run_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found.")
    return JSONResponse(row)


@app.post("/audit/runs/{run_id}/cancel", dependencies=[Depends(_require_mutating_auth)])
def cancel_run(run_id: str) -> JSONResponse:
    """Mark an in-flight ecosystem audit as ``cancelled`` and SIGTERM the subprocess when tracked."""
    row = _db_get_run(run_id)
    if row is None or row["pipeline"] != "ecosystem-audit":
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found.")
    if row["status"] == "cancelled":
        out = _db_get_run(run_id)
        if out is None:
            raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found.")
        return JSONResponse(out)
    if row["status"] not in ("pending", "running"):
        raise HTTPException(
            status_code=409,
            detail=f"Run status is {row['status']!r}; only pending or running can be cancelled.",
        )

    _db_finish_run_cancelled(run_id, "Cancelled by operator.")
    proc: subprocess.Popen | None = None
    with _active_run_lock:
        if _active_run_id == run_id:
            _cancel_event.set()
            proc = _active_process
    if proc is not None and proc.poll() is None:
        proc.terminate()

    out = _db_get_run(run_id)
    if out is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found.")
    return JSONResponse(out)


@app.delete("/audit/runs/{run_id}", status_code=204, dependencies=[Depends(_require_mutating_auth)])
def delete_run(run_id: str) -> None:
    """Remove a finished ecosystem audit row and related child rows from the database."""
    row = _db_get_run(run_id)
    if row is None or row["pipeline"] != "ecosystem-audit":
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found.")
    if row["status"] in ("pending", "running"):
        raise HTTPException(
            status_code=409,
            detail="Run is still active; cancel it or wait for completion before deleting.",
        )
    if _active_run_id == run_id:
        raise HTTPException(
            status_code=409,
            detail="Run is still bound to the active audit slot; cancel it first.",
        )
    if not _db_delete_run_cascade(run_id):
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found.")
    return None


# get_report: how far a report's mtime may sit past the run sentinel's, or before the run's start
_REPORT_MTIME_SLACK_S = 5.0
_REPORT_START_SLACK_S = 60.0


@app.get("/audit/reports/{run_id}", response_class=PlainTextResponse)
def get_report(run_id: str) -> str:
    """Return the combined markdown reports for a completed run.

    Reports live in the configured output_dir (default: ``reports/``).
    They reflect the most recent completed run — if the requested run_id
    matches, return them; if a later run has overwritten them, return 410 Gone.
    """
    out = Path(_output_dir())

    # Verify the run exists in the DB.
    row = _db_get_run(run_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found.")

    st = row["status"]
    if st in ("pending", "running"):
        raise HTTPException(
            status_code=409,
            detail="Run is still in progress; the combined markdown report is not available yet.",
        )
    if st in ("failed", "cancelled", "timed_out"):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Run finished with status {st!r}; a combined markdown report is not available "
                "for this outcome."
            ),
        )
    if st not in SUCCESS_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"Run status is {st!r}; report is not available from this endpoint.",
        )

    from auditor.db import as_utc
    from auditor.ui_runs import REPORTS_BY_PIPELINE

    gone = HTTPException(
        status_code=410,
        detail=(
            f"Reports for {run_id!r} are no longer on disk "
            "(overwritten by a later run). Check S3 archive if configured."
        ),
    )
    # The pipeline writes its run sentinel after its reports, so a report belongs to this run only
    # if it was written after the run started and no later than the sentinel. A newer file is a
    # later run's (an older sentinel can outlive its reports); an older one is a stale leftover.
    try:
        sentinel = safe_join(out, f"run_{run_id}.json", label="run sentinel")
    except PathRefused:
        raise gone from None
    if not sentinel.exists():
        raise gone
    newest = sentinel.stat().st_mtime + _REPORT_MTIME_SLACK_S
    started = as_utc(datetime.fromisoformat(row["started_at"])) if row.get("started_at") else None
    oldest = started.timestamp() - _REPORT_START_SLACK_S if started else float("-inf")

    # Only this pipeline's known report names: no directory listing per request.
    names = REPORTS_BY_PIPELINE.get(row.get("pipeline") or "", REPORTS_BY_PIPELINE["ecosystem-audit"])
    on_disk = [p for p in (out / n for n in names) if p.is_file()]
    if not on_disk:
        raise HTTPException(status_code=404, detail="No markdown reports found.")
    sections: list[str] = []
    for f in on_disk:
        try:
            before = f.stat()
            if not (oldest <= before.st_mtime <= newest):
                continue
            text = f.read_text(encoding="utf-8", errors="replace")
            after = f.stat()
        except FileNotFoundError:
            continue
        if (
            before.st_mtime_ns != after.st_mtime_ns
            or before.st_size != after.st_size
            or not (oldest <= after.st_mtime <= newest)
        ):
            continue
        sections.append(f"<!-- {f.name} -->\n\n{text}")
    if not sections:
        raise gone

    return "\n\n---\n\n".join(sections)


@app.get("/audit/topology")
def get_service_topology():
    """The topology now lives on the ecosystem map; kept as a redirect for old links."""
    from fastapi.responses import RedirectResponse

    return RedirectResponse("/ui/topology", status_code=307)


@app.get("/audit/topology/legacy")
def get_service_topology_legacy() -> FileResponse:
    """The generated single-file topology HTML (pre-map).  404 if not yet generated."""
    path = Path(_output_dir()) / "service_topology.html"
    if not path.exists():
        raise HTTPException(
            status_code=404,
            detail="Service topology has not been generated yet — run an ecosystem audit first.",
        )
    return FileResponse(path, media_type="text/html")


@app.get("/audit/brand/packages/{package}.svg")
def get_brand_mark(package: str, variant: Literal["light", "dark", "mono"] = "light"):
    """An Argus package mark (argus-cortex brand/), served from this origin for the UI."""
    from auditor.brand import mark_svg

    svg = mark_svg(_output_dir(), package, variant)
    if svg is None:
        raise HTTPException(status_code=404, detail=f"No mark for {package!r}.")
    return Response(svg, media_type="image/svg+xml", headers={
        "Cache-Control": "public, max-age=86400",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
        "X-Content-Type-Options": "nosniff",
    })


@app.get("/audit/work.json")
def get_work_json(repo: str = Query(default="", max_length=200)) -> JSONResponse:
    """Every work pack in a repo (all kinds and statuses), its counts and its trend; without repo, the repo list."""
    from auditor.work import work_data

    return JSONResponse(work_data(_output_dir(), repo.strip()))


@app.get("/audit/work/handoff", tags=[UI_TAG], responses=answers(HandoffPart | HandoffMany))
def get_work_handoff(
    repo: str = Query(default="", max_length=200, description="omit to hand over ids from several repos, one part each"),
    ids: str = Query(..., min_length=1, max_length=40000,
                     description="comma-separated pack ids; the 25 most severe per repo are handed over"),
    format: Literal["json", "text"] = Query(default="json"),  # query-parameter name
    loop: bool = Query(default=False, description="the pack loop's variant: its last step stops at the open PR"),
):
    """Agent instructions for working the given packs: what the work page copies, and what an agent fetches itself.

    Read-only, no auth: it names packs and routes, and every step it describes needs the token. ``loop=1`` (one
    repo) is what the unattended pack loop fetches: the same steps, but the session stops at the open PR because
    the loop's CI pass follows CI (#417)."""
    from conductor.publish import agent_api_base

    from auditor import clear_packs
    from auditor.work import handoff, handoff_many

    # The instruction is a curl an agent runs from its own shell, so a relative URL won't do.
    base, out = agent_api_base(), _output_dir()

    def reserved(pack_ids: list[str]) -> dict[str, str]:
        return clear_packs.reserved_reasons(out, pack_ids)

    res = (handoff(out, repo.strip(), ids.split(","), base_url=base, loop=loop,
                   reserved=reserved) if repo.strip()
           else handoff_many(out, ids.split(","), base_url=base, reserved=reserved))
    if format == "text":
        return PlainTextResponse(res["prompt"])
    return JSONResponse(res)


@app.get("/audit/work/next")
def get_work_next(
    repo: str = Query(..., min_length=1, max_length=200),
    severity: str = Query(default="all", max_length=20, description="critical, high, medium, low or all"),
    skip: str = Query(default="", max_length=40000, description="comma-separated pack ids this session passed over"),
    x_api_token: str | None = Header(default=None, alias="X-API-Token"),
) -> JSONResponse:
    """The next pack an interactive agent should take in *repo* (``clear_packs.next_pack``): the most severe one the
    nightly loop would pick, not in a fixed comparison sample still waiting for its arm, with its brief and how many
    are left per severity, or ``none`` with why. Read-only, no auth: it claims nothing (the claim route's
    compare-and-set decides who gets a pack). An agent token, when one is sent, only names the asker, so the packs
    it gave up itself are held back; a token that is refused names nobody, and the answer is the one anyone gets.
    ``skip_dropped`` is how many ids of *skip* were past ``clear_packs.MAX_SKIP`` and ignored."""
    from auditor import agent_tokens, clear_packs

    given = [i for i in skip.split(",") if i.strip()]
    ids = given[:clear_packs.MAX_SKIP]
    try:
        grant = agent_tokens.resolve(x_api_token or "")
    except agent_tokens.TokenRefused:
        grant = None
    try:
        res = clear_packs.next_pack(_output_dir(), repo.strip(), severity=severity, skip=ids,
                                    agent=grant.agent if grant else "")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if len(given) > len(ids):
        res["skip_dropped"] = len(given) - len(ids)
    if res.get("pack"):
        res["brief"] = bytes(get_agent_pack_brief(res["pack"]["id"]).body).decode("utf-8")
    return JSONResponse(res)


# Output dirs with a regenerate claimed in this process, from the 202 until its thread ends.
_wiki_regen_lock = threading.Lock()
_wiki_regen_claimed: set[str] = set()
# For the status routes: the thread takes the refresh's file lock some time after the 202.
app.state.wiki_regenerating = lambda: _output_dir() in _wiki_regen_claimed


@app.post("/audit/wiki/{repo}/regenerate", status_code=202, dependencies=[Depends(_require_mutating_auth)],
          tags=[UI_TAG], response_model=RegenerateStarted,
          responses={409: {"description": "Another refresh is running, or wiki.refresh_paused is set."}})
def post_wiki_regenerate(repo: str, force: bool = False) -> JSONResponse:
    """Rebuild a repo's stale wiki pages now (or every page with force=1), then export + publish.

    Runs in the background through the Batch API; GET /audit/wiki/refresh shows progress.
    409 while another refresh is running, or while ``wiki.refresh_paused`` is true.
    """
    from auditor.config import load_ecosystem_config
    from wiki.refresh import is_running, refresh

    if repo not in {r.name for r in load_ecosystem_config().repos if r.enabled}:
        raise HTTPException(status_code=404, detail=f"Unknown repo {repo!r}.")
    from wiki.refresh import paused

    if why := paused():  # a paused refresh spends nothing from here either; the CLI's --ignore-pause is a person's
        raise HTTPException(status_code=409, detail=f"The wiki refresh is {why}.")
    out = _output_dir()
    # Check and claim in one step: refresh() only takes its file lock once the thread runs, so
    # two requests could otherwise both pass is_running() and both answer 202.
    with _wiki_regen_lock:
        if _wiki_regen_claimed or is_running(out):
            raise HTTPException(status_code=409, detail="A wiki refresh is already running.")
        _wiki_regen_claimed.add(out)

    def run() -> None:
        try:
            refresh(out, [repo], force=force)
        except Exception as exc:  # noqa: BLE001 — recorded for the status endpoint
            logger.warning("wiki regenerate for %s failed: %s", repo, exc)
        finally:
            with _wiki_regen_lock:
                _wiki_regen_claimed.discard(out)

    try:
        threading.Thread(target=run, name=f"wiki-regenerate-{repo}", daemon=True).start()
    except BaseException:
        with _wiki_regen_lock:
            _wiki_regen_claimed.discard(out)
        raise
    return JSONResponse({"repo": repo, "force": force, "status": "started"}, status_code=202)


class _AskRequest(BaseModel):
    question: str


@app.post("/audit/wiki/{repo}/ask", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
          responses=answers(AskAnswer | AskRefused))
def post_wiki_ask(repo: str, request: _AskRequest) -> JSONResponse:
    """Answer a question about one repo from its wiki, notes and structure facts, with checked citations.

    Spends a little (the auditor's configured model, ``ask`` lane), hence the auth.
    """
    from auditor.config import load_ecosystem_config
    from auditor.spend_ledger import BudgetExceeded
    from auditor.ui import render_markdown
    from auditor.ui_wiki import _poll, link_citations
    from wiki.ask import ask

    try:
        res = ask(_output_dir(), repo, request.question)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except BudgetExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    from wiki.refresh import _head

    cfg = next((r for r in load_ecosystem_config().repos if r.name == repo), None)
    slug = (_poll(_output_dir()).get(repo) or {}).get("slug")
    # line numbers come from the notes, i.e. the mirror's code: link at the mirror's HEAD
    sha = _head(cfg.path) if cfg else None
    res["source_sha"] = sha
    # shown on a wiki page, whose own sections a heading of the answer could be named like
    res["answer_html"] = render_markdown(link_citations(res.get("answer_md", ""), slug, sha,
                                                        getattr(cfg, "subpath", "") or ""), id_prefix="answer-")
    return JSONResponse(res)


_OWN_PATHS = ("/ui/", "/audit/", "/reports/")


def _rebased(url: Any, base: str) -> Any:
    """A link into this API, or to a page it redirects to the web app, put on ``base``. The rest are unchanged.

    Search hits carry the URL their section was indexed with, so a hit indexed before the public base
    changed (say from a LAN ``http://`` address to the TLS name) would still send an agent, token and
    all, to the old address. Only paths this API answers are rebased.
    """
    if not isinstance(url, str):
        return url
    parts = urlsplit(url)
    if not parts.path.startswith(_OWN_PATHS):
        return url
    tail = parts.path + (f"?{parts.query}" if parts.query else "") + (f"#{parts.fragment}" if parts.fragment else "")
    return f"{base}{tail}"


def _markdown_url(url: Any, base: str) -> str:
    """The address that answers a wiki hit's page as markdown (``GET /audit/wiki/<repo>/<page>``), or "" for any other
    hit. ``url`` is a page of the web app, which an agent without a browser gets no text from (#988)."""
    parts = urlsplit(url).path.split("/") if isinstance(url, str) else []
    if len(parts) != 5 or parts[:3] != ["", "ui", "wiki"] or not all(parts[3:]):
        return ""
    return f"{base}/audit/wiki/{parts[3]}/{parts[4]}"


def _hit_links(hit: dict[str, Any], base: str) -> dict[str, Any]:
    md = _markdown_url(hit["url"], base)
    return {**hit, "url": _rebased(hit["url"], base), **({"markdown_url": md} if md else {})}


@app.get("/audit/search", tags=[UI_TAG], responses=answers(SearchAnswer))
def get_audit_search(q: str = Query(..., min_length=1, max_length=2000), repo: str | None = None,
                     kind: str | None = None, top_k: int = Query(5, ge=1, le=20)) -> JSONResponse:
    """Semantic search over the audit collection (wiki sections, agent packs) through rag-chat.

    Read-only, so no auth, like the wiki pages it returns passages of. Filters are tags:
    ``repo`` → ``repo:<name>``, ``kind`` → ``kind:<kind>`` (``wiki``, ``agent_coding_pack``).
    Each hit's link is rebuilt on the current public base (see ``_rebased``); a wiki hit also carries
    ``markdown_url``, the same page without a browser. Its title, text and path are
    scanned-repo text, so each comes in an untrusted-data block (``rag_client.untrusted_hits``, #311).
    """
    from conductor.publish import public_base_url

    from auditor import rag_client

    base = public_base_url()  # unset: links are relative to this API, never on the request's Host
    try:
        res = rag_client.untrusted_hits(rag_client.search(q, repo=repo, kind=kind, top_k=top_k))
        hits = [_hit_links(hit, base) if isinstance(hit, dict) and "url" in hit else hit
                for hit in res.get("hits") or []]
        return JSONResponse({**res, "hits": hits})
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/audit/wiki/refresh")
def get_wiki_refresh_status() -> JSONResponse:
    """Whether a wiki refresh is running or paused on purpose (``wiki.refresh_paused``), and the record of the last one."""
    from wiki.refresh import is_running, last_run, paused

    running = app.state.wiki_regenerating() or is_running(_output_dir())
    return JSONResponse({"running": running, "paused": paused(), "last": last_run(_output_dir())})


@app.get("/audit/wiki/{repo}")
def get_wiki_repo_json(repo: str) -> JSONResponse:
    """A repo's wiki INDEX (page tree, citation stats, cited files) plus behind-dev state."""
    from auditor.ui_wiki import repo_index

    idx = repo_index(_output_dir(), repo)
    if idx is None:
        raise HTTPException(status_code=404, detail=f"No wiki for {repo!r}.")
    return JSONResponse(idx)


@app.get("/audit/wiki/{repo}/{page}")
def get_wiki_page_json(repo: str, page: str) -> JSONResponse:
    """One page's markdown and metadata (citations as written, unlinked)."""
    from auditor.ui_wiki import page_data

    d = page_data(_output_dir(), repo, page)
    if d is None:
        raise HTTPException(status_code=404, detail=f"No wiki page {page!r} for {repo!r}.")
    return JSONResponse({"repo": d["repo"], "page": d["page"], "markdown": d["markdown"],
                         "source_sha": d["index"].get("source_sha")})


@app.get("/audit/architecture.json")
def get_architecture_json() -> JSONResponse:
    """Architecture violations, pattern proposals and extraction candidates (with approval state)."""
    from auditor.ui_arch import architecture_data

    names = [r.name for r in load_ecosystem_config().repos]
    return JSONResponse(architecture_data(_output_dir(), names))


class _ReportRequest(BaseModel):
    question: str = ""
    answer_md: str = ""
    note: str = ""
    source_sha: str = ""


@app.post("/audit/wiki/{repo}/report", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
          responses=answers(ReportedBug))
def post_wiki_report(repo: str, request: _ReportRequest) -> JSONResponse:
    """File a bug spotted in an "Ask this repo" answer as an open agent coding pack."""
    from auditor.config import load_ecosystem_config
    from conductor.publish import public_base_url
    from wiki.report import report

    cfg = next((r for r in load_ecosystem_config().repos if r.name == repo), None)
    if cfg is None:
        raise HTTPException(status_code=404, detail=f"Repo {repo!r} not found in ecosystem config.")
    try:
        res = report(_output_dir(), repo, question=request.question[:2000], answer_md=request.answer_md,
                     note=request.note[:2000], source_sha=request.source_sha[:64],
                     repo_path=cfg.path or "", public_base_url=public_base_url())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    res["url"] = f"/ui/packs/{res['id']}"
    return JSONResponse(res)


class _ExtractionDecision(BaseModel):
    status: DecisionStatus
    target_repo: str = Field(default="", description="where the shared code goes; required to approve")
    target_module: str = ""
    units: list[str] | None = None  # repo:path:symbol keys; None = the suggested copies
    note: str = ""


def _decision_call(fn, candidate_id: str, what: str, path: str):
    from auditor.decisions import DecisionConflict

    if not re.fullmatch(r"[A-Za-z0-9._~-]{1,120}", candidate_id):
        raise HTTPException(status_code=422, detail="Bad candidate id.")
    try:
        out = fn()
    except DecisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OSError as exc:  # e.g. rules/ not mounted, or not writable by the API's user
        raise HTTPException(status_code=503, detail=f"Can't write {what} decisions to {path}: "
                            f"{exc.strerror or exc}. In Docker, ./rules must be mounted (docker-compose.yml).") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if out is None:
        raise HTTPException(status_code=404, detail=f"No {what} {candidate_id!r}: not reported and not decided.")
    return JSONResponse(out)


def _repo_paths() -> dict[str, str]:
    from auditor.repo_resolver import resolve_repo_path

    out: dict[str, str] = {}
    for r in load_ecosystem_config().repos:
        try:
            out[r.name] = str(resolve_repo_path(r))
        except Exception as exc:  # noqa: BLE001 — an unresolvable repo just reads as "unknown" progress
            logger.warning("extraction progress: can't resolve %s: %s", r.name, exc)
    return out


@app.post("/audit/extraction/{candidate_id}/decision", tags=[UI_TAG], responses=answers(ExtractionDecided),
          dependencies=[Depends(_require_person_auth)])
def post_extraction_decision(candidate_id: str, request: _ExtractionDecision) -> JSONResponse:
    """Approve (writes the candidate's pack, reopening it if closed) or dismiss (its pack becomes wontfix)."""
    from auditor.extraction import decide, decisions_path
    from conductor.publish import public_base_url

    return _decision_call(lambda: decide(
        _output_dir(), candidate_id, request.status, target_repo=request.target_repo.strip(),
        target_module=request.target_module.strip(), units=request.units, note=request.note,
        repo_paths=_repo_paths(), public_base_url=public_base_url(), person=_person_by()), candidate_id, "extraction", decisions_path())


@app.delete("/audit/extraction/{candidate_id}/decision", tags=[UI_TAG], responses=answers(DecisionWithdrawn),
            dependencies=[Depends(_require_person_auth)])
def delete_extraction_decision(candidate_id: str) -> JSONResponse:
    """Withdraw a decision: the candidate is a proposal again and its idle pack is closed as obsolete."""
    from auditor.extraction import decisions_path, withdraw
    from conductor.publish import public_base_url

    return _decision_call(lambda: withdraw(_output_dir(), candidate_id, public_base_url=public_base_url(), person=_person_by()),
                          candidate_id, "extraction", decisions_path())


class _CycleDecision(BaseModel):
    status: DecisionStatus
    note: str = ""  # what to move; required to approve


@app.post("/audit/cycles/{cycle_id}/decision", tags=[UI_TAG], responses=answers(CycleDecided),
          dependencies=[Depends(_require_mutating_auth)])
def post_cycle_decision(cycle_id: str, request: _CycleDecision) -> JSONResponse:
    """Approve a module cycle (writes its pack) or dismiss it (its pack becomes wontfix)."""
    from auditor.structure_packs import decide, decisions_path
    from conductor.publish import public_base_url

    return _decision_call(lambda: decide(_output_dir(), cycle_id, request.status, note=request.note,
                                         public_base_url=public_base_url(), person=_person_by()), cycle_id, "cycle", decisions_path())


@app.delete("/audit/cycles/{cycle_id}/decision", tags=[UI_TAG], responses=answers(DecisionWithdrawn),
            dependencies=[Depends(_require_mutating_auth)])
def delete_cycle_decision(cycle_id: str) -> JSONResponse:
    """Withdraw a decision: the cycle is a proposal again and its idle pack is closed as obsolete."""
    from auditor.structure_packs import decisions_path, withdraw
    from conductor.publish import public_base_url

    return _decision_call(lambda: withdraw(_output_dir(), cycle_id, public_base_url=public_base_url(), person=_person_by()),
                          cycle_id, "cycle", decisions_path())


class _Edge(BaseModel):
    importer: str = Field(alias="from")
    to: str


class _CycleProposal(BaseModel):
    edges_key: str  # from /audit/architecture.json: the imports this was written for
    verdict: str  # fix | leave
    confidence: str  # high | medium | low
    note: str
    author: str  # the model that wrote it
    why: str = ""
    remove: list[_Edge] = []
    add: list[_Edge] = []


@app.post("/audit/cycles/{cycle_id}/proposal", dependencies=[Depends(_require_mutating_auth)])
def post_cycle_proposal(cycle_id: str, request: _CycleProposal) -> JSONResponse:
    """Store an agent's proposed fix: it fills the approval note, and changes no decision or pack."""
    from auditor.structure_packs import propose
    from auditor.structure_proposals import proposals_path

    return _decision_call(lambda: propose(_output_dir(), cycle_id, request.model_dump(by_alias=True)),
                          cycle_id, "cycle proposal", proposals_path())


class _Relabel(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    label: str = Field(default="", max_length=40)  # "" clears the relabel


@app.post("/audit/class-relabel", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
          responses=answers(SavedRelabel))
def post_class_relabel(body: _Relabel) -> JSONResponse:
    """Save one relabel to ``review_classes.jsonl`` in the eval dir (outside git)."""
    from auditor import finding_class_llm as llm
    from auditor import finding_class_review as review

    if llm.PROMPT_VERSION not in review.RELABEL:
        raise HTTPException(status_code=404, detail=f"No relabel round for {llm.PROMPT_VERSION}.")
    try:
        return JSONResponse(review.save_relabel(body.id, body.label, llm.PROMPT_VERSION))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"{body.id} is not in the relabel queue") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"can't write the review file: {exc}") from exc


class _GoldLabel(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    label: str = Field(default="", max_length=40)  # "" removes the label


@app.post("/audit/class-gold", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
          responses=answers(SavedGoldLabel))
def post_class_gold(body: _GoldLabel) -> JSONResponse:
    """Save one blind label as a gold row in the eval dir (outside git)."""
    from auditor import class_gold

    try:
        return JSONResponse(class_gold.save_label(body.id, body.label))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"{body.id} is not in the blind set") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"can't write the gold file: {exc}") from exc


@app.post("/audit/class-gold/settle", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
          responses=answers(SavedGoldLabel))
def post_class_gold_settle(body: _GoldLabel) -> JSONResponse:
    """Save one re-pick of a scored set's label to ``review_classes.jsonl`` in the eval dir (outside git)."""
    from auditor import class_gold

    try:
        return JSONResponse(class_gold.save_settle(body.id, body.label))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"{body.id} is not in the settle queue") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"can't write the review file: {exc}") from exc


@app.post("/audit/class-gold/recheck", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
          responses=answers(SavedGoldLabel))
def post_class_gold_recheck(body: _GoldLabel) -> JSONResponse:
    """Save one re-check of a blind-set label to ``review_classes.jsonl`` in the eval dir (outside git)."""
    from auditor import class_gold

    try:
        return JSONResponse(class_gold.save_recheck(body.id, body.label))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"{body.id} is not in the re-check queue") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"can't write the review file: {exc}") from exc


@app.get("/audit/findings.json")
def get_findings_json(
    run_id: str = Query(default="", description="default: newest finished run with findings stored"),
    repo: str = Query(default=""),
    severity: str = Query(default="", description="comma-separated, e.g. CRITICAL,HIGH"),
    source: str = Query(default=""),
    type: str = Query(default=""),
    q: str = Query(default="", description="substring of title or file path"),
    change: Literal["all", "new", "fixed"] = Query(default="all"),
    pack_status: str = Query(default="", description="comma-separated pack statuses; 'none' = no pack"),
    limit: int = Query(default=500, ge=1, le=5000),
    offset: int = Query(default=0, ge=0),
) -> JSONResponse:
    """Findings for one run, filtered, with the severity × repo matrix and facets for the run.

    Each row carries its agent coding pack (id, status) so the page can hand work to an agent.
    """
    from auditor.ui_runs import findings_data

    out = findings_data(run_id, repo=repo, severity=severity, source=source, type=type, q=q,
                        change=change, pack_status=pack_status, limit=limit, offset=offset,
                        output_dir=_output_dir())
    if out is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found.")
    return JSONResponse(out)


@app.get("/audit/usage.json")
def get_usage_json(range: str = "month") -> Response:
    """Spend-ledger aggregates for the usage dashboard. range: month | 7d | 14d | 30d | 90d. Rebuilt when the ledger
    changes, else served from memory for up to 30 s (``usage_dashboard.usage_json``)."""
    from auditor.usage_dashboard import usage_json

    if range not in {"month", "7d", "14d", "30d", "90d"}:
        raise HTTPException(status_code=400, detail="range must be month, 7d, 14d, 30d or 90d")
    return Response(usage_json(range), media_type="application/json")


# ── agent tokens (#512): admin only, the token shown once ───────────────────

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


@app.get("/audit/agents/tokens.json", dependencies=[Depends(_require_admin_auth)], tags=[UI_TAG],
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


@app.post("/audit/agents/tokens", dependencies=[Depends(_require_person_auth)], tags=[UI_TAG],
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


@app.post("/audit/agents/tokens/revoke", dependencies=[Depends(_require_person_auth)], tags=[UI_TAG],
          responses=answers(TokensRevoked))
def post_agent_token_revoke(body: _TokenRevoke) -> JSONResponse:
    """Revoke every live token matching all the filters given: a sha256 prefix (8+), an agent, a label (a
    machine). Refused from the next request on. Same as ``ai-audit agent-token revoke``."""
    from auditor import agent_tokens

    try:
        shas = agent_tokens.revoke_matching(agent=body.agent.strip(), sha_prefix=body.sha_prefix,
                                            label=body.label, by="api")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        raise _store_unwritable(exc) from exc
    return JSONResponse({"revoked": shas, "count": len(shas)})


@app.post("/audit/agents/tokens/{sha_prefix}/rotate", dependencies=[Depends(_require_person_auth)], tags=[UI_TAG],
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


class _CreditReading(BaseModel):
    provider: str = Field(min_length=1, max_length=40, description="a provider's account id; any other is refused (422)",
                          json_schema_extra={"enum": list(providers.BY_ID)})
    usd: float = Field(ge=0, allow_inf_nan=False)
    note: str = Field(default="", max_length=200)


@app.post("/audit/usage/credit", dependencies=[Depends(_require_person_auth)], tags=[UI_TAG],
          responses=answers(Account))
def post_usage_credit(body: _CreditReading) -> JSONResponse:
    """Record a person's reading of a provider account's prepaid balance (no provider has a balance API we trust).
    Money, and a person's reading: no agent token, admin included. Same as ``ai-audit credit set``. Returns the
    provider's account entry: budget left, credit left (the reading minus spend recorded after it), run-out."""
    from auditor import provider_credit

    try:
        return JSONResponse(provider_credit.record(body.provider, body.usd, body.note))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/audit/prs/refresh", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
          responses=answers(PrReport))
def post_pr_intel_refresh() -> JSONResponse:
    """Rebuild PR intel from GitHub now (read-only on GitHub; rewrites the cache)."""
    from auditor.pr_intel import refresh

    try:
        report = refresh(output_dir=_output_dir())
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return JSONResponse(report)


@app.get("/audit/test-env.json")
def get_test_env_json() -> JSONResponse:
    """Last test-env readiness report: per project, whether validate_patch can collect its tests
    (``ai-audit test-env``, nightly). Reads the file; the check itself never runs in the API."""
    from auditor.test_env_readiness import load_report

    rep = load_report(_output_dir())
    if rep is None:
        raise HTTPException(status_code=404, detail="no test-env report yet; run `ai-audit test-env`")
    return JSONResponse(rep)


@app.get("/audit/readiness.json")
def get_readiness_json() -> JSONResponse:
    """Last agent-readiness report (#164): each repo's level, its checks, and level beside waived and unverified
    rates (``ai-audit readiness``, nightly). Served for people; read by no gate or autonomy. Its failed checks open
    readiness packs nightly (#545), which come to agents as packs, not through this route."""
    from auditor.repo_readiness import load_report

    rep = load_report(_output_dir())
    if rep is None:
        raise HTTPException(status_code=404, detail="no readiness report yet; run `ai-audit readiness`")
    return JSONResponse(rep)


@app.get("/audit/prose-rules.json")
def get_prose_rules_json() -> JSONResponse:
    """Last prose-rules report (#59): each repo's agent-doc rules and the check enforcing each, or that none
    does (``ai-audit prose-rules``). Report-only: served for people, read by no gate, autonomy or pack writer."""
    from auditor.prose_rules import load_report

    rep = load_report(_output_dir())
    if rep is None:
        raise HTTPException(status_code=404, detail="no prose-rules report yet; run `ai-audit prose-rules`")
    return JSONResponse(rep)


@app.get("/audit/verification-targets.json")
def get_verification_targets_json(repo: str = "") -> JSONResponse:
    """Last verification-targets report (#917): per repo, up to three places a property test, a model-based test
    or a model checker would pay off, the tool for the file's language and the property to state
    (``ai-audit verification-targets``). Report-only: served for people, read by no gate, autonomy or pack writer,
    and it hands no work to an agent (no pack, no hand-off). ``?repo=`` keeps one repo."""
    from auditor.verification_targets import load_report

    rep = load_report(_output_dir())
    if rep is None:
        raise HTTPException(status_code=404,
                            detail="no verification-targets report yet; run `ai-audit verification-targets`")
    if repo:
        repos = rep.get("repos") or {}
        if repo not in repos:
            raise HTTPException(status_code=404, detail=f"repo {repo!r} is not in the report")
        rep = {**rep, "repos": {repo: repos[repo]}}
    return JSONResponse(rep)


@app.post("/audit/pack-savings/refresh", dependencies=[Depends(_require_mutating_auth)])
def post_pack_savings_refresh() -> JSONResponse:
    """Re-measure pack token savings now (reads mirrors and packs; appends to the history)."""
    from auditor.pack_savings import refresh

    return JSONResponse(refresh(output_dir=_output_dir()))


@app.post("/audit/packs/gc", dependencies=[Depends(_require_mutating_auth)])
def post_pack_gc(dry_run: bool = True, force: bool = False, repo: str = "") -> JSONResponse:
    """Pack GC (#67): close open finding packs no scan reports any more as ``obsolete``, and wontfix
    packs whose code is gone or whose duplicate-of pack is closed.
    Dry run by default (``?dry_run=0`` applies); ``force`` overrides the per-repo hold."""
    from auditor import pack_gc
    from conductor.publish import public_base_url

    return JSONResponse(pack_gc.run(_output_dir(), dry_run=dry_run, force=force, repo=repo,
                                    public_base_url=public_base_url()))


@app.get("/audit/trust.json")
def get_trust_json(history: bool = False) -> JSONResponse:
    """Trust metrics (#52): false-resolve, reopen, recurrence, scan persistence, agent PR reverts, flow.
    ``?history=1`` returns the recorded headline trend instead."""
    from auditor.trust_metrics import load_history, load_report

    if history:
        return JSONResponse({"history": load_history(_output_dir())})
    report = load_report(_output_dir())
    if report is None:
        raise HTTPException(status_code=404,
                            detail="No trust metrics yet: run `ai-audit trust` or POST /audit/trust/refresh.")
    return JSONResponse(report)


class _OutcomeLabel(BaseModel):
    pack_id: str = Field(min_length=1, max_length=200)
    label: str = Field(default="", max_length=40)  # "" removes the label


@app.post("/audit/outcome-labels", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
          responses=answers(SavedPackLabel))
def post_outcome_label(body: _OutcomeLabel) -> JSONResponse:
    """Save one hand label to ``AI_AUDIT_EVAL_DIR/outcome_cause_labels.json`` (outside git)."""
    from auditor.outcome_causes import save_label

    try:
        return JSONResponse(save_label(body.pack_id, body.label, output_dir=_output_dir()))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"{body.pack_id} is not in the labelling queue") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"can't write the labels file: {exc}") from exc


_actions_refresh_lock = threading.Lock()


@app.get("/audit/actions/records.json")
def get_action_records_json(agent: str | None = None, model: str | None = None, tier: str | None = None,
                            action_type: str | None = None, repo: str | None = None, since: str | None = None,
                            until: str | None = None, group_by: str | None = None, limit: int = 500,
                            offset: int = 0) -> JSONResponse:
    """The action record (#546): one line per agent action, joined from the action log, the pack-loop run logs and
    the spend ledger, with model, tier, outcome, tokens and backed cost (``auditor/action_record.py``). Newest
    first, paged (``limit`` at most 5000); with ``group_by`` (comma-separated) one summary row per group instead.
    Serves the stored last 7 days (``auditor/usage_store.py``, with ``generated_at``): building it is seconds of
    CPU, never done in this process. Another window: ``ai-audit actions`` on the host."""
    from auditor import usage_store

    try:
        return JSONResponse(usage_store.query(
            _output_dir(), since=since, until=until, group_by=group_by, limit=limit, offset=offset,
            agent=agent, model=model, tier=tier, action_type=action_type, repo=repo))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc).strip("'\"")) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/audit/actions/summary.json")
def get_action_summary_json(group_by: str = "action_type,model,tier", agent: str | None = None,
                            model: str | None = None, tier: str | None = None, action_type: str | None = None,
                            repo: str | None = None, since: str | None = None, until: str | None = None) -> JSONResponse:
    """The action record grouped (default by action type, model and tier): count, success share, total and mean
    backed USD, tokens. Same as ``/audit/actions/records.json?group_by=``."""
    return get_action_records_json(agent=agent, model=model, tier=tier, action_type=action_type, repo=repo,
                                   since=since, until=until, group_by=group_by or "action_type,model,tier")


@app.post("/audit/actions/refresh", dependencies=[Depends(_require_mutating_auth)])
def post_actions_refresh() -> JSONResponse:
    """Rebuild the stored action record and per-agent usage now, in a child process (never this one); one at a time
    (409 while one runs). Answers a headline."""
    from auditor import usage_store

    if not _actions_refresh_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="An action record refresh is already running.")
    try:
        return JSONResponse(usage_store.refresh_isolated(_output_dir()))
    except TimeoutError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    finally:
        _actions_refresh_lock.release()


_cost_refresh_lock = threading.Lock()


@app.post("/audit/cost/refresh", dependencies=[Depends(_require_mutating_auth)])
def post_cost_refresh() -> JSONResponse:
    """Rebuild the stored cost efficiency report now, in a child process (never this one); one at a time (409 while
    one runs). Answers its headline."""
    from auditor import cost_efficiency

    if not _cost_refresh_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="A cost efficiency refresh is already running.")
    try:
        return JSONResponse(cost_efficiency.refresh_isolated(_output_dir()))
    except TimeoutError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    finally:
        _cost_refresh_lock.release()


@app.post("/audit/repro-labels", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
          responses=answers(SavedPackLabel))
def post_repro_label(body: _OutcomeLabel) -> JSONResponse:
    """Save one hand label to ``AI_AUDIT_EVAL_DIR/repro_fidelity_labels.json`` (outside git)."""
    from auditor import repro_fidelity

    try:
        return JSONResponse(repro_fidelity.save_label(body.pack_id, body.label, output_dir=_output_dir()))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"{body.pack_id} is not in the labelling queue") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"can't write the labels file: {exc}") from exc


class _PairLabel(BaseModel):
    pair_id: str = Field(min_length=3, max_length=400)
    label: str = Field(default="", max_length=40)  # "" removes the label
    round: str = Field(default="", max_length=20)  # "" is round 1; "recheck" the #336 recheck; "matched" the matcher


@app.post("/audit/recurrence-labels", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
          responses=answers(SavedPairLabel))
def post_recurrence_label(body: _PairLabel) -> JSONResponse:
    """Save one hand label to ``AI_AUDIT_EVAL_DIR/recurrence_labels.json`` (outside git), with its time."""
    from auditor import recurrence_labels

    try:
        return JSONResponse(recurrence_labels.save_label(body.pair_id, body.label, output_dir=_output_dir(),
                                                         round_=body.round))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"{body.pair_id} is not in the labelling queue") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"can't write the labels file: {exc}") from exc


class _HarmLabel(BaseModel):
    id: str = Field(min_length=3, max_length=600)
    label: str = Field(max_length=40)
    note: str = Field(default="", max_length=500)
    fix: str = Field(default="", max_length=64)  # the PR's commit the label is about, when it is one of several


@app.post("/audit/trust/harm-labels", dependencies=[Depends(_require_person_auth)], tags=[UI_TAG],
          responses=answers(SavedHarmLabel))
def post_harm_label(body: _HarmLabel) -> JSONResponse:
    """Append one harm label to ``harm_labels.jsonl``. The next ranks refresh reads it (``autonomy.refresh``)."""
    from auditor import harm_context, harm_labels

    by = action_log.caller() or "person"
    try:
        out = _output_dir()
        fix = harm_context.full_fix(harm_labels.candidates(out), body.id, body.fix, out)
        return JSONResponse(harm_labels.add(body.id, body.label, by=by, note=body.note, fix=fix, output_dir=out))
    except ValueError as exc:  # LabelError, or a fix that isn't the PR's
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"can't write the harm labels: {exc}") from exc


class _IntroducedLabel(BaseModel):
    id: str = Field(min_length=3, max_length=200)
    label: str = Field(max_length=40)
    note: str = Field(default="", max_length=500)


@app.post("/audit/introduced-labels", dependencies=[Depends(_require_person_auth)], tags=[UI_TAG],
          responses=answers(SavedIntroducedLabel))
def post_introduced_label(body: _IntroducedLabel) -> JSONResponse:
    """Append one label to ``introduced_labels.jsonl`` (the latest per pack wins). Changes no pack or gate."""
    from auditor import introduced_labels

    by = action_log.caller() or "person"
    try:
        return JSONResponse(introduced_labels.add(body.id, body.label, by=by, note=body.note,
                                                  output_dir=_output_dir()))
    except introduced_labels.LabelError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"can't write the introduced labels: {exc}") from exc


@app.get("/audit/trust/eval.json")
def get_trust_eval_json() -> JSONResponse:
    """Reliability gates (#63): pass / fail / insufficient data / not built, plus the epic's exit criteria."""
    from auditor.trust_eval import REPORT_NAME

    path = Path(_output_dir()) / REPORT_NAME
    if not path.exists():
        raise HTTPException(status_code=404, detail="No trust eval yet: run `ai-audit eval trust`.")
    return JSONResponse(json.loads(path.read_text(encoding="utf-8")))


@app.get("/audit/trust/policy.json")
def get_trust_policy_json() -> JSONResponse:
    """The trust policy (#546), assembled now from the config, constants and reports the code loads. Read-only.
    500 when the autonomy config is invalid: then nothing that decides autonomy can run either."""
    from auditor import trust_policy
    from auditor.comparisons import ComparisonsError

    try:
        return JSONResponse(trust_policy.build(_output_dir()))
    except ComparisonsError as exc:
        raise HTTPException(status_code=500, detail=f"the comparisons config is invalid: {exc}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"the autonomy config is invalid: {exc}") from exc


_comparisons_refresh_lock = threading.Lock()


@app.post("/audit/trust/comparisons/refresh", dependencies=[Depends(_require_mutating_auth)])
def post_trust_comparisons_refresh() -> JSONResponse:
    """Rebuild the stored comparisons report now, in a child process (never this one); one at a time (409 while one
    runs). Answers its headline: resolved/attempted per arm."""
    from auditor import comparison_report
    from auditor.comparisons import ComparisonsError

    if not _comparisons_refresh_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="A comparisons refresh is already running.")
    try:
        return JSONResponse(comparison_report.refresh_isolated(_output_dir()))
    except TimeoutError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ComparisonsError as exc:
        raise HTTPException(status_code=500, detail=f"the comparisons config is invalid: {exc}") from exc
    finally:
        _comparisons_refresh_lock.release()


@app.post("/audit/trust/refresh", dependencies=[Depends(_require_mutating_auth)])
def post_trust_refresh(github: bool = False) -> JSONResponse:
    """Recompute trust metrics now (``?github=1`` also re-lists agent PRs); appends to the history. 503, with
    the last report kept, when the build lost the scans or the mirrors that report had."""
    from auditor.trust_metrics import LostInputs, refresh

    try:
        return JSONResponse(refresh(_output_dir(), refresh_github=github)["headline"])
    except LostInputs as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/audit/topology.json")
def get_service_topology_json() -> FileResponse:
    """Return the structured JSON sidecar for the latest topology.  404 if absent."""
    path = Path(_output_dir()) / "service_topology.json"
    if not path.exists():
        raise HTTPException(
            status_code=404,
            detail="Service topology JSON has not been generated yet.",
        )
    return FileResponse(path, media_type="application/json")


class _ValidateRequest(BaseModel):
    repo: str
    timeout_s: int = 120


# ── validation slots ─────────────────────────────────────────────────────────
# validate_patch runs a project's tests twice (patched and base) plus the repro, for minutes. Past
# a few at once they starve each other and the thread pool every other route shares, and agents
# that time out and retry stack duplicates behind them. Over the cap the API answers 429 with
# Retry-After instead of queueing (a queued request still holds a thread). Which one starts: auditor/validate_slots.py.
# The wait grows with the refusals of the last minute and is jittered, so many waiting agents spread out
# instead of all coming back every 30 s (2026-12-03 to 12-09: 655 of 3,335 requests were refusals).
VALIDATE_RETRY_AFTER_S = 30      # the least a refusal asks for
VALIDATE_RETRY_AFTER_MAX_S = 240
_REFUSALS_PER_STEP = 4           # refusals a minute for each further 30 s
_validate_refusals: deque[float] = deque(maxlen=500)
_validate_refusals_lock = threading.Lock()


def _retry_after_s(now: float) -> int:
    """Seconds a refused validation should wait: VALIDATE_RETRY_AFTER_S when the validator was quiet, more the more
    refusals the last minute saw, plus up to a third so clients refused together don't return together."""
    with _validate_refusals_lock:
        while _validate_refusals and now - _validate_refusals[0] > 60:
            _validate_refusals.popleft()
        steps = len(_validate_refusals) // _REFUSALS_PER_STEP
        _validate_refusals.append(now)
    wait = min(VALIDATE_RETRY_AFTER_S * (1 + steps), VALIDATE_RETRY_AFTER_MAX_S)
    return wait + random.randint(0, wait // 3)  # spacing retries, not a secret


async def _validated_repo(http: Request) -> str:
    """The repo a validation's body names, or "" when the body can't say (the route then answers 422)."""
    try:
        body = await http.json()
    except ValueError:
        return ""
    repo = body.get("repo") if isinstance(body, dict) else None
    return repo if isinstance(repo, str) else ""


def _validation_slot(repo: str = Depends(_validated_repo)):
    slots = validate_slots.SLOTS
    if not slots.take(repo):
        action_log.refuse("validate_busy")
        wait = _retry_after_s(time.monotonic())
        raise HTTPException(
            status_code=429,
            detail=(f"{slots.running()} validations are already running. Retry in "
                    f"{wait}s (the Retry-After header), not sooner; the patch was not applied."),
            headers={"Retry-After": str(wait)},
        )
    try:
        yield
    finally:
        slots.give(repo)


@app.post("/audit/validate", dependencies=[Depends(_require_mutating_auth), Depends(_validation_slot)])
def validate_repo(request: _ValidateRequest) -> JSONResponse:
    """Run the test/lint suite for a configured repository.

    Returns immediately with skipped=true when the repo path is read-only
    (e.g. SSHFS mount) or when no test runner is found.
    """
    from auditor.validator import validate_repo as _validate

    cfg = load_ecosystem_config()
    repo = next((r for r in cfg.repos if r.name == request.repo), None)
    if repo is None:
        raise HTTPException(
            status_code=404,
            detail=f"Repo {request.repo!r} not found in ecosystem config.",
        )

    try:
        result = _validate(repo, timeout_s=max(10, min(request.timeout_s, test_timeout_s())))
    except Exception as exc:
        logger.exception("validate failed for repo %r", request.repo)
        raise HTTPException(status_code=500, detail="Validation failed; see the audit-api log.") from exc

    return JSONResponse({
        "repo": request.repo,
        "passed": result.passed,
        "skipped": bool(result.skipped_reason),
        "tool": result.tool,
        "duration_ms": result.duration_ms,
        "errors": result.errors,
        "raw_output": result.raw_output[-4000:],
        "skipped_reason": result.skipped_reason,
    })


class _DiffAuditRequest(BaseModel):
    repo: str
    diff: str = ""
    compare_branch: str = ""
    # Nobody waits on the answer: review-cache misses go out as one Message Batch (half price) and the answer is
    # ``pending`` with the batch ids; the same request, sent again once the batch has ended, reads the reviews
    # from the cache. Off (the default), every miss is one call now, as before.
    background: bool = False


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

@app.get("/audit/merge")
def merge_hook_status() -> JSONResponse:
    """Pending / running / recent lightweight merge-to-dev refreshes."""
    from auditor.merge_hook import get_scheduler

    return JSONResponse(get_scheduler().status())


@app.post("/audit/merge", status_code=202, dependencies=[Depends(_require_mutating_auth)])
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


@app.post("/audit/hooks/github")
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


@app.post("/audit/diff", dependencies=[Depends(_require_mutating_auth)])
def audit_diff(request: _DiffAuditRequest) -> JSONResponse:
    """Audit the files touched by a unified diff.

    Supply either ``diff`` (raw unified diff text) or ``compare_branch``
    (generates ``git diff <branch>...HEAD`` from the configured repo path). With ``background``, reviews not
    cached yet are sent as a Message Batch: the answer is ``status: pending`` with ``pending_batches`` (waiting,
    not failed), and the same request sent again after the batch ends answers from the cache.
    """
    from auditor.diff_auditor import blind_reason, get_diff_from_branch, run_diff_audit
    from auditor.repo_resolver import resolve_repo_path

    cfg = load_ecosystem_config()
    repo = next((r for r in cfg.repos if r.name == request.repo), None)
    if repo is None:
        raise HTTPException(
            status_code=404,
            detail=f"Repo {request.repo!r} not found in ecosystem config.",
        )

    if request.compare_branch:
        try:
            repo_path = resolve_repo_path(repo)
            diff_text = get_diff_from_branch(repo_path, request.compare_branch)
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    elif request.diff:
        diff_text = request.diff
    else:
        raise HTTPException(
            status_code=422,
            detail="Provide 'diff' (unified diff text) or 'compare_branch'.",
        )

    if not diff_text.strip():
        from conductor.publish import public_base_url

        now = datetime.now(timezone.utc)
        diff_run_id = f"diff-{request.repo}-{now.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
        return JSONResponse({
            "repo": request.repo,
            "run_id": diff_run_id,
            "audited": True,
            "status": "audited",
            "unreviewed_files": [],
            "files_changed": 0,
            "files_affected": 0,
            "directly_changed": [],
            "transitively_affected": [],
            "units_analyzed": 0,
            "findings": [],
            "agent_packs": [],
            "packs_url": f"{public_base_url()}/audit/packs?repo={request.repo}",
            "generated_at": now.isoformat(),
            "message": "Diff is empty — nothing to audit.",
        })

    try:
        result = run_diff_audit(repo, diff_text, background=request.background)
    except Exception as exc:
        logger.exception("diff-audit failed for repo %r", request.repo)
        raise HTTPException(status_code=500, detail="Diff audit failed; see the audit-api log.") from exc

    from auditor.agent_pack import emit_packs_from_findings
    from conductor.publish import public_base_url

    # one id per invocation, so two diff audits of a repo never share (or overwrite) a run's packs
    diff_run_id = f"diff-{request.repo}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
    packs = []
    # A diff the model couldn't review is not a clean one (#289): say so, and emit no packs from it, the same
    # rule the merge refresh follows.
    # Files whose reviews wait in a batch are judged apart, as the merge refresh does: waiting, not blind.
    in_flight = set(getattr(result, "pending_files", None) or [])
    # the review already ran: a mirror that can't be resolved now must not turn that into a 500
    try:
        repo_path = resolve_repo_path(repo)
    except Exception:
        logger.exception("diff-audit: repo path for %r unavailable after the review", request.repo)
        repo_path = None
    # whether the review was blind can't be told without the mirror: that is not a clean review either (#289)
    blind = "the mirror couldn't be read after the review, so its coverage couldn't be checked"
    waiting: list[str] = []
    packs_error = ""
    if repo_path is not None:
        try:
            blind = blind_reason(result, repo_path, waiting=in_flight)
            waiting = list(getattr(result, "pending_batches", None) or []) if not blind else []
            packs = [] if blind or waiting else emit_packs_from_findings(
                result.findings,
                output_dir=_output_dir(),
                repo_path=repo_path,
                kind="diff_audit",
                run_id=diff_run_id,
                directly_changed=sorted(result.impact.directly_changed),
                transitively_affected=sorted(result.impact.transitively_affected),
                public_base_url=public_base_url(),
                ingest_rag=False,
            )
        except Exception:
            logger.exception("failed to emit agent packs for diff-audit %r", request.repo)
            packs_error = "the review ran, but its packs couldn't all be written; see the audit-api log"

    return JSONResponse({
        "repo": result.repo,
        "run_id": diff_run_id,
        "audited": not blind and not waiting,
        "status": "not_audited" if blind else "pending" if waiting else "audited",
        "unreviewed_files": sorted(result.unreviewed_files),
        **({"message": f"not audited: {blind}; no packs emitted"} if blind else {}),
        **({"pending_batches": waiting, "pending_files": sorted(in_flight),
            "message": (f"pending: {len(in_flight)} file(s) wait for reviews in batch {', '.join(waiting)} "
                        "(at most 24 h); send the same request again once it ends; no packs emitted")}
           if waiting else {}),
        "files_changed": len(result.impact.directly_changed),
        "files_affected": len(result.impact.transitively_affected),
        "directly_changed": sorted(result.impact.directly_changed),
        "transitively_affected": sorted(result.impact.transitively_affected)[:100],
        "units_analyzed": len(result.units_analyzed),
        "findings": [asdict(f) for f in result.findings],
        "agent_packs": [p.work_item_id for p in packs],
        **({"packs_error": packs_error} if packs_error and not blind else {}),
        "packs_url": f"{public_base_url()}/audit/packs?repo={request.repo}",
        "generated_at": result.generated_at,
    })


def _export_clean_tree(repo_path: Path, dest: Path, base: Any = None) -> str:
    """Write the committed tree of *repo_path*'s ``dev`` tip to *dest*; returns the ref used.

    *base* (a :class:`auditor.validate_base.BaseRef`) pins the commit; without it ``origin/dev``
    (else ``HEAD``) of the mirror is used as-is, with no fetch. Only reads the mirror. A path that
    isn't a git checkout is copied (``"copy"``)."""
    from auditor.validate_base import export_tree, resolve_base

    base = base or resolve_base(repo_path, fetch=False)
    export_tree(base, repo_path, dest)
    return base.ref


def _lazy_clean_tree(repo_path: Path, dest: Path, base: Any, *, what: str, repo: str) -> Callable[[], Path | None]:
    """A callable exporting *base* to *dest* on its first call and returning *dest* (None if it failed).

    A failed export is remembered and its partial directory removed, so a later call never mistakes
    a half-written tree for the clean dev tree."""
    state: dict[str, Path | None] = {}

    def tree() -> Path | None:
        if "tree" not in state:
            try:
                _export_clean_tree(repo_path, dest, base)
                state["tree"] = dest
            except Exception as exc:  # no tree: the caller goes without one
                logger.warning("validate_patch: no %s tree for %s: %s", what, repo, exc, exc_info=True)
                shutil.rmtree(dest, ignore_errors=True)
                state["tree"] = None
        return state["tree"]

    return tree


def _base_fields(base: Any, repo: str, output_dir: str | Path) -> dict[str, Any]:
    """Response fields naming the commit a patch was validated on and whether it is current."""
    from auditor.merge_poll import load_state, merge_poll_state_path
    from auditor.validate_base import staleness

    out: dict[str, Any] = {
        "base_ref": base.ref, "base_sha": base.sha, "base_source": base.source, "base_fresh": base.fresh,
    }
    if base.fetch_error:
        out["base_fetch_error"] = base.fetch_error
    try:
        polled = (load_state(merge_poll_state_path(output_dir)).get("repos") or {}).get(repo) or {}
        out.update(staleness(base, str(polled.get("sha") or "")))
    except Exception as exc:  # staleness is informational
        logger.warning("validate_patch: staleness check failed for %s: %s", repo, exc, exc_info=True)
    return out


def _patch_paths(patch_file: Path, cwd: Path) -> list[str]:
    """Paths a unified diff touches (new side), from ``git apply --numstat -z``.

    ``-z`` records are NUL-terminated and never C-quoted, so names with non-ASCII characters,
    tabs, newlines or `` => `` come back exactly. A git failure raises instead of reading as
    "the patch touches nothing"."""
    try:
        r = subprocess.run(["git", "apply", "--numstat", "-z", str(patch_file)], cwd=cwd, capture_output=True,
                           timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("git apply --numstat gave no answer in 60s") from exc
    if r.returncode != 0:
        raise RuntimeError(f"git apply --numstat failed: {r.stderr.decode('utf-8', 'replace').strip()[:400]}")
    out: list[str] = []
    for rec in r.stdout.split(b"\0"):
        parts = rec.split(b"\t", 2)
        if len(parts) == 3 and parts[2]:
            out.append(os.fsdecode(parts[2]))
    return out


MAX_PACKS_PER_VALIDATION = 25


def _request_pack_ids(request: "_ValidatePatchRequest") -> list[str]:
    """``pack_id`` then ``pack_ids``, blanks and repeats dropped, order kept."""
    seen: list[str] = []
    for pid in [request.pack_id or "", *request.pack_ids]:
        pid = str(pid or "").strip()
        if pid and pid not in seen:
            seen.append(pid)
    return seen


class _ValidatePatchRequest(BaseModel):
    repo: str
    patch: str
    # seconds per test run; unset or above it, validate.test_timeout_s (config/limits.yaml, 1200). A timeout leaves a
    # PR labelled awaiting-evidence (house rules §2), and repeated ones on a commit open the timeout circuit
    timeout_s: int | None = Field(default=None, ge=1)
    pack_id: str | None = None  # when set and validation passes with evidence, the pack is marked resolved
    # more packs one patch fixes: the suite runs once and each pack is judged on its own evidence
    pack_ids: list[str] = Field(default_factory=list, max_length=MAX_PACKS_PER_VALIDATION)
    # which of the patch's tests are each pack's evidence ({pack id: [test id or test file]}); a test id
    # without its [case] names every parametrized case. With several packs, unnamed packs get the tests
    # whose file names their cited module (#127); a lone unnamed pack is judged on all of them.
    pack_tests: dict[str, list[str]] = Field(default_factory=dict, max_length=MAX_PACKS_PER_VALIDATION)
    # where each pack's failing input comes from, and the code that lets it through ({pack id: text}, #696):
    # recorded with a repro resolution (``repro_reach``), read by nothing that decides
    way_in: dict[str, str] = Field(default_factory=dict, max_length=MAX_PACKS_PER_VALIDATION)

    @model_validator(mode="before")
    @classmethod
    def _bare_test_list(cls, data: Any) -> Any:
        """A bare list of tests (or a bare way_in) means the request's one pack's: agents send it that way, and with
        one pack it can mean nothing else. With several packs (or none) it is refused, as any wrong shape is."""
        if isinstance(data, dict):
            ids = {str(i) for i in (data.get("pack_id"), *(data.get("pack_ids") or [])) if i}
            for key, bare in (("pack_tests", list), ("way_in", str)):
                if isinstance(data.get(key), bare) and len(ids) == 1:
                    data = {**data, key: {next(iter(ids)): data[key]}}
        return data

    @model_validator(mode="after")
    def _check_pack_cap(self) -> "_ValidatePatchRequest":
        total = len(_request_pack_ids(self))
        if total > MAX_PACKS_PER_VALIDATION:
            raise ValueError(f"at most {MAX_PACKS_PER_VALIDATION} distinct packs per validation (got {total})")
        return self

    # classify changes as equivalent / behaviour change / "trust me" (None: AI_AUDIT_VALIDATE_SEMANTIC)
    semantic_check: bool | None = None
    # why this fix can't carry a failing-then-passing test (≥ 20 chars); recorded on the pack (#58)
    evidence_waiver: str | None = None
    # A person's note (≥ 40 chars) that they reviewed a patch re-landing a recent revert against the
    # revert's reason (auditor/reland.py); recorded on the pack. Agents must never set it themselves:
    # it exists so a revert stands against automated loops until a person says otherwise. A blank note is
    # none; a shorter one is refused here (422) rather than held quietly, and an agent token below admin
    # can't send one at all (validate_patch_endpoint, 403). The MCP tool doesn't offer it.
    reland_reviewed: str | None = None
    # apply the patch to this commit (an ancestor of dev) instead of the dev tip, for a fix that
    # has merged already; the "before" runs use it too (#91). None: the dev tip, as before.
    base_ref: str | None = None
    # re-check a fix that was resolved on a waiver or left unverified (``ai-audit revalidate``):
    # stronger evidence is recorded on the pack, anything else leaves it exactly as it was
    revalidate: bool = False
    # a PR's diff sent again without the waiver or pack_tests its agent sent (the merge bot, auditor/merge_bot.py): it
    # may resolve a pack, but falling short never undoes the status the pack has, as for the host's own jobs
    replay: bool = False
    # who made the patch, as ``<tool>[:<model>]`` (the ``Agent:`` trailer's form): kept on each pack's
    # attempt so the next agent can tell its own tries from another's (#231). Self-reported, so it is
    # display only: merge trust takes the token's agent (auditor/merge_trust.py), never this. None: ``unknown``.
    agent: str | None = None
    # run every test env of this request on this Python minor version (``3.12``, #1484): one the repo's own CI
    # tests and its requires-python allows, checked on the unpatched tree (else 400). For behaviour that differs by
    # version, so a repro can fail on dev where CI would. None: the image's interpreter, or what requires-python asks.
    python: str | None = None

    @field_validator("python")
    @classmethod
    def _python_minor(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        if not re.fullmatch(r"3\.\d{1,2}", value.strip()):
            raise ValueError("python is a minor version, e.g. 3.12")
        return value.strip()

    @field_validator("agent")
    @classmethod
    def _agent_id(cls, value: str | None) -> str | None:
        from auditor.trailers import parse_agent

        if value is None or not value.strip():
            return None
        if not (aid := parse_agent(value)):
            raise ValueError("not an agent id: want <tool>[:<model>] (letters, digits, . _ -), e.g. cursor or "
                             "claude-code:claude-opus-5.5")
        return aid

    @field_validator("reland_reviewed")
    @classmethod
    def _reland_note(cls, value: str | None) -> str | None:
        from auditor.reland import MIN_REVIEW_CHARS

        if value is None or not value.strip():
            return None
        if len(value.strip()) < MIN_REVIEW_CHARS:
            raise ValueError(f"a reland review is a person's note of at least {MIN_REVIEW_CHARS} characters "
                             "saying what was checked against the revert's reason")
        return value.strip()


def _load_pack_for_repo(pack_id: str, repo: str) -> tuple[dict[str, Any] | None, str]:
    """The pack, or ``(None, reason)`` when it is missing or doesn't apply to *repo*."""
    from auditor.agent_pack import load_pack

    data = load_pack(_output_dir(), pack_id)
    if data is None:
        return None, "pack not found"
    pack_repo = str((data.get("repo") or {}).get("name") or "")
    impacted = list((data.get("impact") or {}).get("impacted_repos") or [])
    if data.get("kind") == "world_model" or repo not in {pack_repo, *impacted}:
        return None, "pack does not apply to this repo"
    return data, ""


def _resolve_pack_after_validation(
    pack_id: str, *, repo: str, tool: str, status: str = "resolved", note: str = "",
    evidence: dict[str, Any] | None = None, expect: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Set *pack_id* to *status* (resolved, or unverified when the evidence fell short) after a
    passing validate_patch, recording the evidence on the pack. Never raises."""
    from datetime import datetime, timezone

    from auditor.agent_pack import PersonClosed, ValidatedPass, refresh_pack_rag, update_pack_status
    from conductor.publish import public_base_url

    out = _output_dir()
    try:
        data, why = _load_pack_for_repo(pack_id, repo)
        if data is None:
            return {"id": pack_id, "updated": False, "reason": why}
        ver = {"evidence": {**evidence, "at": datetime.now(timezone.utc).isoformat()}} if evidence else None
        updated = update_pack_status(
            out,
            pack_id,
            status,
            note or f"validate_patch passed (repo={repo}, tool={tool})",
            public_base_url=public_base_url(),
            verification_updates=ver,
            expect=expect,
            via_validate_patch=ValidatedPass(repo=repo, tool=tool, pack_id=pack_id),
        )
    except PersonClosed as exc:  # the run stands and is kept as an attempt; only the person's reopening makes it count
        return {"id": pack_id, "updated": False, "refused": "person_closed", "reason": str(exc)}
    except Exception as exc:  # closure is best-effort; the validation result stands
        logger.warning("could not set pack %s to %s: %s", pack_id, status, exc, exc_info=True)
        return {"id": pack_id, "updated": False, "reason": str(exc)}
    if updated is None:  # an expect/status mismatch: nothing changed, nothing to re-send
        return {"id": pack_id, "updated": False, "status": status}
    # The status the writer stored, not the one asked for: a class pack's pass is progress (in_progress), not resolved.
    result: dict[str, Any] = {"id": pack_id, "updated": True, "status": str(updated.get("status") or status)}
    # The status is persisted by now, so a RAG outage must not report it as not updated.
    try:
        refresh_pack_rag(out, updated)  # a resolved pack leaves the RAG collection; unverified stays
    except Exception as exc:  # the status is saved; a RAG outage only marks it unrefreshed
        logger.warning("pack %s set to %s, but its RAG refresh failed: %s", pack_id, status, exc, exc_info=True)
        result["rag_refreshed"] = False
    return result


def _reland_scan(readings: list[str], base: Any) -> tuple[list[dict[str, Any]], str]:
    """Recent reverts on *base* that any of *readings* (one change, written different ways) re-lands
    (``auditor.reland``), or why the check was skipped."""
    from auditor import reland

    if base is None or base.git_dir is None:
        return [], "skipped: the base isn't a git checkout"
    found: tuple[list[dict[str, Any]], str] = ([], "")
    for patch in filter(None, readings):
        found = reland.check(patch, base.git_dir, base.sha or base.ref, prefix=base.prefix)
        if found[0]:
            break
    return found


def _sources_named_as_tests(
    changed: list[str],
    fresh_base: Callable[[], Path | None],
    cited: list[str] | tuple[str, ...] = (),
) -> frozenset[str]:
    """The files in *changed* or *cited* that only their name makes a test, as the untouched base has them
    (``structure.sources_named_as_tests``). The base is read only when a file's name asks for it."""
    from auditor import evidence
    from auditor.change_kinds import named_like_a_test
    from auditor.structure import sources_named_as_tests

    asked = {p for p in changed if named_like_a_test(p)}
    rel_cited = {c for c in cited if c and not c.startswith("/") and named_like_a_test(c)}
    abs_cited = [
        c for c in cited
        if c.startswith("/")
        and not (evidence.TEST_SEGMENTS & set(c.split("/")[:-1]))
        and named_like_a_test(c.rsplit("/", 1)[-1])
    ]
    if not (asked or rel_cited or abs_cited):
        return frozenset()
    base = fresh_base()
    if base is None:
        return frozenset()
    all_sources = sources_named_as_tests(base)
    return frozenset(
        s for s in all_sources
        if s in asked or s in rel_cited or any(evidence.suffix_match_non_test_parent(c, s) for c in abs_cited)
    )


def _shared_repro(
    request: "_ValidatePatchRequest", pid: str, pack: dict[str, Any], cache: dict[str, Any], *, tool: str,
    changed: list[str], tree: Path, fresh_base: Any, venv_cache: Path, node_cache: Path, timeout_s: int,
    tests: dict[str, Any] | None,
) -> tuple[dict[str, Any], Any]:
    """The patch's files by kind, and the request's one repro run where *pack*'s decision reads it, else None. *cache*
    holds that run and the sources, so every pack of the request gets the same ones."""
    from auditor import evidence

    if "sources" not in cache:  # before the first repro run, which copies the patch's tests onto this tree
        req_ids = _request_pack_ids(request) or [pid]
        cited_paths = [
            evidence.cited_rel(p)
            for rid in req_ids
            if (p := (pack if rid == pid else _load_pack_for_repo(rid, request.repo)[0])) is not None
        ]
        cache["sources"] = _sources_named_as_tests(changed, fresh_base, cited_paths)
    sources = cache["sources"]
    ch = evidence.classify_changes(changed, sources)
    # With a waiver too: it is the last resort (evidence.decide), so the tests get their chance to show the bug.
    # Docs or config with a test counts too: the dev tree keeps the old config, so a test can fail there.
    # A pack that needs no repro gets the run only where the patched run alone doesn't count (a project left to
    # lint, #1032): there a test failing on dev is the evidence, and elsewhere the run would cost a dev-side run
    # for nothing.
    # Not for packs whose decision never reads one: those a scan judges, ones citing a test, and the kinds that stay
    # in progress whatever the evidence (below).
    wants_repro = (
        bool(ch["code"])
        if pack.get("kind") == "verification"
        else (
            evidence.needs_repro(pack)
            or (
                pack.get("kind") not in evidence.SCAN_JUDGED_KINDS | {"extraction", "readiness"}
                and not evidence.is_test_file(evidence.cited_rel(pack, changed, sources), sources)
                and not evidence.tests_ran(tool, tests)
            )
        )
    )
    if not (wants_repro and ch["tests"] and (ch["code"] or ch["non_code"])):
        return ch, None
    if "repro" not in cache:
        cache["repro"] = evidence.run_repro(tree, fresh_base, ch["tests"], venv_cache=venv_cache,
                                            node_cache=node_cache, timeout_s=timeout_s, changed=changed,
                                            sources=sources)
    return ch, cache["repro"]


def _judge_evidence(
    request: "_ValidatePatchRequest", *, tool: str, changed: list[str], tree: Path, fresh_base: Any,
    base_sha: str, venv_cache: Path, node_cache: Path, timeout_s: int,
    pack_id: str | None = None, repro_cache: dict[str, Any] | None = None, multi: bool = False,
    structure_scans: Any = None, judge_trees: Callable[[], tuple[Path | None, Path | None]] | None = None,
    tests: dict[str, Any] | None = None, lint_only_why: list[str] | None = None,
    reland_scan: Callable[[], tuple[list[dict[str, Any]], str]] | None = None,
    already_on_dev: Callable[[str, frozenset[str]], dict[str, str] | None] | None = None,
) -> dict[str, Any]:
    """Run the evidence bar (#58) for a passing patch and set the pack resolved or unverified.
    *repro_cache* shares one repro run between the packs of a multi-pack request: the patch's
    tests on the dev tree give the same answer whichever pack asks. With *multi*, each pack is
    judged only on the tests that are its own (``evidence.for_pack``, #127), and so is a lone pack: its
    tests are the ones whose file names its module, or the ones ``pack_tests`` names."""
    from auditor import evidence

    pid = request.pack_id or "" if pack_id is None else pack_id
    pack, why = _load_pack_for_repo(pid, request.repo)
    if pack is None:
        return {"pack": {"id": pid, "updated": False, "reason": why}}
    cache = repro_cache if repro_cache is not None else {}
    ch, repro = _shared_repro(request, pid, pack, cache, tool=tool, changed=changed, tree=tree, fresh_base=fresh_base,
                              venv_cache=venv_cache, node_cache=node_cache, timeout_s=timeout_s, tests=tests)
    sources = cache["sources"]
    named = request.pack_tests.get(pid)
    matched = False
    if repro is not None:
        # Every pack is judged on its own tests, alone or not: one diff fixing two things must not let either
        # fix vouch for the other. A lone pack that cites no file has nothing to match tests against, so it
        # keeps the whole run; pack_tests names a pack's tests when its test doesn't name its module.
        if multi or named or evidence.cites_a_file(pack):
            repro = evidence.for_pack(repro, pack, tree, named=named)
            matched = not named
    verdict = None
    prop_verdict = None
    if pack.get("kind") in evidence.STRUCTURE_KINDS and structure_scans is not None:
        from auditor.structure import judge

        if "structure" not in cache:
            cache["structure"] = structure_scans()
        verdict = judge(pack, *cache["structure"])
    elif pack.get("kind") == "cortex_dedupe" and judge_trees is not None:
        from auditor import shared_helpers

        dev_tree, patched_tree = judge_trees()
        verdict = (shared_helpers.judge(pack, dev_tree, patched_tree) if dev_tree and patched_tree else
                   {"gone": False, "reason": "couldn't check for the copy: no dev or patched tree to scan"})
    elif pack.get("kind") == "verification":
        if judge_trees is not None:
            dev_tree, patched_tree = judge_trees()
            if dev_tree and patched_tree:
                prop_verdict = evidence.judge_property_tests(
                    patched_tree,
                    evidence.property_test_candidates(changed, sources),
                    pack,
                    named=named,
                    base_tree=dev_tree,
                )
                matched = not named and evidence.cites_a_file(pack)
            else:
                prop_verdict = {
                    "verified": False,
                    "framework": "",
                    "targets": [],
                    "reason": "couldn't check property tests: no clean dev or patched tree to scan",
                }
        else:
            prop_verdict = {
                "verified": False,
                "framework": "",
                "targets": [],
                "reason": "couldn't check property tests: no clean dev or patched tree to scan",
            }
    relands: list[dict[str, Any]] = []
    relands_check = ""
    if reland_scan is not None:
        if "relands" not in cache:
            cache["relands"] = reland_scan()
        relands, relands_check = cache["relands"]
    from auditor import tripwire

    if (wire := tripwire.active()) is not None and wire.tripped:  # the repro runs read a decoy: nothing moves
        return {"pack": {"id": pid, "updated": False, "reason": wire.reason()}}
    d = evidence.decide(pack, tool=tool, changed=changed, repro=repro, waiver=request.evidence_waiver or "",
                        base_sha=base_sha, structure=verdict, property_check=prop_verdict,
                        tests=tests, relands=relands,
                        relands_check=relands_check, reland_reviewed=request.reland_reviewed or "",
                        lint_only_why=lint_only_why, sources=sources)
    if request.base_ref:
        d.evidence["base_ref"] = request.base_ref.strip()
    if request.python:
        from auditor.validator import other_pythons

        d.evidence["python"] = request.python  # the interpreter the request chose for its test envs
        if others := other_pythons():
            # a project whose requires-python (as patched) rules that version out ran on its own pick: said here,
            # so what ran there is never read as evidence about the request's version
            d.evidence["python_other"] = others
    if d.kind in evidence.TEST_KINDS:
        d.evidence["tests_from"] = "named" if named else "matched" if d.kind in ("repro", "property") and matched else "whole_run"
    if d.kind == "repro" and repro is not None:
        # The tests the decision rested on, as patched (#261): a labeller later judges the test the bar ran.
        d.evidence["repro_sources"] = evidence.repro_test_sources(tree, repro.repro, ch["tests"])
        from auditor import repro_reach

        # How the repro reaches the code, and the agent's word on where its input comes from (#696): recorded only.
        d.evidence["reach"] = repro_reach.record(tree, repro.repro, request.way_in.get(pid, ""))
    if request.revalidate:
        return _upgrade_evidence(request, pack, d, tool=tool, pack_id=pid)
    status = d.status
    before = _fixed_before_report(pack, already_on_dev, sources) if d.status == "resolved" and request.base_ref else None
    if before is not None:
        # The fix was on dev before the finding was first made: the finding was wrong when it was made, and
        # replaying the old fix proves that fix, not this pack. Closed as obsolete, never a resolve.
        status = "obsolete"
        d.evidence["fixed_before_report"] = before
        note = (f"already fixed before it was reported: dev held this fix at {before['commit'][:12]} "
                f"({before['at']}), before the finding was first made ({before['reported_at']}); "
                f"validate_patch proved it on base {request.base_ref.strip()} (repo={request.repo}, tool={tool})")
    elif d.status == "resolved":
        note = f"validate_patch passed (repo={request.repo}, tool={tool}, evidence={d.kind})"
    else:
        note = f"validate_patch passed, unverified (repo={request.repo}, tool={tool}): {d.reason}"
    if status != "obsolete":
        if pack.get("kind") == "extraction":
            # One PR of several (the shared function, then one per consumer): the pack closes when the
            # nightly sync finds no copy left on dev (auditor.extraction.sync_packs), not on a first pass.
            status = "in_progress"
            note = f"{note}; extraction stays in progress until no copy is left on dev"
        elif pack.get("kind") == "readiness":
            # A readiness pack (#545) is done when its check passes on dev, which only the nightly readiness run
            # sees (auditor.readiness_packs.sync_packs): CI green, or a workflow that runs, can't be shown by a patch.
            status = "in_progress"
            note = f"{note}; readiness stays in progress until its check passes on dev"
    had = pack.get("status")
    if request.replay or action_log.caller().startswith("job:"):
        # The nightly sweeper and the merge bot replay a PR's diff without the waiver or pack_tests its agent sent:
        # less evidence than the pack resolved on is no reason to undo it. A revert since then still is, but not for a readiness or
        # extraction pack (in_progress here): those resolve on what dev holds, which an open PR says nothing about.
        stays = "resolved on the evidence it has" if had == "resolved" and (
            status == "in_progress" or (status == "unverified" and not relands)) else ""
        if status in ("unverified", "in_progress") and had in ("wontfix", "obsolete"):
            stays = str(had)  # closed while its PR was open: a replay that proves nothing doesn't reopen it
        if status == "unverified" and had in HOLDING_STATUSES:
            stays = str(had)  # an agent holds it, to write the missing test say: a replay doesn't free it for another
        if stays:
            return {"pack": {"id": pid, "updated": False, "stays": str(had), "evidence": d.kind,
                             "reason": f"{d.reason} (the pack stays {stays})"}}
    out = _resolve_pack_after_validation(pid, repo=request.repo, tool=tool, status=status,
                                         note=note, evidence=d.evidence)
    out["evidence"] = d.kind
    if "refused" not in out:  # else the refusal is what the agent must read: a person closed the pack
        out["reason"] = d.reason
    # Only where the pack did resolve on it: not an extraction or readiness pack left in progress, nor a write
    # that didn't happen.
    if d.kind == "waiver" and out.get("updated") and out.get("status") == "resolved":
        out["follow_up"] = evidence.WAIVER_FOLLOW_UP
    return {"pack": out, "evidence": evidence.for_response(d.evidence)}


def _first_reported(pack: dict[str, Any]) -> str:
    """When the pack's finding was first made: the earliest of its first-detected time, its detected time (refreshed
    by a re-report) and its first status change. "" when it carries none."""
    prov = pack.get("provenance") if isinstance(pack.get("provenance"), dict) else {}
    hist = pack.get("status_history") if isinstance(pack.get("status_history"), list) else []
    times = [str(t) for t in (prov.get("first_detected_at"), prov.get("detected_at"),
                              *(h.get("at") for h in hist[:1] if isinstance(h, dict))) if t]
    return min(times) if times else ""


def _fixed_before_report(pack: dict[str, Any],
                         already_on_dev: Callable[[str, frozenset[str]], dict[str, str] | None] | None,
                         sources: frozenset[str] = frozenset()) -> dict[str, str] | None:
    """Where dev already held the validated fix when the pack's finding was first made, or None."""
    when = _first_reported(pack)
    if already_on_dev is None or not when:
        return None
    hit = already_on_dev(when, sources)
    return {**hit, "reported_at": when} if hit else None


def _is_test_path(path: str) -> bool:
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    return "/tests/" in f"/{path}" or name.startswith("test_") or ".test." in name or ".spec." in name


def _note_validation(response: dict[str, Any], results: list[dict[str, Any]]) -> None:
    """What a validate_patch run came to, on its action-log line: the outcome, and per pack the status it
    moved to and the evidence kind. Telemetry only: nothing reads it back."""
    outcome = ("tripwire" if response.get("tripwire") else "skipped" if response.get("skipped")
               else "passed" if response.get("passed") else "failed")
    packs = [r.get("pack") or {} for r in results]
    kinds = [str(r["evidence"].get("kind") or "") for r in results if isinstance(r.get("evidence"), dict)]
    action_log.note(outcome=outcome, evidence=sorted(set(kinds)),
                    moved=sorted({str(p.get("status") or "") for p in packs if p.get("updated")}),
                    packs_moved=sum(1 for p in packs if p.get("updated")),
                    semantic=bool(response.get("semantic")))


def _attempt_outcome(response: dict[str, Any], pack_result: dict[str, Any]) -> str:
    """What became of one pack in one validate_patch run, as the next agent needs it."""
    if not response.get("patch_applied"):
        return "not_applied"
    if response.get("skipped"):
        return "skipped"
    if not response.get("passed"):
        return "failed"
    if pack_result.get("updated") and pack_result.get("status"):
        return str(pack_result["status"])  # resolved, unverified or in_progress
    return "passed"  # tests passed, the pack didn't move (a refuted "trust me" change, a status race)


def _change_fingerprint(applied: str) -> str:
    """``merge_trust.attempt_fingerprint`` of the change a run tested, or "" when it can't be read."""
    from auditor import merge_trust

    try:
        return merge_trust.attempt_fingerprint(applied) if applied else ""
    except merge_trust.DiffError as exc:
        logger.info("validate_patch: the applied change has no fingerprint: %s", exc)
        return ""


def _record_attempts(request: _ValidatePatchRequest, response: dict[str, Any],
                     results: list[dict[str, Any]], *, applied: str = "") -> None:
    """Keep this run on each pack it names, whatever the outcome (#225), so an agent retrying the pack
    sees what was tried. History only, never evidence; a revalidation is not an attempt. *applied* is the change it
    tested, kept as its fingerprint, so a PR's labels can tell a failure on its diff from one before it. Never raises."""
    from datetime import datetime, timezone

    from auditor.agent_pack import record_validation_attempt
    from auditor.trailers import UNKNOWN_AGENT

    if request.revalidate:
        return
    from auditor.agent_tokens import JOB_AGENT

    by_id = {str(r.get("pack", {}).get("id") or ""): r for r in results}
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    change = _change_fingerprint(applied)
    for pid in _request_pack_ids(request):
        res = by_id.get(pid) or {}
        pack_result = res.get("pack") or {}
        try:
            if _load_pack_for_repo(pid, request.repo)[0] is None:
                continue  # a missing pack, or one for another repo, has no history to keep
            outcome = _attempt_outcome(response, pack_result)
            reason = (response.get("patch_error") or response.get("skipped_reason") if outcome in
                      ("not_applied", "skipped") else pack_result.get("reason") or "")
            record_validation_attempt(_output_dir(), pid, {
                "at": at,
                "outcome": outcome,
                # the token's agent when it has one (#270), else what the request says (#231)
                # the host's jobs (#310) are never an agent, whatever the body says
                "agent": (JOB_AGENT if action_log.caller().startswith("job:")
                          else action_log.agent() or request.agent or UNKNOWN_AGENT),
                "tool": response.get("tool") or "",
                "base_sha": str(response.get("base_sha") or "")[:12],
                "change": change,
                "evidence": res.get("evidence", {}).get("kind") if isinstance(res.get("evidence"), dict) else "",
                "waiver": bool(request.evidence_waiver) or None,
                # a failure's first error line says more than "did not pass"; with none, the runner's errors (#382)
                "reason": reason if outcome != "failed" else _failed_attempt_reason(response),
                "failures": list(response.get("failure_summary") or []) if outcome == "failed" else [],
                # the suite run this attempt reused (auditor/validate_result_cache.py): when it really ran
                **({"reused": dict(response["reused"])} if response.get("reused") else {}),
            })
        except Exception as exc:  # history is best-effort; the validation result stands
            logger.warning("could not record a validate_patch attempt on pack %s: %s", pid, exc, exc_info=True)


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


def _record_validated_change(request: _ValidatePatchRequest, response: dict[str, Any],
                             results: list[dict[str, Any]], applied: str) -> None:
    """Keep a passing run that resolved packs for merge trust (``auditor/merge_trust.py``): the fingerprint of
    *applied* (``merge_trust.applied_diff``, not the patch as sent), the packs it resolved with their classes, and
    the token's agent (#270), never the request's own ``agent``. ``/audit/autonomy/decide`` matches a PR's diff
    against it. A ``replay`` that didn't resolve every pack it names is not kept, and *response* says so: decide takes
    the PR's tier from the packs recorded, so one left out would lower it. Never raises."""
    from auditor import merge_trust

    if request.revalidate or not response.get("passed"):
        return
    try:
        packs = []
        for res in results:
            pk = res.get("pack") or {}
            if not (pk.get("updated") and pk.get("status") == "resolved" and pk.get("id")):
                continue
            data = _load_pack_for_repo(str(pk["id"]), request.repo)[0] or {}
            cls = ((data.get("governance") or {}).get("finding_class") or {})
            packs.append({"id": str(pk["id"]), "class": str(cls.get("id") or "") if isinstance(cls, dict) else ""})
        shown = {p["id"] for p in packs}
        if request.replay and (short := [p for p in _request_pack_ids(request) if p not in shown]):
            response["merge_trust_note"] = (f"not recorded for merge trust: this replay didn't resolve {', '.join(short)}. "
                                            "Validate the diff with the evidence it was resolved on")
            return
        merge_trust.record(_output_dir(), repo=request.repo, patch=applied, agent=action_log.agent(),
                           base_sha=str(response.get("base_sha") or ""), packs=packs,
                           request=action_log.request_id())
    except Exception as exc:  # noqa: BLE001 — the validation result stands; decide then fails closed for it
        logger.warning("could not record the validated change for merge trust: %s", exc)


def _failed_attempt_reason(response: dict) -> str:
    """The first line of a failed run's summary that isn't a test id (those are kept as ``failures``),
    else its runner errors when the summary is empty."""
    summary = [str(s) for s in response.get("failure_summary") or []]
    first_error = next((s for s in summary if not s.startswith(("FAILED ", "ERROR "))), "")
    if first_error or summary:
        return first_error
    return "; ".join(map(str, (response.get("errors") or [])[:2]))


# Packs a revalidation may touch: resolved on a waiver, or left unverified. Evidence it may record.
REVALIDATE_FROM = frozenset({"resolved", "unverified"})
REVALIDATE_TO = frozenset({"repro", "property", "tests", "test_only", "non_code", "structure"})


def _upgrade_evidence(request: "_ValidatePatchRequest", pack: dict[str, Any], d: Any, *, tool: str,
                      pack_id: str | None = None) -> dict[str, Any]:
    """Record *d* on the pack only when it is stronger than what the pack has. Never demotes:
    a waived resolution whose re-check found nothing better stays resolved on its waiver."""
    from auditor.evidence import for_response as evidence_for_response

    pid = request.pack_id or "" if pack_id is None else pack_id
    status = str(pack.get("status") or "")
    had = str(((pack.get("verification") or {}).get("evidence") or {}).get("kind") or "")
    keep = {"id": pid, "updated": False, "status": status, "evidence": d.kind}
    if status not in REVALIDATE_FROM or (status == "resolved" and had != "waiver"):
        why = f"nothing to revalidate: pack is {status}" + (f" on {had or 'unrecorded'} evidence" if status == "resolved" else "")
        return {"pack": {**keep, "reason": why}}
    if d.status != "resolved" or d.kind not in REVALIDATE_TO:
        return {"pack": {**keep, "reason": f"no stronger evidence, pack left as it was: {d.reason}"},
                "evidence": evidence_for_response(d.evidence)}
    d.evidence["revalidated"] = {"previous": had or "none", "previous_status": status}
    note = (f"validate_patch passed (repo={request.repo}, tool={tool}, evidence={d.kind}, "
            f"revalidated from {had or status})")
    out = _resolve_pack_after_validation(pid, repo=request.repo, tool=tool, status="resolved", note=note,
                                         evidence=d.evidence, expect=REVALIDATE_FROM)
    out.update(evidence=d.kind, reason=d.reason)
    return {"pack": out, "evidence": evidence_for_response(d.evidence)}


def test_timeout_s() -> int:
    """The validator's per-run test limit in seconds (``validate.test_timeout_s``): a request asks for less, never more."""
    return limits.count("validate.test_timeout_s")


def keep_base_runs() -> bool:
    """Whether validate_patch keeps a commit's complete base run for the next patch on it
    (``auditor/validate_base_cache.py``). On unless ``AI_AUDIT_VALIDATE_KEEP_BASE_RUNS=0``."""
    return os.getenv("AI_AUDIT_VALIDATE_KEEP_BASE_RUNS", "1").strip().lower() not in ("0", "false", "no", "off")


def evidence_bar_enabled() -> bool:
    from auditor.evidence import enabled

    return enabled()


@app.post("/audit/validate_patch", dependencies=[Depends(_require_mutating_auth), Depends(_validation_slot)])
def validate_patch_endpoint(request: _ValidatePatchRequest) -> JSONResponse:
    """Apply *patch* to a temp copy of *repo* and run its test/lint suite.

    This is the primary feedback mechanism for the repair loop with local models:
    instead of returning thousands of lines of raw test output, the response
    includes a ``failure_summary`` — a compact list of actionable failure lines
    that fits comfortably in a local model's context window.

    Returns:
        patch_applied:   bool — whether ``git apply`` succeeded.
        patch_error:     str  — git apply stderr when patch_applied is False.
        base_ref / base_sha: the commit the patch was applied to: the repo's ``dev`` tip, or the
                         request's ``base_ref`` (an ancestor of that tip, else 400), which the
                         "before" runs then use too.
        base_source:     ``fetched`` / ``cached`` (fetched ≤ TTL ago) / ``mirror`` (fetch failed or
                         disabled: the mirror's own ``origin/dev``; see ``base_fetch_error``) / ``copy``
                         / ``pinned`` (the request's ``base_ref``).
        base_fresh:      bool — True for ``fetched`` / ``cached``.
        base_stale:      bool | None — the dev tip merge-poll last saw on GitHub isn't in the base
                         (``dev_tip``, ``behind_by``); None when merge-poll hasn't seen the repo.
        passed:          bool — True only when patch applied AND suite passed.
        tool:            str  — runner used (pytest / go_test / cargo_test / …).
        duration_ms:     int
        errors:          list[str] — raw error lines from the runner.
        failure_summary: list[str] — compact LLM-ready failure lines (≤20).
        raw_output:      str  — last 2000 chars of runner output.
        skipped_reason:  str  — non-empty when validation was skipped.
        base_failures:   per project, every test id that fails or errors on the base tree too, or only
                         flaked: ``{label: {failed, errored, flaky}}``, and for an npm check
                         ``{label: {checks: {script: [error ids]}}}``. Not counted against the patch;
                         the notes in ``raw_output`` abbreviate these lists.
        pack:            with ``pack_id``: ``{id, updated, status, evidence, reason}``. A pass resolves
                         the pack only with evidence (``auditor/evidence.py``): a failing-then-passing
                         test for bug/security packs, tests for other code changes. Otherwise the pack
                         becomes ``unverified`` and ``reason`` says what is missing. A patch that
                         re-lands what a recent revert removed stays ``unverified`` whatever the
                         waiver (``auditor/reland.py``) unless a person passes ``reland_reviewed``.
                         A readiness pack stays ``in_progress`` until its check passes on dev;
                         ``readiness_on_patch`` (``{check, status, why}``) says whether it passes on
                         the patched files, which is what clears its PR's evidence labels. It is
                         ``unknown`` while the patch re-lands a revert no person has reviewed.
        merge_trust_note: present only when the run isn't recorded for merge trust because the patch
                         needed a whitespace repair (and how to send it), git couldn't diff it, or a
                         ``replay`` didn't resolve every pack it names.
        evidence:        the evidence record stored on the pack (kind, repro test ids, tool, base_sha).
        reused:          present only when this caller's own passing suite run of this same patch on this same
                         commit, env and validator was reused instead of run again
                         (``auditor/validate_result_cache.py``): ``{at, request}`` of the run that really ran.
                         The evidence bar still ran for this request.
        packs:           with more than one pack (``pack_id`` plus ``pack_ids``, ≤ 25): one ``pack``
                         entry per pack (plus its ``evidence_record``), each judged on its own evidence
                         from the one suite run; ``pack`` / ``evidence`` describe the first.
    """
    # First, so a refused or failed run still says what it was asked. Facts about the request, never its text.
    action_log.note(repo=request.repo, packs=_request_pack_ids(request), patch_sha=action_log.patch_sha(request.patch),
                    patch_bytes=len(request.patch), pinned=bool(request.base_ref), revalidate=bool(request.revalidate),
                    waiver=bool(request.evidence_waiver), python=request.python or "")
    _refuse_if_suspended(request.repo)  # the repo is in the body, so the auth step couldn't check it (#273)
    import shutil
    import tempfile

    from auditor import validate_base_cache, validate_circuit, validate_result_cache
    from auditor.own_outputs import own_output_refusal
    from auditor.validator import (extract_failure_summary, other_pythons, python_choice_error,
                                   reset_requested_python, set_requested_python, validate_patch_tree)
    from auditor.repo_resolver import resolve_repo_path

    for key in ("pack_tests", "way_in"):
        stray = sorted(set(getattr(request, key)) - set(_request_pack_ids(request)))
        if stray:  # before any work: a typo here would otherwise cost a whole validation run
            action_log.refuse(f"{key}_stray")
            raise HTTPException(status_code=422, detail=f"{key} names packs not in this request: {stray[:5]}")
    caller = action_log.current() or {}
    if request.reland_reviewed and caller.get("agent") and caller.get("scope") != "admin":
        # the server knows this caller is an agent (#270): a revert stands against agents until a person reviews
        action_log.refuse("reland_reviewed_by_agent")
        raise HTTPException(status_code=403, detail=f"reland_reviewed is a person's review; {caller['agent']}'s "
                                                    f"{caller.get('scope')!r} token can't send it")
    cfg = load_ecosystem_config()
    repo_cfg = next((r for r in cfg.repos if r.name == request.repo), None)
    if repo_cfg is None:
        action_log.refuse("unknown_repo")
        raise HTTPException(
            status_code=404,
            detail=f"Repo {request.repo!r} not found in ecosystem config.",
        )

    try:
        repo_path = resolve_repo_path(repo_cfg)
    except Exception as exc:
        action_log.refuse("repo_path_unresolved")
        raise HTTPException(status_code=400, detail=f"Cannot resolve repo path: {exc}") from exc

    timeout_s = max(10, min(request.timeout_s or test_timeout_s(), test_timeout_s()))
    patch_applied = False
    patch_error = ""
    from auditor import merge_trust, netns, readiness_shown, tripwire, validation_progress

    tmp_root: Path | None = None
    net_scope = None
    wire_token = None
    python_token = None
    shown_run = ""
    try:
        tmp_root = Path(tempfile.mkdtemp(prefix="ai-validate-patch-"))
        # Every tree below is <tmp_root>/<tree>: a project's network allowance (config/validate_network.yaml) is by repo.
        net_scope = netns.set_scope(request.repo, tmp_root)
        if not (request.revalidate or request.replay):
            shown_run = validation_progress.begin(cfg.output_dir, repo=request.repo, packs=_request_pack_ids(request))
        # Decoy credentials in every child's HOME, and every child's output screened for them (#356).
        wire = tripwire.arm(tmp_root / "home")
        wire_token = tripwire.set_active(wire)
        repo_copy = tmp_root / "repo"
        # A clean committed tree, never the live checkout: whatever is uncommitted there (an
        # agent's work in progress) must neither leak into the result nor make the patch clash.
        # The dev tip is fetched first (bounded, TTL-cached), since mirrors only sync nightly.
        from auditor.validate_base import BaseRefError, already_on_dev, pin_base, resolve_base

        with action_log.phase("base"):
            base = resolve_base(Path(repo_path), output_dir=cfg.output_dir)
            dev_tip = base
            if request.base_ref:
                try:
                    base = pin_base(base, request.base_ref.strip(), Path(repo_path))
                except BaseRefError as exc:
                    action_log.refuse("bad_base_ref")
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
            base_info = _base_fields(base, request.repo, cfg.output_dir)
            _export_clean_tree(Path(repo_path), repo_copy, base)
        action_log.note(base_sha=base.sha[:12])
        if request.python:
            # on the tree before the patch: a patch can't add the CI job that lets it pick a Python
            if why := python_choice_error(repo_copy, request.python):
                action_log.refuse("python_not_tested")
                raise HTTPException(status_code=400, detail=why)
            python_token = set_requested_python(request.python)

        patch_file = tmp_root / "changes.patch"
        patch_file.write_text(request.patch, encoding="utf-8")

        apply_mode, apply_error = merge_trust.apply_patch(repo_copy, patch_file)
        if not apply_mode:
            # Don't run the validator against the unmodified repo — the resulting
            # raw_output / failure_summary would describe code unrelated to the
            # patch under review.
            not_applied = {
                "repo":            request.repo,
                "patch_applied":   False,
                "patch_error":     apply_error[:600],
                **base_info,
                "passed":          False,
                "skipped":         True,
                "tool":            "skipped",
                "duration_ms":     0,
                "errors":          [],
                "failure_summary": [],
                "raw_output":      "",
                "skipped_reason":  "patch did not apply",
            }
            _record_attempts(request, not_applied, [])
            action_log.note(outcome="not_applied")
            return JSONResponse({**not_applied, "attribution": _attribution()})
        patch_applied = True
        # now, before any of the patch's code runs: what merge trust records
        applied = merge_trust.applied_diff(repo_copy, patch_file, apply_mode, tmp_root / "applied.index")
        # also before it runs: whether each readiness pack's check passes on the patched files
        readiness = readiness_shown.on_patch(
            request.repo, {pid: cid for pid in _request_pack_ids(request)
                           if (cid := readiness_shown.check_id(_load_pack_for_repo(pid, request.repo)[0]))},
            repo_copy, tmp_root / "applied.index") if applied else {}
        # what the revert guard reads: the patch as sent and the change git made. Either one re-landing holds.
        readings = [request.patch] + ([merge_trust.readable_diff(repo_copy, tmp_root / "applied.index")] if applied else [])
        repaired = apply_mode != merge_trust.APPLY_MODES[0]
        changed = _patch_paths(patch_file, repo_copy)
        if why := own_output_refusal(repo_copy, changed):
            # before any of the patch's code runs, and before a pack is judged: nothing of this patch counts
            action_log.refuse("own_output_paths")
            raise HTTPException(status_code=400, detail=why)
        if refused := validate_circuit.refusal(cfg.output_dir, request.repo, base.sha):
            # this commit's suite timed out run after run: refuse now rather than hold a slot for another timeout
            circuit = {
                "repo":            request.repo,
                "patch_applied":   True,
                "patch_error":     "",
                **base_info,
                "passed":          False,
                "skipped":         True,
                "tool":            "skipped",
                "duration_ms":     0,
                "errors":          [],
                "failure_summary": [],
                "raw_output":      "",
                "skipped_reason":  refused,
                "circuit":         "open",
            }
            _record_attempts(request, circuit, [])
            action_log.note(outcome="circuit_open")
            return JSONResponse({**circuit, "attribution": _attribution()})
        action_log.note(files=len(changed), test_files=sum(1 for f in changed if _is_test_path(f)),
                        kinds=sorted({Path(f).suffix.lstrip(".") or "none" for f in changed}))

        # The same tree without the patch, exported once when a test failure needs comparing.
        # Without a base, failures simply count.
        _base_tree = _lazy_clean_tree(Path(repo_path), tmp_root / "base", base, what="base", repo=request.repo)

        venv_cache = Path(os.getenv("AI_AUDIT_VALIDATE_VENV_DIR") or Path(cfg.output_dir) / "_validate_venvs")
        node_cache = Path(os.getenv("AI_AUDIT_VALIDATE_NODE_DIR") or Path(cfg.output_dir) / "_validate_node")
        # A complete base run of this commit, kept for the next patch on it (auditor/validate_base_cache.py).
        base_runs = validate_base_cache.for_request(cfg.output_dir, request.repo, base) if keep_base_runs() else None
        # This caller's own passing run of this very patch on this very commit, env and validator, kept from an
        # earlier request (auditor/validate_result_cache.py): the suite isn't run again. Evidence still is.
        kept = validate_result_cache.for_request(
            cfg.output_dir, repo=request.repo, base=base, pinned=bool(request.base_ref), patch=request.patch,
            timeout_s=timeout_s, repo_cfg=repo_cfg, caller=validate_result_cache.caller_identity(action_log.current()),
            python=request.python or "")
        reused = kept.get()
        suite_envs: list[Path] = []
        suite_ids: dict[str, str] = {}
        with action_log.phase("suite"):
            if reused is not None:
                val_result = reused
            else:
                with validate_result_cache.recording() as suite_envs:
                    val_result = validate_patch_tree(
                        repo_cfg, repo_copy, changed, timeout_s=timeout_s,
                        cache_dir=venv_cache, base_tree=_base_tree, node_cache_dir=node_cache, base_runs=base_runs,
                    )
                suite_ids = validate_result_cache.snapshot(suite_envs)  # the envs as this run ended
        if reused is not None:
            action_log.note(suite_reused=True, reused_request=kept.hit.get("request", ""))
        if base_runs is not None:
            action_log.note(base_kept_hits=base_runs.hits, base_kept_misses=base_runs.misses,
                            base_kept_stored=base_runs.stored, base_kept_skipped=base_runs.skipped)
        # Not a run on a Python the request chose: the circuit is per commit, and a suite that is slow on that
        # version alone must not refuse the commit to every request on the default one (nor a quick one reset it).
        if reused is None and not request.python and (
                validate_circuit.timed_out(val_result.errors) or (val_result.tool != "skipped"
                                                                  and not val_result.skipped_reason
                                                                  and not val_result.stopped_first)):
            # a timeout counts toward this commit's circuit; a run that finished resets the count (one refused on
            # validate.first_tests never ran the suite: it does neither)
            hit = validate_circuit.timed_out(val_result.errors)
            if validate_circuit.record(cfg.output_dir, request.repo, base.sha, timed_out_run=hit, timeout_s=timeout_s,
                                       pinned=bool(request.base_ref), patch_sha=action_log.patch_sha(request.patch)):
                action_log.note(circuit="opened")
                logger.warning("validate_patch: timeout circuit opened for %s on %s", request.repo, base.sha[:12])
            elif hit:
                action_log.note(circuit="timeout_counted")
        # a reused run took no test time in this request (its own duration_ms stays on the response)
        action_log.note(tool=val_result.tool, ms_tests=0 if reused is not None else val_result.duration_ms,
                        base_failures=len(val_result.base_failures or []),
                        **{f"tests_{k}": v for k, v in (val_result.tests or {}).items() if isinstance(v, int)})

        # A second clean dev tree that the patch's tests are copied onto (never the shared base).
        # No dev tree, no repro evidence.
        _fresh_base = _lazy_clean_tree(Path(repo_path), tmp_root / "repro_base", base, what="repro",
                                       repo=request.repo)

        judged: list[Path | None] = []

        def _judge_trees() -> tuple[Path | None, Path | None]:
            """Dev and dev plus the patch (None: it couldn't be built), on exports no test has run in: a patch's
            tests could rewrite the tree they run in. Built once per request."""
            for name in () if judged else ("structure_base", "structure_patched"):
                tree = tmp_root / name
                try:
                    _export_clean_tree(Path(repo_path), tree, base)
                    if name == "structure_patched":
                        subprocess.run(["git", "apply", apply_mode, str(patch_file)], cwd=tree,
                                       capture_output=True, check=True, timeout=timeout_s, **LENIENT_TEXT)
                except Exception as exc:  # no tree, no verdict: the pack stays unverified
                    logger.warning("validate_patch: no %s tree for %s: %s", name, request.repo, exc, exc_info=True)
                    judged.append(None)
                    continue
                judged.append(tree)
            return judged[0], judged[1]

        def _structure_scans() -> tuple[dict[str, Any], dict[str, Any]]:
            """The structure scan of dev and of dev plus the patch (#58)."""
            from auditor.structure import scan_tree_isolated

            def scan(name: str, tree: Path | None) -> dict[str, Any]:
                if tree is None:
                    return {"error": f"could not build the {name} tree", "complete": False}
                return scan_tree_isolated(tree, timeout_s=timeout_s)

            base_tree, patched_tree = _judge_trees()
            return scan("structure_base", base_tree), scan("structure_patched", patched_tree)

        summary = extract_failure_summary(val_result.raw_output, val_result.tool, val_result.errors)
        skipped = bool(val_result.skipped_reason)
        passed = val_result.passed and not skipped
        wire.check(request.patch)  # a host secret in the patch itself
        if wire.tripped:  # never a pass, never a skip, whatever a base comparison made of the run
            passed = skipped = False

        # Infrastructure errors: runner failed but produced no actionable failure lines.
        # Log as warning so container logs surface the problem (broken venv, missing
        # binary, bad shebang after copytree from SSHFS, etc.).
        if not passed and not summary and val_result.errors and not skipped:
            logger.warning(
                "validate_patch: runner %r reported failure with no actionable output "
                "(repo=%s). Infra errors: %s",
                val_result.tool,
                request.repo,
                val_result.errors[:3],
            )

        response: dict[str, Any] = {
            "repo":            request.repo,
            "patch_applied":   patch_applied,
            "patch_error":     patch_error,
            **base_info,
            "passed":          passed,
            "skipped":         skipped,
            "tool":            val_result.tool,
            "duration_ms":     val_result.duration_ms,
            "errors":          val_result.errors,
            "failure_summary": summary,
            "raw_output":      val_result.raw_output[-2000:],
            "skipped_reason":  val_result.skipped_reason,
            "tests":           val_result.tests,
            "base_failures":   val_result.base_failures,
        }
        if request.python:
            response["python"] = request.python
        if reused is not None:  # never a fresh run in disguise: when and in which request it really ran
            response["reused"] = dict(kept.hit)
        from auditor import equivalence

        refuted: list[dict[str, Any]] = []
        if passed and equivalence.enabled(request.semantic_check):
            semantic = equivalence.classify_patch(request.patch, repo=request.repo)
            response["semantic"] = semantic
            refuted = semantic.get("refuted") or []
        from auditor.evidence import reland_hold

        pack_ids = _request_pack_ids(request)
        repro_cache: dict[str, Any] = {}
        results: list[dict[str, Any]] = []
        evidence_started = time.perf_counter()
        if len(pack_ids) > 1 and passed and not refuted and evidence_bar_enabled():
            # The repro run before any pack is judged: it can trip the wire, and then no pack may move, not even one
            # whose own decision needs no repro.
            for pid in pack_ids:
                if (pack := _load_pack_for_repo(pid, request.repo)[0]) is not None:
                    _shared_repro(request, pid, pack, repro_cache, tool=val_result.tool, changed=changed,
                                  tree=repo_copy, fresh_base=_fresh_base, venv_cache=venv_cache, node_cache=node_cache,
                                  timeout_s=timeout_s, tests=val_result.tests)
        for pid in pack_ids:
            res: dict[str, Any]
            if wire.tripped:
                res = {"pack": {"id": pid, "updated": False, "reason": wire.reason()}}
            elif not passed:  # a skip is "not run", never a failed check (#405)
                why = f"not validated: {val_result.skipped_reason}" if skipped else "validation did not pass"
                res = {"pack": {"id": pid, "updated": False, "reason": why}}
            elif refuted:
                # tests pass, but a claimed-equivalent change has a counterexample: a human decides
                res = {"pack": {"id": pid, "updated": False,
                                "reason": f"{len(refuted)} 'trust me' change(s) have a counterexample"}}
            elif not evidence_bar_enabled() and request.revalidate:
                res = {"pack": {"id": pid, "updated": False,
                                "reason": "revalidation needs the evidence bar (AI_AUDIT_EVIDENCE_BAR)"}}
            elif not evidence_bar_enabled():
                # The bar off skips the evidence, never the reland guard: a person's revert still stands.
                if "relands" not in repro_cache:
                    repro_cache["relands"] = _reland_scan(readings, base)
                relands = repro_cache["relands"][0]
                if hold := reland_hold(relands, request.reland_reviewed or ""):
                    res = {"pack": {**_resolve_pack_after_validation(
                        pid, repo=request.repo, tool=val_result.tool, status="unverified",
                        note=f"validate_patch passed, unverified (repo={request.repo}, tool={val_result.tool}): {hold}",
                        evidence={"kind": "none", "reason": hold, "relands": relands},
                    ), "reason": hold}}
                else:
                    res = {"pack": _resolve_pack_after_validation(
                        pid, repo=request.repo, tool=val_result.tool,
                        note=(f"validate_patch passed (repo={request.repo}, tool={val_result.tool}, "
                              f"base={request.base_ref.strip()} {base.sha[:12]})" if request.base_ref else ""),
                    )}
            else:
                res = _judge_evidence(
                    request, tool=val_result.tool, changed=changed, tree=repo_copy, fresh_base=_fresh_base,
                    base_sha=str(base_info.get("base_sha") or ""), venv_cache=venv_cache, node_cache=node_cache,
                    timeout_s=timeout_s, pack_id=pid, repro_cache=repro_cache, multi=len(pack_ids) > 1,
                    structure_scans=_structure_scans, judge_trees=_judge_trees, tests=val_result.tests,
                    lint_only_why=val_result.lint_only_why,
                    reland_scan=lambda: _reland_scan(readings, base),
                    already_on_dev=lambda when, sources: already_on_dev(dev_tip, request.patch, when, sources),
                )
            if passed and pid in readiness and not wire.tripped:
                ready = readiness[pid]
                # in_progress whatever the evidence bar said, so its reland hold is asked again here: a person's
                # revert stands against the PR's evidence labels too
                if hold := reland_hold(repro_cache.get("relands", ([], ""))[0], request.reland_reviewed or ""):
                    ready = {**ready, "status": "unknown", "why": hold}
                res["pack"]["readiness_on_patch"] = ready
            results.append(res)
        if pack_ids:
            action_log.note(ms_evidence=round((time.perf_counter() - evidence_started) * 1000))
        if request.python and (others := other_pythons()):  # after the repro runs, which build envs too
            response["python_other"] = others
        if hold := reland_hold(repro_cache.get("relands", ([], ""))[0], request.reland_reviewed or ""):
            response["reland_hold"] = hold  # about the patch, not a pack: only a person's review clears it
        if results:
            response.update(results[0])  # ``pack`` / ``evidence`` for the first pack, as before
        if len(results) > 1:
            response["packs"] = [{**r["pack"], **({"evidence_record": r["evidence"]} if "evidence" in r else {})}
                                 for r in results]
        if wire.tripped:  # also when it tripped in the repro runs, after the suite passed
            reason = wire.reason()
            response.update(passed=False, skipped=False, skipped_reason="", tool=tripwire.TOOL, errors=[reason],
                            failure_summary=[reason], raw_output=reason, tripwire=list(wire.hits))
            response.pop("semantic", None)
        _record_attempts(request, response, results, applied=applied)
        if repaired:  # the tree tested isn't the patch as sent, so no PR can be matched to this run
            response["merge_trust_note"] = merge_trust.REPAIRED_NOTE
        elif not applied:
            response["merge_trust_note"] = merge_trust.NO_DIFF_NOTE
        _record_validated_change(request, response, results, "" if repaired else applied)
        if response.get("passed") and not repaired and not request.revalidate:
            try:
                readiness_shown.record(cfg.output_dir, repo=request.repo, applied=applied, got={
                    str(r["pack"].get("id")): r["pack"]["readiness_on_patch"] for r in results
                    if (r["pack"].get("updated") or r["pack"].get("stays") == "resolved")
                    and "readiness_on_patch" in r["pack"]})
            except OSError as exc:  # the validation stands; the PR's evidence labels then stay on
                logger.warning("readiness shown on the patch not recorded: %s", exc)
        _note_validation(response, results)
        # Not a run where an env kept another Python than the request's: reused, it would build no env, so nothing
        # would say again that part of it wasn't on the requested version.
        if reused is None and not wire.tripped and not (request.python and other_pythons()):
            from datetime import datetime, timezone

            if kept.put(val_result, suite_envs, request_id=action_log.request_id() or "", identities=suite_ids,
                        ran_at=datetime.now(timezone.utc).isoformat(timespec="seconds")):
                action_log.note(suite_kept=True)
        return JSONResponse({**response, "attribution": _attribution()})
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("validate_patch failed for repo %r", request.repo)
        raise HTTPException(status_code=500, detail=tripwire.screen(str(exc))) from exc
    finally:
        if python_token is not None:
            reset_requested_python(python_token)
        if wire_token is not None:
            tripwire.reset_active(wire_token)
        if net_scope is not None:
            netns.reset_scope(net_scope)
        if tmp_root is not None:
            shutil.rmtree(tmp_root, ignore_errors=True)
        validation_progress.end(cfg.output_dir, shown_run)  # after the evidence is recorded: the PR's labels read it


# ── Repo status + raw diff endpoints ─────────────────────────────────────────

@app.get("/audit/repos/status")
def repos_status() -> JSONResponse:
    """Return live status for every enabled repo.

    For each repo: current branch, clean/dirty state, and a diff stat against
    the configured base branch (or main/master if none configured).  Useful
    for deciding which repos have changes worth feeding into the repair loop.

    The diff stat is obtained via ``git diff --shortstat <base>...HEAD`` which
    is fast (no LLM calls).  Repos where the base branch ref is unknown (e.g.
    the remote branch hasn't been fetched) report ``diff_error`` instead of
    crashing the whole response.
    """
    from auditor.diff_auditor import git_ref_arg
    from auditor.git_ops import get_current_branch, is_working_tree_clean, is_in_conflict_state
    from auditor.repo_resolver import RESOLVE_ERRORS, resolve_repo_path, select_branch

    cfg = load_ecosystem_config()
    results = []

    for repo in cfg.repos:
        if not repo.enabled:
            continue

        entry: dict = {
            "name":         repo.name,
            "branch":       "",
            "base_branch":  "",
            "is_clean":     None,
            "in_conflict":  False,
            "has_diff":     False,
            "files_changed": 0,
            "insertions":   0,
            "deletions":    0,
            "diff_error":   "",
            "path_missing": False,
        }

        try:
            repo_path = resolve_repo_path(repo)
        except RESOLVE_ERRORS as exc:  # a missing or refused checkout: expected, its row says so
            entry["diff_error"] = f"path error: {exc}"
            entry["path_missing"] = True
            results.append(entry)
            continue
        except Exception as exc:  # anything else is a bug, still kept to its row, not the whole list
            logger.warning("repos status: %s: path error: %s", repo.name, exc, exc_info=True)
            entry["diff_error"] = f"path error: {exc}"
            entry["path_missing"] = True
            results.append(entry)
            continue

        try:
            # inside the try: one broken checkout must not 500 the whole response
            entry["branch"]    = get_current_branch(repo_path)
            entry["is_clean"]  = is_working_tree_clean(repo_path)
            entry["in_conflict"] = is_in_conflict_state(repo_path)

            base = select_branch(repo, repo_path)
            entry["base_branch"] = base

            r = subprocess.run(
                ["git", "-C", str(repo_path), "diff", "--shortstat", f"{git_ref_arg(base)}...HEAD"],
                capture_output=True, text=True, timeout=15,
            )
            if r.returncode != 0:
                stderr = r.stderr.strip()
                if "unknown revision" in stderr or "bad revision" in stderr:
                    entry["diff_error"] = f"base branch {base!r} not found in local refs"
                else:
                    entry["diff_error"] = stderr[:200]
            else:
                stat = r.stdout.strip()
                entry["has_diff"] = bool(stat)
                if stat:
                    # "3 files changed, 42 insertions(+), 10 deletions(-)"
                    import re
                    fc = re.search(r"(\d+) files? changed", stat)
                    ins = re.search(r"(\d+) insertion", stat)
                    dels = re.search(r"(\d+) deletion", stat)
                    entry["files_changed"] = int(fc.group(1)) if fc else 0
                    entry["insertions"]    = int(ins.group(1)) if ins else 0
                    entry["deletions"]     = int(dels.group(1)) if dels else 0
        except subprocess.TimeoutExpired:
            entry["diff_error"] = "git diff timed out"
        except Exception as exc:  # one repo's git failure goes in its row, not the whole list
            logger.warning("repos status: %s: git failed: %s", repo.name, exc, exc_info=True)
            entry["diff_error"] = str(exc)[:200]

        results.append(entry)

    return JSONResponse(results)


class _RawDiffRequest(BaseModel):
    repo: str
    compare_branch: str


@app.post("/audit/git/diff", dependencies=[Depends(_require_mutating_auth)])
def git_raw_diff(request: _RawDiffRequest) -> JSONResponse:
    """Return the raw unified diff for *repo* between *compare_branch* and HEAD.

    This is the canonical way for external services (e.g. rag-chat repair router)
    to obtain a diff — they should not try to read the ecosystem config or run
    git themselves.

    Returns:
        diff:        str  — raw unified diff text (empty string when no changes).
        is_empty:    bool — True when the diff is empty (branches are identical).
        base_branch: str  — the branch diffed against.
        error:       str  — non-empty when the diff could not be generated.
        reason:      str  — machine-readable reason code for the error.
                           One of: "repo_not_found" (404), "path_error" (400),
                           "bad_ref" (400: compare_branch could become a git option),
                           "branch_not_found" (422), "git_error" (502), "timeout" (504).

    Every error comes with a non-2xx status, so a caller that only checks the status never
    reads a failed diff as "no changes".
    """
    from auditor.repo_resolver import resolve_repo_path

    cfg = load_ecosystem_config()
    repo_cfg = next((r for r in cfg.repos if r.name == request.repo), None)
    if repo_cfg is None:
        return JSONResponse({
            "diff": "", "is_empty": True,
            "base_branch": request.compare_branch,
            "error": f"Repo {request.repo!r} not found in ecosystem config.",
            "reason": "repo_not_found",
        }, status_code=404)

    try:
        repo_path = resolve_repo_path(repo_cfg)
    except Exception as exc:  # noqa: BLE001 — any resolve failure (clone, auth, name) is the 400 reply
        return JSONResponse({
            "diff": "", "is_empty": True,
            "base_branch": request.compare_branch,
            "error": f"Cannot resolve repo path: {exc}",
            "reason": "path_error",
        }, status_code=400)

    from auditor.diff_auditor import git_ref_arg

    try:
        ref = git_ref_arg(request.compare_branch)
    except RuntimeError as exc:
        return JSONResponse({
            "diff": "", "is_empty": True,
            "base_branch": request.compare_branch,
            "error": str(exc),
            "reason": "bad_ref",
        }, status_code=400)
    try:
        r = subprocess.run(
            ["git", "-C", str(repo_path), "diff", f"{ref}...HEAD"],
            capture_output=True, timeout=30, **LENIENT_TEXT,  # a Latin-1 file in the diff must not 500
        )
    except subprocess.TimeoutExpired:
        return JSONResponse({
            "diff": "", "is_empty": True,
            "base_branch": request.compare_branch,
            "error": "git diff timed out after 30s",
            "reason": "timeout",
        }, status_code=504)

    if r.returncode != 0:
        stderr = r.stderr.strip()
        if "unknown revision" in stderr or "bad revision" in stderr:
            reason = "branch_not_found"
            error  = (
                f"Branch {request.compare_branch!r} is not a known ref in this repo. "
                f"Available local branches can be found via GET /audit/repos/status."
            )
        else:
            reason = "git_error"
            error  = stderr[:400]
        return JSONResponse({
            "diff": "", "is_empty": True,
            "base_branch": request.compare_branch,
            "error": error, "reason": reason,
        }, status_code=422 if reason == "branch_not_found" else 502)

    diff_text = r.stdout
    return JSONResponse({
        "diff":        diff_text,
        "is_empty":    not diff_text.strip(),
        "base_branch": request.compare_branch,
        "error":       "",
        "reason":      "",
    })


# ── Git automation endpoints ──────────────────────────────────────────────────
# These are called by the rag-chat repair router after a successful patch apply.
# All operations are local-only (no network calls except push_repair_branch).
# Per-repo locking is not implemented here — the single-slot repair model in
# rag-chat ensures at most one repair runs per repo at a time.

class _GitBranchRequest(BaseModel):
    repo: str
    slug: str
    base_branch: str = ""


class _GitCommitRequest(BaseModel):
    repo: str
    message: str
    patch: str = ""          # if provided, used to determine which files to stage
    author_name: str = "ai-code-auditor"
    author_email: str = "noreply@ai-audit.local"


class _GitPushRequest(BaseModel):
    repo: str
    branch: str = ""         # empty → current branch
    remote: str = "origin"


_PUSH_BRANCH = re.compile(r"[A-Za-z0-9._/-]+")
_PUSH_REMOTE = re.compile(r"[A-Za-z0-9._-]+")


def _push_args(branch: str, remote: str) -> tuple[str, str]:
    """*branch* and *remote* if they can only mean a plain branch and a configured remote's name.

    Refuses option-like values (``--force``), refspecs (``+main``, ``:main``, ``a:b``) and URLs,
    so a request can't force-push, delete a remote branch or push somewhere else."""
    from auditor.diff_auditor import git_ref_arg

    if branch:
        git_ref_arg(branch)
        if not _PUSH_BRANCH.fullmatch(branch):
            raise RuntimeError(f"invalid branch name {branch!r}")
    git_ref_arg(remote)
    if not _PUSH_REMOTE.fullmatch(remote):
        raise RuntimeError(f"remote must be a configured remote's name, not {remote!r}")
    return branch, remote


@app.post("/audit/git/branch", dependencies=[Depends(_require_mutating_auth)])
def git_create_branch(request: _GitBranchRequest) -> JSONResponse:
    """Create (and check out) a ``repair/<slug>`` branch for *repo*.

    Returns:
        branch:      str  — full branch name, e.g. "repair/ext-retry-001".
        base_branch: str  — branch forked from.
        is_new:      bool — False if the branch already existed.
    """
    from auditor.git_ops import create_repair_branch, GitError
    from auditor.repo_resolver import resolve_repo_path

    cfg = load_ecosystem_config()
    repo_cfg = next((r for r in cfg.repos if r.name == request.repo), None)
    if repo_cfg is None:
        raise HTTPException(status_code=404, detail=f"Repo {request.repo!r} not found.")

    try:
        repo_path = resolve_repo_path(repo_cfg)
        result = create_repair_branch(
            repo_path,
            slug=request.slug,
            base_branch=request.base_branch or None,
        )
    except GitError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("git_create_branch failed for %r", request.repo)
        raise HTTPException(
            status_code=500,
            detail="Internal error creating repair branch; see the audit-api log.",
        ) from exc

    return JSONResponse({
        "repo":        request.repo,
        "branch":      result.branch,
        "base_branch": result.base_branch,
        "is_new":      result.is_new,
    })


@app.post("/audit/git/commit", dependencies=[Depends(_require_mutating_auth)])
def git_commit(request: _GitCommitRequest) -> JSONResponse:
    """Stage the repair-touched files and commit them to the current branch.

    Returns:
        sha:          str  — 40-char commit hash, or "" when nothing was staged.
        branch:       str  — branch committed to.
        files_staged: int  — number of files in the commit.
        skipped:      bool — True when nothing was staged (clean working tree).
    """
    from auditor.git_ops import commit_repair, GitError
    from auditor.repo_resolver import resolve_repo_path

    cfg = load_ecosystem_config()
    repo_cfg = next((r for r in cfg.repos if r.name == request.repo), None)
    if repo_cfg is None:
        raise HTTPException(status_code=404, detail=f"Repo {request.repo!r} not found.")

    try:
        repo_path = resolve_repo_path(repo_cfg)
        result = commit_repair(
            repo_path,
            message=request.message,
            patch_text=request.patch,
            author_name=request.author_name,
            author_email=request.author_email,
        )
    except GitError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("git_commit failed for %r", request.repo)
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return JSONResponse({
        "repo":          request.repo,
        "sha":           result.sha,
        "branch":        result.branch,
        "files_staged":  result.files_staged,
        "short_message": result.short_message,
        "skipped":       result.sha == "",
    })


@app.post("/audit/git/push", dependencies=[Depends(_require_mutating_auth)])
def git_push(request: _GitPushRequest) -> JSONResponse:
    """Push *branch* (default: current branch) to *remote*.

    Never force-pushes.  Returns ``pushed: false`` with a ``skipped_reason``
    when the remote is unconfigured or is a local path — not an HTTP error.

    Returns:
        pushed:         bool
        branch:         str
        remote:         str
        remote_url:     str
        skipped_reason: str — non-empty when pushed=False
    """
    from auditor.git_ops import push_repair_branch, GitError
    from auditor.repo_resolver import resolve_repo_path

    try:
        branch, remote = _push_args(request.branch, request.remote)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    cfg = load_ecosystem_config()
    repo_cfg = next((r for r in cfg.repos if r.name == request.repo), None)
    if repo_cfg is None:
        raise HTTPException(status_code=404, detail=f"Repo {request.repo!r} not found.")

    try:
        repo_path = resolve_repo_path(repo_cfg)
        result = push_repair_branch(
            repo_path,
            branch=branch or None,
            remote=remote,
        )
    except GitError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("git_push failed for %r", request.repo)
        raise HTTPException(
            status_code=500,
            detail="Internal error pushing repair branch; see the audit-api log.",
        ) from exc

    return JSONResponse({
        "repo":           request.repo,
        "pushed":         result.pushed,
        "branch":         result.branch,
        "remote":         result.remote,
        "remote_url":     result.remote_url,
        "skipped_reason": result.skipped_reason,
    })


@app.get("/reports/mithrandir/LATEST.json")
def mithrandir_latest_json() -> JSONResponse:
    """Serve the latest rest-session status for mithrandir (atomic on-disk publish)."""
    from conductor.publish import mithrandir_dir

    path = mithrandir_dir(_output_dir()) / "LATEST.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail="LATEST.json not published yet.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:  # bad JSON or a non-UTF-8 byte
        raise HTTPException(status_code=500, detail=f"LATEST.json corrupt: {exc}") from exc
    return JSONResponse(data)


@app.get("/reports/mithrandir/LATEST.md", response_class=PlainTextResponse)
def mithrandir_latest_md() -> str:
    """Serve the TTS-safe companion briefing for Holly."""
    from conductor.publish import mithrandir_dir

    path = mithrandir_dir(_output_dir()) / "LATEST.md"
    if not path.exists():
        raise HTTPException(status_code=404, detail="LATEST.md not published yet.")
    return path.read_text(encoding="utf-8")


@app.get("/audit/packs")
def list_agent_packs(
    repo: str = Query(default=""),
    severity: str = Query(default=""),
    kind: str = Query(default="", description="world_model | architecture | extraction | …"),
    layer: str = Query(default="", description="world_model | specialist"),
    q: str = Query(default="", description="Substring match on id/title/repo/path"),
    run_id: str = Query(default=""),
    status: str = Query(
        default="",
        description="open | claimed | in_progress | unverified | resolved | wontfix | obsolete (comma-separated allowed)",
    ),
    limit: int = Query(default=50, ge=1, le=200),
) -> JSONResponse:
    """Discover agent packs: world model first, then specialist coding packs.

    Coding agents should load ``kind=world_model`` (or ``layer=world_model``) for
    the target repo, then fetch specialist packs — no pasted brief required.
    Prefer ``GET /audit/packs/bundle?repo=…`` for a single-call mission bundle.
    """
    from auditor.agent_pack import index_path, list_packs, rebuild_index
    from conductor.publish import public_base_url

    out = _output_dir()
    if not index_path(out).exists():
        rebuild_index(out, public_base_url=public_base_url())
    packs = list_packs(
        out,
        repo=repo,
        severity=severity,
        kind=kind,
        layer=layer,
        q=q,
        run_id=run_id,
        status=status,
        limit=limit,
    )
    idx_meta: dict[str, Any] = {}
    try:
        idx_meta = json.loads(index_path(out).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return JSONResponse({
        "count": len(packs),
        "loop": idx_meta.get("loop", "scan → compressed world model → specialist coding packs"),
        "layers": idx_meta.get("layers", {}),
        "kind_counts": idx_meta.get("kind_counts", {}),
        "status_counts": idx_meta.get("status_counts", {}),
        "packs": untrusted.pack(packs),
        # Always serve current discovery (older INDEX.json files point specialist at kind=architecture).
        # index_file stays relative to the output root (PACK_DISCOVERY's), never the server's path
        "discovery": dict(PACK_DISCOVERY),
    })


@app.get("/audit/packs/board.json")
def get_packs_board_json(
    repo: str = Query(default=""),
    layer: str = Query(default="", description="world_model | specialist"),
    kind: str = Query(default=""),
    severity: str = Query(default="", description="comma-separated, e.g. CRITICAL,HIGH"),
    q: str = Query(default="", description="substring of id, title, file or repo"),
    cls: str = Query(default="", description="finding class (#53): its packs and its class pack"),
    per_column: int = Query(default=50, ge=1, le=500),
) -> JSONResponse:
    """Packs grouped by lifecycle status for the board (filtered totals, top cards per column)."""
    from auditor.ui_repos import packs_board

    return JSONResponse(packs_board(_output_dir(), repo=repo, layer=layer, kind=kind,
                                    severity=severity, q=q, cls=cls, per_column=per_column))


@app.get("/audit/house-rules", response_class=PlainTextResponse)
def get_house_rules() -> PlainTextResponse:
    """How an agent takes work to a merged PR without being prompted at each step. Read-only, no auth."""
    return PlainTextResponse((Path(__file__).parent / "house_rules.md").read_text(encoding="utf-8"),
                             media_type="text/markdown; charset=utf-8")


class _OpenedPrBody(BaseModel):
    model_config = {"extra": "forbid"}
    repo: str = Field(min_length=1, max_length=200)
    pr: int = Field(ge=1, le=100_000_000)


@app.post("/audit/prs/opened", dependencies=[Depends(_require_mutating_auth)])
def post_opened_pr(body: _OpenedPrBody) -> JSONResponse:
    """Record which agent opened a PR (#1022). The agent is this request's token, never the body or the PR text.

    The PR must exist on the forge and be open against ``dev``. The first record stands; a later call appends an
    attempt and changes nothing. Information only: decide, the merge route and grants do not read it. The server
    then labels the PR from the facts (``auditor/pr_labeller.py``, #1456), each call: ``labels`` says what it did.
    ``pr_audit`` says whether the pre-merge audit trial (``auditor/pr_audit.py``, #617) is reading it, and what to do next."""
    from auditor import opened_prs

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


@app.post("/audit/prs/audit/answers", dependencies=[Depends(_require_mutating_auth)])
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


@app.post("/audit/prs/reviewed", dependencies=[Depends(_require_mutating_auth)])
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
        return {"state": "error", "problem": f"{type(exc).__name__}: {exc}"[:300]}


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
        return {"error": f"{type(exc).__name__}: {exc}"[:300]}
    return {"added": r["added"], "removed": r["removed"], **({"problem": r["problem"]} if r.get("problem") else {})}


def _card_registered(repo: str, pr: int) -> dict[str, Any]:
    """Put the PR's status card on (``auditor/pr_card.py``), after its labels: the card's rows read them. Best
    effort, as the labels are: the answer says what went wrong, and the nightly sweep cards the PR then."""
    from auditor import pr_card

    try:
        return pr_card.sync_pr(repo, pr, _output_dir())
    except Exception as exc:  # reported in the answer; the nightly sweep cards it
        logger.warning("status card for %s#%s not put on", repo, pr, exc_info=True)
        return {"changed": False, "problem": f"{type(exc).__name__}: {exc}"[:300]}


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


@app.post("/audit/work/unblock/{repo}/{pr}/claim", dependencies=[Depends(_require_mutating_auth)])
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


@app.post("/audit/work/unblock/{repo}/{pr}/release", dependencies=[Depends(_require_mutating_auth)])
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


@app.post("/audit/cleanup/{bot}/run", dependencies=[Depends(_require_mutating_auth)])
def post_cleanup_run(bot: str) -> JSONResponse:
    """Ask for *bot*'s next pass to skip its retry wait (``pr_scanner.request``). The host's timer starts the pass, so
    this starts nothing itself, and the bot's switch, the caps, the leases and each PR's attempts hold. 404 for an
    unknown bot."""
    from auditor import pr_scanner

    if bot not in pr_scanner.BOTS:
        action_log.refuse("unknown_bot")
        raise HTTPException(status_code=404, detail=f"no such bot; one of {', '.join(pr_scanner.BOTS)}")
    row = pr_scanner.request(_output_dir(), bot, action_log.agent() or "a person")
    action_log.note(bot=bot)
    return JSONResponse({"requested": bot, **row, "next_pass": "within 5 minutes, when its timer is installed"})


@app.get("/audit/agent-flow", response_class=PlainTextResponse)
def get_agent_flow(repo: str = Query(..., min_length=1, max_length=200)) -> PlainTextResponse:
    """The pack flow for one scanned repo (markdown): what each suite repo's committed stub fetches, so the flow
    changes here, in one commit, not in a PR per repo. 404 for a repo not enabled in the ecosystem config, so a
    name never reaches the text unchecked. Read-only, no auth."""
    from auditor.config import load_ecosystem_config
    from auditor.pack_awareness import render_flow

    if repo not in {r.name for r in load_ecosystem_config().repos if r.enabled}:
        raise HTTPException(status_code=404, detail=f"Unknown repo {repo!r}.")
    return PlainTextResponse(render_flow(repo), media_type="text/markdown; charset=utf-8")


@app.get("/audit/watchdog.json")
def get_watchdog(detail: bool = Depends(person)) -> JSONResponse:
    """The last ``ai-audit watchdog`` run (#364), as the host timer wrote it. Read-only, no auth; the agent box's
    failing check is named in full only to a person's credential."""
    from auditor.watchdog_report import read_report

    try:
        return JSONResponse(read_report(_output_dir(), detail=detail), headers=_NO_STORE)
    except (OSError, ValueError, KeyError, TypeError):
        raise HTTPException(status_code=404, detail="no watchdog run yet (ai-audit watchdog writes it)") from None


class _CircuitClear(BaseModel):
    repo: str = Field(min_length=1, max_length=200)
    reason: str = Field(default="", max_length=300)


@app.get("/audit/validate/circuits.json")
def get_validate_circuits() -> JSONResponse:
    """The timeout circuit (``auditor/validate_circuit.py``): each (repo, base commit) with timed-out validate_patch
    runs counted, and which are open (refused at once). Read-only, no auth."""
    from auditor import validate_circuit

    rows = validate_circuit.entries(_output_dir())
    return JSONResponse({"threshold": validate_circuit.threshold(), "test_timeout_s": test_timeout_s(),
                         "open": [r for r in rows if r.get("opened_at")], "counting": [r for r in rows
                                                                                       if not r.get("opened_at")]})


@app.post("/audit/validate/circuits/clear", dependencies=[Depends(_require_person_auth)])
def post_validate_circuit_clear(body: _CircuitClear) -> JSONResponse:
    """A person closes a repo's timeout circuits (every base commit) after fixing the slow suite or raising
    ``validate.test_timeout_s``. A person only: no agent token (admin included) reopens validation it timed out. Same as
    ``ai-audit validate-circuit --clear <repo>``."""
    from auditor import validate_circuit

    who = action_log.agent() or "person"
    cleared = validate_circuit.clear(_output_dir(), body.repo.strip(), by=who)
    action_log.note(repo=body.repo.strip(), circuit="cleared", cleared=len(cleared))
    return JSONResponse({"repo": body.repo.strip(), "cleared": cleared, "reason": body.reason.strip()})


@app.get("/audit/autonomy/decide")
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


@app.post("/audit/autonomy/merge", dependencies=[Depends(_require_mutating_auth)])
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


@app.post("/audit/landing/run", dependencies=[Depends(_require_mutating_auth)])
def post_landing_run() -> JSONResponse:
    """One pass of the landing queue (``auditor/landing_queue.py``): test the PRs a person labelled ``approved-to-land``
    and those the merge route queued together on current dev, and merge a batch that passed. The caller decides nothing and names no PR: the host's timer
    calls it."""
    from auditor import landing_queue

    return JSONResponse(landing_queue.run(_output_dir()))


@app.get("/audit/landing.json")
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


@app.post("/audit/landing/submit", dependencies=[Depends(_require_mutating_auth)])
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
        return JSONResponse(status_code=202, content=out)
    return JSONResponse(status_code=409, content={"detail": {**out, "error": "not queued: " + "; ".join(res.get("reasons") or [])}})


@app.post(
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


@app.get("/audit/landing/submissions", tags=["ui"], responses=answers(LandingSubmissionsReport))
def get_landing_submissions(repo: str = "") -> JSONResponse:
    """List Stage 2 PR-free submissions and landed commits (#2660). Read-only."""
    from auditor import landing_submissions

    return JSONResponse(landing_submissions.list_submissions(repo=repo, output_dir=_output_dir()))


@app.get("/audit/landing/submissions/{submission_id}", tags=["ui"], responses=answers(LandingSubmissionView))
def get_landing_submission(submission_id: str, dev_tip: str = "") -> JSONResponse:
    """Inspect one Stage 2 PR-free submission (#2660). Read-only."""
    from auditor import landing_submissions

    got = landing_submissions.get_submission(submission_id, output_dir=_output_dir(), dev_tip=dev_tip)
    if got is None:
        raise HTTPException(status_code=404, detail=f"no submission {submission_id!r}")
    return JSONResponse(got)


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


@app.get("/audit/autonomy/grants.json", tags=[UI_TAG], responses=answers(MergeGrants))
def get_merge_grants() -> JSONResponse:
    """The live merge grants (``auditor/merge_grants.py``). Read-only, no auth: the policy page lists them too."""
    from auditor import merge_grants

    return JSONResponse({"grants": merge_grants.live(_output_dir()), "max_days": merge_grants.MAX_DAYS,
                         "min_reason": merge_grants.MIN_REASON})


@app.post("/audit/autonomy/grants", tags=[UI_TAG], responses=answers(MergeGrant))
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


@app.post("/audit/autonomy/grants/{grant_id}/revoke", tags=[UI_TAG], responses=answers(GrantRevoked))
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


@app.get("/audit/autonomy/tag-grants.json", tags=[UI_TAG], responses=answers(TagGrants))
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


@app.post("/audit/autonomy/tag-grants", tags=[UI_TAG], responses=answers(TagGrant))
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


@app.post("/audit/autonomy/tag-grants/{grant_id}/revoke", tags=[UI_TAG], responses=answers(GrantRevoked))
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


@app.get("/audit/autonomy/tag/decide")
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


@app.post("/audit/autonomy/tag", dependencies=[Depends(_require_mutating_auth)])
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


@app.get("/audit/pr-summary")
def get_pr_summary(
    packs: str = Query(..., min_length=1, description="comma-separated pack ids the change fixes"),
    evidence: str = Query(default="", description="evidence kind validate_patch reported"),
    waiver: str = Query(default="", max_length=500),
    agent: str = Query(default="", max_length=100, description="who made the fix: <tool>[:<model>] (#61)"),
) -> JSONResponse:
    """Commit trailers, the PR title and commit subject (from server-side facts, never a finding's title: #311) and
    the visible PR-body table for a fix (#73). Read-only, no auth."""
    from auditor import trailers

    ids = [p.strip() for p in packs.split(",") if p.strip()][:100]
    try:
        block = trailers.render(_output_dir(), ids, evidence=evidence, waiver=waiver, agent=agent)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse({"packs": ids, "trailers": block, "title": trailers.pack_pr_title(_output_dir(), ids),
                         "markdown": trailers.summary_markdown(_output_dir(), ids)})


_SchemaItem = Annotated[str, Field(max_length=500)]


class PrBodyRequest(BaseModel):
    summary: str = Field(..., min_length=1, max_length=20_000)
    kind: str = Field(default="feature", max_length=40)
    draft: bool = False
    draft_reasons: list[_SchemaItem] = Field(default_factory=list, max_length=10)
    waiting_on: list[_SchemaItem] = Field(default_factory=list, max_length=20)
    waiting_detail: str = Field(default="", max_length=500)
    sensitive: list[_SchemaItem] = Field(default_factory=list, max_length=20)
    evidence: str = Field(default="", max_length=500)
    dependencies: list[_SchemaItem] = Field(default_factory=list, max_length=20)
    adr: str = Field(default="n/a", max_length=300)
    origin: str = Field(default="", max_length=160)
    verification: str = Field(default="", max_length=10_000)
    packs: list[_SchemaItem] = Field(default_factory=list, max_length=100)
    risks: str = Field(default="", max_length=5_000)


class IssueBodyRequest(BaseModel):
    problem: str = Field(..., min_length=1, max_length=20_000)
    type: str = Field(default="enhancement", max_length=40)
    priority: str = Field(default="", max_length=16)
    areas: list[_SchemaItem] = Field(default_factory=list, max_length=20)
    status: str = Field(default="open", max_length=200)
    blocked_by: list[_SchemaItem] = Field(default_factory=list, max_length=20)
    linked: list[_SchemaItem] = Field(default_factory=list, max_length=50)
    acceptance_criteria: list[_SchemaItem] = Field(default_factory=list, max_length=50)
    references: list[_SchemaItem] = Field(default_factory=list, max_length=50)


@app.post("/audit/pr-body", dependencies=[Depends(_require_mutating_auth)])
def post_pr_body(req: PrBodyRequest) -> JSONResponse:
    """Render a v1 structured PR body with at-a-glance status card and derived labels (#1458)."""
    from auditor import github_schema, trailers

    try:
        valid_packs = trailers.validate_pack_ids(req.packs) if req.packs else []
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    packs_md = trailers.summary_markdown(_output_dir(), valid_packs) if valid_packs else ""
    doc = github_schema.PrDocument(
        summary=req.summary,
        kind=req.kind,
        draft=req.draft,
        draft_reasons=tuple(req.draft_reasons),
        waiting_on=tuple(req.waiting_on),
        waiting_detail=req.waiting_detail,
        sensitive=tuple(req.sensitive),
        evidence=req.evidence,
        dependencies=tuple(req.dependencies),
        adr=req.adr,
        origin=req.origin,
        verification=req.verification,
        audit_packs_markdown=packs_md,
        risks=req.risks,
    )
    md = github_schema.render_pr_body(doc)
    derived = list(github_schema.derive_labels(doc))
    val = github_schema.validate_pr_body(md, is_draft=doc.draft, labels=derived)
    return JSONResponse({
        "markdown": md,
        "labels": derived,
        "validation": {"ok": val.ok, "errors": list(val.errors), "warnings": list(val.warnings)},
    })


@app.post("/audit/issue-body", dependencies=[Depends(_require_mutating_auth)])
def post_issue_body(req: IssueBodyRequest) -> JSONResponse:
    """Render a v1 structured GitHub issue body (#1458)."""
    from auditor import github_schema

    doc = github_schema.IssueDocument(
        problem=req.problem,
        type=req.type,
        priority=req.priority,
        areas=tuple(req.areas),
        status=req.status,
        blocked_by=tuple(req.blocked_by),
        linked=tuple(req.linked),
        acceptance_criteria=tuple(req.acceptance_criteria),
        references=tuple(req.references),
    )
    md = github_schema.render_issue_body(doc)
    val = github_schema.validate_issue_body(md)
    return JSONResponse({
        "markdown": md,
        "validation": {"ok": val.ok, "errors": list(val.errors), "warnings": list(val.warnings)},
    })


@app.get("/audit/packs/bundle")
def get_agent_pack_bundle(
    repo: str = Query(..., min_length=1, description="Target repo name (e.g. argus-cortex)"),
    token_budget: int = Query(
        default=DEFAULT_BUNDLE_TOKEN_BUDGET,
        ge=100,
        le=32000,
        description=f"Approx. token cap for briefs_markdown (~{CHARS_PER_TOKEN} chars/token)",
    ),
    q: str = Query(default="", description="Boost specialists matching id/title/path/kind"),
    limit_specialists: int = Query(default=5, ge=0, le=50),
    status: str = Query(
        default=",".join(BUNDLE_STATUSES),
        description="Specialist statuses to include (comma-separated); the default is the claimable ones",
    ),
) -> JSONResponse:
    """One-call mission bundle: world model + ranked specialist packs + capped briefs. A pack agents already refused
    is left out and counted in ``refused``."""
    from auditor import clear_packs, pack_feedback
    from auditor.agent_pack import build_pack_bundle, index_path, rebuild_index
    from conductor.publish import public_base_url

    out = _output_dir()
    if not index_path(out).exists():
        rebuild_index(out, public_base_url=public_base_url())
    try:
        bundle = build_pack_bundle(
            out,
            repo=repo,
            token_budget=token_budget,
            q=q,
            limit_specialists=limit_specialists,
            status=status,
            public_base_url=public_base_url(),
            refused=lambda pack_id: pack_feedback.refused(out, pack_id) is not None,
            reserved=lambda ids: clear_packs.reserved_reasons(out, ids),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if bundle["refused"]:
        bundle["hints"].append(f"{bundle['refused']} pack(s) agents already refused are left out. Those that wait for a "
                               "person's decision: GET /audit/work/triage?kind=decide&format=text (MCP triage_list), to go "
                               "through with your user.")
    # an agent's first call: the packs beside the briefs quote the same repo text the briefs wrap
    return JSONResponse(untrusted.bundle(bundle))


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
    # "resolved" only: a person's reason for resolving without validate_patch (>= 20 chars), recorded and counted.
    override_reason: str = Field(default="", max_length=1000)


class _ClassGuardRequest(BaseModel):
    repo: str
    commit: str
    proof_test: str
    fixtures: list[str] = []
    note: str = ""


@app.post("/audit/packs/{pack_id}/guard", dependencies=[Depends(_require_mutating_auth)])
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


@app.post("/audit/packs/{pack_id}/status", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
          responses=answers(StatusSaved))
def set_agent_pack_status(pack_id: str, request: _PackStatusRequest,
                          background_tasks: BackgroundTasks) -> JSONResponse:
    """Update a pack's lifecycle status (persisted in YAML and reflected in INDEX.json). One a person closed moves only
    for a person's own credential."""
    from auditor import clear_packs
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
    if request.status in HOLDING_STATUSES and (agent := action_log.agent()):
        # in_progress on a pack somebody holds already is its holder's next step, not a taking
        free = request.status == "claimed" or str((load_pack(_output_dir(), pack_id) or {}).get("status")
                                                  or "open") in CLAIMABLE_STATUSES
        held_for = clear_packs.reserved(_output_dir(), [pack_id]).get(pack_id) if free else None
        if held_for and held_for[1] != agent:
            action_log.note(reserved=held_for[0])
            if not request.take_reserved:
                action_log.refuse("pack_reserved")
                raise HTTPException(status_code=409, detail={
                    "error": f"pack {pack_id} is {clear_packs.reserved_why(*held_for)}; pick another pack. Only if a "
                             "person named this pack to you, send \"take_reserved\": true",
                    "reserved_for": held_for[1], "comparison": held_for[0]})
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
        raise HTTPException(status_code=503, detail=f"can't save the status: {exc}") from exc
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
    })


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


class _PackMoveRequest(BaseModel):
    owner_repo: str = Field(..., min_length=1, max_length=100, description="the scanned repo whose code the fix changes")
    reason: str = Field(..., min_length=20, max_length=1000, description="why the fix lives there")
    path: str = Field(default="", max_length=300, description="path[:line] in that repo, when you know it")


@app.post("/audit/packs/{pack_id}/move", dependencies=[Depends(_require_mutating_auth)])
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


@app.post("/audit/packs/{pack_id}/feedback", dependencies=[Depends(_require_mutating_auth)])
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


@app.get("/audit/feedback.json")
def get_pack_feedback_json(limit: int = Query(default=100, ge=1, le=1000)) -> JSONResponse:
    """Agent feedback across packs (#242): counts by category and pack, latest entries first."""
    from auditor import pack_feedback

    return JSONResponse(pack_feedback.for_agents(pack_feedback.summary(_output_dir(), limit=limit)))


@app.get("/audit/feedback/patterns")
def get_pack_feedback_patterns() -> JSONResponse:
    """What agents' feedback says again and again: scanner rules they keep calling wrong, and what stops them."""
    from auditor import pack_feedback

    return JSONResponse(pack_feedback.for_agents(pack_feedback.patterns(_output_dir())))


@app.get("/audit/packs/{pack_id}")
def get_agent_pack(pack_id: str) -> JSONResponse:
    """Return the full agent coding pack for *pack_id*."""
    from auditor.agent_pack import load_pack

    data = load_pack(_output_dir(), pack_id)
    if data is None:
        raise HTTPException(status_code=404, detail=f"Pack {pack_id!r} not found.")
    return JSONResponse(data)


@app.get("/audit/area-recurrence.json")
def get_area_recurrence_json(repo: str = Query("", max_length=200)) -> JSONResponse:
    """Area recurrence (#336): active packs with a close, earlier-resolved pack in the same file, plus the gate
    (the rule's precision on the hand labels). Evidence only."""
    from auditor import area_recurrence

    g = area_recurrence.gate(_output_dir())
    try:
        res = area_recurrence.scan(repo=repo)
    except SQLAlchemyError as exc:  # the DB down: expected, "unavailable" (no pgvector reads as unavailable already)
        logger.warning("area recurrence scan: %s", exc)
        res = {"available": False, "pairs": [], "reason": type(exc).__name__}
    except Exception as exc:  # anything else is a bug, and still "unavailable", never a 500
        logger.warning("area recurrence scan: %s", exc, exc_info=True)
        res = {"available": False, "pairs": [], "reason": type(exc).__name__}
    return JSONResponse(res | {"gate": g, "curve": area_recurrence.curve(_output_dir())})


@app.get("/audit/packs/{pack_id}/brief", response_class=PlainTextResponse)
def get_agent_pack_brief(pack_id: str) -> PlainTextResponse:
    """Markdown brief for a coding agent (also written as ``.md`` beside the YAML)."""
    from auditor import pack_feedback
    from auditor.agent_pack import AgentCodingPack, load_pack

    out = _output_dir()
    # rendered from the pack, never the .md sidecar: a sidecar written before #272 quotes the repo's text unmarked
    data = load_pack(out, pack_id)
    if data is None:
        raise HTTPException(status_code=404, detail=f"Pack {pack_id!r} not found.")
    from auditor import area_recurrence, stigmergy

    from conductor.publish import public_base_url

    brief = AgentCodingPack.from_dict(data, fallback_id=pack_id).to_brief_md(link_base=public_base_url())
    brief += stigmergy.brief_section(out, data)
    # the #336 trial: half of the packs whose file had a close finding fixed before are asked to sweep ("" else)
    brief += area_recurrence.brief_section(out, pack_id)
    # what earlier agents reported (#242), so the next one starts from it
    return PlainTextResponse(brief + pack_feedback.brief_section(pack_feedback.for_pack(out, pack_id)))


def _ingest_timeout_s() -> int:
    try:
        return max(1, int(os.getenv("AI_AUDIT_INGEST_TIMEOUT_S", "600")))
    except ValueError:
        return 600


@app.post("/audit/ingest", dependencies=[Depends(_require_mutating_auth)])
def trigger_ingest() -> JSONResponse:
    """Push the latest audit briefings to the RAG ingest service (audit_docs collection)."""
    script = Path(__file__).resolve().parents[1] / "scripts" / "ingest_ecosystem_to_rag.py"
    if not script.exists():
        raise HTTPException(status_code=500, detail="ingest_ecosystem_to_rag.py not found.")

    timeout_s = _ingest_timeout_s()
    try:
        result = subprocess.run(
            [sys.executable, str(script)],
            capture_output=True,
            env=os.environ.copy(),
            **LENIENT_TEXT,
            timeout=timeout_s,  # a hung RAG service must not hold this worker forever
        )
    except subprocess.TimeoutExpired as exc:
        logger.error("RAG ingest timed out after %ss", timeout_s)
        raise HTTPException(status_code=504, detail=f"Ingest timed out after {timeout_s}s.") from exc
    if result.returncode != 0:
        # stderr can name internal hosts, paths or credentialed URLs: log it, don't return it
        logger.error("RAG ingest failed (exit %s): %s", result.returncode, result.stderr[-4000:])
        raise HTTPException(
            status_code=500,
            detail=f"Ingest failed (exit {result.returncode}); see the audit-api log.",
        )
    logger.info("RAG ingest succeeded: %s", result.stdout[-2000:])
    return JSONResponse({"status": "ok"})
