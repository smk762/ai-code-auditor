"""FastAPI service exposing the ai-code-auditor as a submit-poll HTTP API: its ordinary routes.

The app, its middleware and its auth checks are in ``auditor/api_core.py``; what merges, tags, grants, resolves a pack or
checks its caller itself is in the ``auditor/api_*.py`` modules; ``auditor/api_app.py`` serves them together. Those are on
the protected list and this file isn't, so a route goes here only when one of ``api_core``'s checks, as its dependency, is
all the access control it has (``tests/test_api_authority.py``).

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
GET  /audit/work/clear-first          A repo's open PRs agents can finish, against the cap on them, and which to clear before a new pack (?repo=[&format=text])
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
GET  /audit/prs/approvals.json        Held PRs that miss only the owner's approval, and what the others still miss; read-only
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
    .venv/bin/uvicorn auditor.api_app:app --host 0.0.0.0 --port 8765
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from dataclasses import asdict

from argus_cortex.fs import PathRefused, safe_join
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auditor import action_log, limits, providers, untrusted
from auditor.api_models import answers
from auditor.api_models.handoff import HandoffMany, HandoffPart
from auditor.api_models.labelling import (
    SavedGoldLabel, SavedIntroducedLabel, SavedPackLabel, SavedPairLabel, SavedRelabel)
from auditor.api_models.review import PrReport
from auditor.api_models.search import SearchAnswer
from auditor.api_models.spend import Account
from auditor.api_models.structure import CycleDecided, DecisionStatus, DecisionWithdrawn, ExtractionDecided
from auditor.api_models.wiki import AskAnswer, AskRefused, RegenerateStarted, ReportedBug
from auditor.api_core import (
    _NO_STORE,
    _output_dir,
    _person_by,
    _require_mutating_auth,
    _require_person_auth,
    slow_requests,
)
from auditor.api_evidence import _validation_slot, test_timeout_s
from auditor.agent_pack import (
    BUNDLE_STATUSES, CHARS_PER_TOKEN, DEFAULT_BUNDLE_TOKEN_BUDGET, PACK_DISCOVERY)
from auditor.config import load_ecosystem_config
from auditor.db import AuditRun, FindingRecord, PipelineCheckpoint, RepoRun, db_session, utcnow
from auditor.git_ops import failure_cause, redact_secrets
from auditor.locks import release_lock
from auditor.proc import release, stop
from auditor.public_errors import CHECKOUT_UNRESOLVED, log_output, public_error, public_tail
from auditor.run_views import SUCCESS_STATUSES, repo_run_to_dict
from auditor.routes import UI_TAG, person
from auditor.run_views import run_to_dict as _row_to_dict
from auditor.textio import LENIENT_TEXT

logger = logging.getLogger(__name__)

# The ordinary routes. ``auditor/api_app.py`` puts them on the app, the protected ones in their places between them.
router = APIRouter()

# ---------------------------------------------------------------------------
# Active-run tracking (in-memory, single slot)
# ---------------------------------------------------------------------------

_active_run_id: str | None = None
_active_process: subprocess.Popen | None = None
_PIPELINE_REAP_S = 10  # a killed pipeline is gone at once; longer means the kill didn't land, and waiting won't help
_active_run_lock = threading.Lock()
_cancel_event = threading.Event()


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
            errs.append(f"Pipeline output before the stop: {public_tail(stderr_tail, 1500)}")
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
        msg = f"Pipeline output after cancel: {public_tail(stderr_tail, 1500)}"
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
    if rc != 0 and stderr:  # the run's record keeps only its end, without folders
        logger.error("Audit pipeline %s failed (exit %s); its output:\n%s", run_id, rc, log_output(stderr))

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
            with db_session() as session:
                row = session.execute(
                    select(AuditRun).where(AuditRun.run_id == run_id)
                ).scalar_one_or_none()
                if row is not None:
                    meta = dict(row.metadata_json or {})
                    errs = list(meta.get("errors", []))
                    errs.append(f"Pipeline exit {rc}: {public_tail(stderr or '', 2000)}")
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


@router.get("/audit/health")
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


@router.post("/audit/run", status_code=202, dependencies=[Depends(_require_mutating_auth)])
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
        raise HTTPException(status_code=500, detail=f"the limits config is invalid: {public_error(exc)}") from exc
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


@router.get("/audit/runs")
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


@router.get("/audit/runs/{run_id}/repos")
def list_run_repos(run_id: str) -> JSONResponse:
    """Per-repository status rows, updated as the pipeline processes each repo."""
    if _db_get_run(run_id) is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found.")
    return JSONResponse(_db_list_repo_runs(run_id))


# An SSE stream closes after this long with a ``timeout`` event; the client reconnects.
STREAM_MAX_S = 1800.0


@router.get("/audit/runs/{run_id}/stream")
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


@router.get("/audit/runs/{run_id}")
def get_run(run_id: str) -> JSONResponse:
    """Return status and results for a specific run."""
    row = _db_get_run(run_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found.")
    return JSONResponse(row)


@router.post("/audit/runs/{run_id}/cancel", dependencies=[Depends(_require_mutating_auth)])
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


@router.delete("/audit/runs/{run_id}", status_code=204, dependencies=[Depends(_require_mutating_auth)])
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


@router.get("/audit/reports/{run_id}", response_class=PlainTextResponse)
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


@router.get("/audit/topology")
def get_service_topology():
    """The topology now lives on the ecosystem map; kept as a redirect for old links."""
    from fastapi.responses import RedirectResponse

    return RedirectResponse("/ui/topology", status_code=307)


@router.get("/audit/topology/legacy")
def get_service_topology_legacy() -> FileResponse:
    """The generated single-file topology HTML (pre-map).  404 if not yet generated."""
    path = Path(_output_dir()) / "service_topology.html"
    if not path.exists():
        raise HTTPException(
            status_code=404,
            detail="Service topology has not been generated yet — run an ecosystem audit first.",
        )
    return FileResponse(path, media_type="text/html")


@router.get("/audit/brand/packages/{package}.svg")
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


@router.get("/audit/work.json")
def get_work_json(repo: str = Query(default="", max_length=200)) -> JSONResponse:
    """Every work pack in a repo (all kinds and statuses), its counts and its trend; without repo, the repo list."""
    from auditor.work import work_data

    return JSONResponse(work_data(_output_dir(), repo.strip()))


def _asker(token: str | None) -> str:
    """The agent a read's token names, "" for none or a refused one: it changes only what the answer offers."""
    from auditor import agent_tokens

    try:
        grant = agent_tokens.resolve(token or "")
    except agent_tokens.TokenRefused:
        return ""
    return grant.agent if grant else ""


@router.get("/audit/work/handoff", tags=[UI_TAG], responses=answers(HandoffPart | HandoffMany))
def get_work_handoff(
    repo: str = Query(default="", max_length=200, description="omit to hand over ids from several repos, one part each"),
    ids: str = Query(..., min_length=1, max_length=40000,
                     description="comma-separated pack ids; the 25 most severe per repo are handed over"),
    format: Literal["json", "text"] = Query(default="json"),  # query-parameter name
    loop: bool = Query(default=False, description="the pack loop's variant: its last step stops at the open PR"),
    named: bool = Query(default=False, description="a person picked these packs: no open PR comes before them (recorded at the claim, not checked)"),
    x_api_token: str | None = Header(default=None, alias="X-API-Token"),
):
    """Agent instructions for working the given packs: what the work page copies, and what an agent fetches itself.

    Read-only, no auth: it names packs and routes, and every step it describes needs the token. ``loop=1`` (one
    repo) is what the unattended pack loop fetches: the same steps, but the session stops at the open PR because
    the loop's CI pass follows CI (#417). For a repo with too many open PRs agents can finish, the text opens with
    those to clear first (``auditor/pr_cap.py``), unless every pack is HIGH or above, or ``named=1``."""
    from conductor.publish import agent_api_base

    from auditor import clear_packs, pr_cap
    from auditor.work import handoff, handoff_many, work_entries

    # The instruction is a curl an agent runs from its own shell, so a relative URL won't do.
    base, out = agent_api_base(), _output_dir()

    def reserved(pack_ids: list[str]) -> dict[str, str]:
        return clear_packs.reserved_reasons(out, pack_ids)

    res = (handoff(out, repo.strip(), ids.split(","), base_url=base, loop=loop,
                   reserved=reserved, named=named) if repo.strip()
           else handoff_many(out, ids.split(","), base_url=base, reserved=reserved, named=named))
    if not (loop or named):
        given = set(res["ids"])
        severities = {str(e["id"]): str(e.get("severity") or "") for e in work_entries(Path(out)) if e.get("id") in given}
        res = pr_cap.lead_hand_off(out, res, severities, _asker(x_api_token), base)
    if format == "text":
        return PlainTextResponse(res["prompt"])
    return JSONResponse(res)


@router.get("/audit/work/next")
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
    ``skip_dropped`` is how many ids of *skip* were past ``clear_packs.MAX_SKIP`` and ignored. In a repo with too many
    open PRs agents can finish, only a HIGH or CRITICAL pack is handed out; else ``none`` and ``clear_first``
    (``auditor/pr_cap.py``), whose ``prompt`` says what to do. ``unlanded`` is the asker's fixes that left the landing
    queue without landing, whose ``prompt`` comes before any pack, or null."""
    from auditor import clear_packs, pr_cap
    from conductor.publish import agent_api_base

    given = [i for i in skip.split(",") if i.strip()]
    ids = given[:clear_packs.MAX_SKIP]
    agent, out, gates = _asker(x_api_token), _output_dir(), []

    def cap() -> pr_cap.Gate:
        gates.append(pr_cap.check(out, repo.strip(), agent))
        return gates[-1]

    try:
        res = clear_packs.next_pack(out, repo.strip(), severity=severity, skip=ids, agent=agent, cap=cap)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    res["unlanded"] = clear_packs.unlanded(out, repo.strip(), agent, agent_api_base())
    if res["clear_first"]:
        res["clear_first"]["prompt"] = pr_cap.clear_first(gates[-1], agent_api_base())
    if len(given) > len(ids):
        res["skip_dropped"] = len(given) - len(ids)
    if res.get("pack"):
        res["brief"] = bytes(get_agent_pack_brief(res["pack"]["id"]).body).decode("utf-8")
    return JSONResponse(res)


# Output dirs with a regenerate claimed in this process, from the 202 until its thread ends.
_wiki_regen_lock = threading.Lock()
_wiki_regen_claimed: set[str] = set()


def wiki_regenerating() -> bool:
    """For the status routes: the thread takes the refresh's file lock some time after the 202."""
    return _output_dir() in _wiki_regen_claimed


@router.post("/audit/wiki/{repo}/regenerate", status_code=202, dependencies=[Depends(_require_mutating_auth)],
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


@router.post("/audit/wiki/{repo}/ask", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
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


@router.get("/audit/search", tags=[UI_TAG], responses=answers(SearchAnswer))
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
        raise HTTPException(status_code=502, detail=public_error(exc)) from exc


@router.get("/audit/wiki/refresh")
def get_wiki_refresh_status() -> JSONResponse:
    """Whether a wiki refresh is running or paused on purpose (``wiki.refresh_paused``), and the record of the last one."""
    from wiki.refresh import is_running, last_run, paused

    running = wiki_regenerating() or is_running(_output_dir())
    return JSONResponse({"running": running, "paused": paused(), "last": last_run(_output_dir())})


@router.get("/audit/wiki/{repo}")
def get_wiki_repo_json(repo: str) -> JSONResponse:
    """A repo's wiki INDEX (page tree, citation stats, cited files) plus behind-dev state."""
    from auditor.ui_wiki import repo_index

    idx = repo_index(_output_dir(), repo)
    if idx is None:
        raise HTTPException(status_code=404, detail=f"No wiki for {repo!r}.")
    return JSONResponse(idx)


@router.get("/audit/wiki/{repo}/{page}")
def get_wiki_page_json(repo: str, page: str) -> JSONResponse:
    """One page's markdown and metadata (citations as written, unlinked)."""
    from auditor.ui_wiki import page_data

    d = page_data(_output_dir(), repo, page)
    if d is None:
        raise HTTPException(status_code=404, detail=f"No wiki page {page!r} for {repo!r}.")
    return JSONResponse({"repo": d["repo"], "page": d["page"], "markdown": d["markdown"],
                         "source_sha": d["index"].get("source_sha")})


@router.get("/audit/architecture.json")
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


@router.post("/audit/wiki/{repo}/report", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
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
                            f"{public_error(exc)}. In Docker, ./rules must be mounted (docker-compose.yml).") from exc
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


@router.post("/audit/extraction/{candidate_id}/decision", tags=[UI_TAG], responses=answers(ExtractionDecided),
          dependencies=[Depends(_require_person_auth)])
def post_extraction_decision(candidate_id: str, request: _ExtractionDecision) -> JSONResponse:
    """Approve (writes the candidate's pack, reopening it if closed) or dismiss (its pack becomes wontfix)."""
    from auditor.extraction import decide, decisions_path
    from conductor.publish import public_base_url

    return _decision_call(lambda: decide(
        _output_dir(), candidate_id, request.status, target_repo=request.target_repo.strip(),
        target_module=request.target_module.strip(), units=request.units, note=request.note,
        repo_paths=_repo_paths(), public_base_url=public_base_url(), person=_person_by()), candidate_id, "extraction", decisions_path())


@router.delete("/audit/extraction/{candidate_id}/decision", tags=[UI_TAG], responses=answers(DecisionWithdrawn),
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


@router.post("/audit/cycles/{cycle_id}/decision", tags=[UI_TAG], responses=answers(CycleDecided),
          dependencies=[Depends(_require_mutating_auth)])
def post_cycle_decision(cycle_id: str, request: _CycleDecision) -> JSONResponse:
    """Approve a module cycle (writes its pack) or dismiss it (its pack becomes wontfix)."""
    from auditor.structure_packs import decide, decisions_path
    from conductor.publish import public_base_url

    return _decision_call(lambda: decide(_output_dir(), cycle_id, request.status, note=request.note,
                                         public_base_url=public_base_url(), person=_person_by()), cycle_id, "cycle", decisions_path())


@router.delete("/audit/cycles/{cycle_id}/decision", tags=[UI_TAG], responses=answers(DecisionWithdrawn),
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


@router.post("/audit/cycles/{cycle_id}/proposal", dependencies=[Depends(_require_mutating_auth)])
def post_cycle_proposal(cycle_id: str, request: _CycleProposal) -> JSONResponse:
    """Store an agent's proposed fix: it fills the approval note, and changes no decision or pack."""
    from auditor.structure_packs import propose
    from auditor.structure_proposals import proposals_path

    return _decision_call(lambda: propose(_output_dir(), cycle_id, request.model_dump(by_alias=True)),
                          cycle_id, "cycle proposal", proposals_path())


class _Relabel(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    label: str = Field(default="", max_length=40)  # "" clears the relabel


@router.post("/audit/class-relabel", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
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
        raise HTTPException(status_code=503, detail=f"can't write the review file: {public_error(exc)}") from exc


class _GoldLabel(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    label: str = Field(default="", max_length=40)  # "" removes the label


@router.post("/audit/class-gold", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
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
        raise HTTPException(status_code=503, detail=f"can't write the gold file: {public_error(exc)}") from exc


@router.post("/audit/class-gold/settle", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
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
        raise HTTPException(status_code=503, detail=f"can't write the review file: {public_error(exc)}") from exc


@router.post("/audit/class-gold/recheck", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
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
        raise HTTPException(status_code=503, detail=f"can't write the review file: {public_error(exc)}") from exc


@router.get("/audit/findings.json")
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


@router.get("/audit/usage.json")
def get_usage_json(range: str = "month") -> Response:
    """Spend-ledger aggregates for the usage dashboard. range: month | 7d | 14d | 30d | 90d. Rebuilt when the ledger
    changes, else served from memory for up to 30 s (``usage_dashboard.usage_json``)."""
    from auditor.usage_dashboard import usage_json

    if range not in {"month", "7d", "14d", "30d", "90d"}:
        raise HTTPException(status_code=400, detail="range must be month, 7d, 14d, 30d or 90d")
    return Response(usage_json(range), media_type="application/json")


class _CreditReading(BaseModel):
    provider: str = Field(min_length=1, max_length=40, description="a provider's account id; any other is refused (422)",
                          json_schema_extra={"enum": list(providers.BY_ID)})
    usd: float = Field(ge=0, allow_inf_nan=False)
    note: str = Field(default="", max_length=200)


@router.post("/audit/usage/credit", dependencies=[Depends(_require_person_auth)], tags=[UI_TAG],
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


@router.post("/audit/prs/refresh", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
          responses=answers(PrReport))
def post_pr_intel_refresh() -> JSONResponse:
    """Rebuild PR intel from GitHub now (read-only on GitHub; rewrites the cache)."""
    from auditor.pr_intel import refresh

    try:
        report = refresh(output_dir=_output_dir())
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return JSONResponse(report)


@router.get("/audit/test-env.json")
def get_test_env_json() -> JSONResponse:
    """Last test-env readiness report: per project, whether validate_patch can collect its tests
    (``ai-audit test-env``, nightly). Reads the file; the check itself never runs in the API."""
    from auditor.test_env_readiness import load_report

    rep = load_report(_output_dir())
    if rep is None:
        raise HTTPException(status_code=404, detail="no test-env report yet; run `ai-audit test-env`")
    return JSONResponse(rep)


@router.get("/audit/readiness.json")
def get_readiness_json() -> JSONResponse:
    """Last agent-readiness report (#164): each repo's level, its checks, and level beside waived and unverified
    rates (``ai-audit readiness``, nightly). Served for people; read by no gate or autonomy. Its failed checks open
    readiness packs nightly (#545), which come to agents as packs, not through this route."""
    from auditor.repo_readiness import load_report

    rep = load_report(_output_dir())
    if rep is None:
        raise HTTPException(status_code=404, detail="no readiness report yet; run `ai-audit readiness`")
    return JSONResponse(rep)


@router.get("/audit/prose-rules.json")
def get_prose_rules_json() -> JSONResponse:
    """Last prose-rules report (#59): each repo's agent-doc rules and the check enforcing each, or that none
    does (``ai-audit prose-rules``). Report-only: served for people, read by no gate, autonomy or pack writer."""
    from auditor.prose_rules import load_report

    rep = load_report(_output_dir())
    if rep is None:
        raise HTTPException(status_code=404, detail="no prose-rules report yet; run `ai-audit prose-rules`")
    return JSONResponse(rep)


@router.get("/audit/verification-targets.json")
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


@router.post("/audit/pack-savings/refresh", dependencies=[Depends(_require_mutating_auth)])
def post_pack_savings_refresh() -> JSONResponse:
    """Re-measure pack token savings now (reads mirrors and packs; appends to the history)."""
    from auditor.pack_savings import refresh

    return JSONResponse(refresh(output_dir=_output_dir()))


@router.post("/audit/packs/gc", dependencies=[Depends(_require_mutating_auth)])
def post_pack_gc(dry_run: bool = True, force: bool = False, repo: str = "") -> JSONResponse:
    """Pack GC (#67): close open finding packs no scan reports any more as ``obsolete``, and wontfix
    packs whose code is gone or whose duplicate-of pack is closed.
    Dry run by default (``?dry_run=0`` applies); ``force`` overrides the per-repo hold."""
    from auditor import pack_gc
    from conductor.publish import public_base_url

    return JSONResponse(pack_gc.run(_output_dir(), dry_run=dry_run, force=force, repo=repo,
                                    public_base_url=public_base_url()))


@router.get("/audit/trust.json")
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


@router.post("/audit/outcome-labels", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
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
        raise HTTPException(status_code=503, detail=f"can't write the labels file: {public_error(exc)}") from exc


_actions_refresh_lock = threading.Lock()


@router.get("/audit/actions/records.json")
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


@router.get("/audit/actions/summary.json")
def get_action_summary_json(group_by: str = "action_type,model,tier", agent: str | None = None,
                            model: str | None = None, tier: str | None = None, action_type: str | None = None,
                            repo: str | None = None, since: str | None = None, until: str | None = None) -> JSONResponse:
    """The action record grouped (default by action type, model and tier): count, success share, total and mean
    backed USD, tokens. Same as ``/audit/actions/records.json?group_by=``."""
    return get_action_records_json(agent=agent, model=model, tier=tier, action_type=action_type, repo=repo,
                                   since=since, until=until, group_by=group_by or "action_type,model,tier")


@router.post("/audit/actions/refresh", dependencies=[Depends(_require_mutating_auth)])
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


@router.post("/audit/cost/refresh", dependencies=[Depends(_require_mutating_auth)])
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


@router.post("/audit/repro-labels", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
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
        raise HTTPException(status_code=503, detail=f"can't write the labels file: {public_error(exc)}") from exc


class _PairLabel(BaseModel):
    pair_id: str = Field(min_length=3, max_length=400)
    label: str = Field(default="", max_length=40)  # "" removes the label
    round: str = Field(default="", max_length=20)  # "" is round 1; "recheck" the #336 recheck; "matched" the matcher


@router.post("/audit/recurrence-labels", dependencies=[Depends(_require_mutating_auth)], tags=[UI_TAG],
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
        raise HTTPException(status_code=503, detail=f"can't write the labels file: {public_error(exc)}") from exc


class _IntroducedLabel(BaseModel):
    id: str = Field(min_length=3, max_length=200)
    label: str = Field(max_length=40)
    note: str = Field(default="", max_length=500)


@router.post("/audit/introduced-labels", dependencies=[Depends(_require_person_auth)], tags=[UI_TAG],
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
        raise HTTPException(status_code=503, detail=f"can't write the introduced labels: {public_error(exc)}") from exc


@router.get("/audit/trust/eval.json")
def get_trust_eval_json() -> JSONResponse:
    """Reliability gates (#63): pass / fail / insufficient data / not built, plus the epic's exit criteria."""
    from auditor.trust_eval import REPORT_NAME

    path = Path(_output_dir()) / REPORT_NAME
    if not path.exists():
        raise HTTPException(status_code=404, detail="No trust eval yet: run `ai-audit eval trust`.")
    return JSONResponse(json.loads(path.read_text(encoding="utf-8")))


@router.get("/audit/trust/policy.json")
def get_trust_policy_json() -> JSONResponse:
    """The trust policy (#546), assembled now from the config, constants and reports the code loads. Read-only.
    500 when the autonomy config is invalid: then nothing that decides autonomy can run either."""
    from auditor import trust_policy
    from auditor.comparisons import ComparisonsError

    try:
        return JSONResponse(trust_policy.build(_output_dir()))
    except ComparisonsError as exc:
        raise HTTPException(status_code=500, detail=f"the comparisons config is invalid: {public_error(exc)}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"the autonomy config is invalid: {public_error(exc)}") from exc


_comparisons_refresh_lock = threading.Lock()


@router.post("/audit/trust/comparisons/refresh", dependencies=[Depends(_require_mutating_auth)])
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
        raise HTTPException(status_code=500, detail=f"the comparisons config is invalid: {public_error(exc)}") from exc
    finally:
        _comparisons_refresh_lock.release()


@router.post("/audit/trust/refresh", dependencies=[Depends(_require_mutating_auth)])
def post_trust_refresh(github: bool = False) -> JSONResponse:
    """Recompute trust metrics now (``?github=1`` also re-lists agent PRs); appends to the history. 503, with
    the last report kept, when the build lost the scans or the mirrors that report had."""
    from auditor.trust_metrics import LostInputs, refresh

    try:
        return JSONResponse(refresh(_output_dir(), refresh_github=github)["headline"])
    except LostInputs as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/audit/topology.json")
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


@router.post("/audit/validate", dependencies=[Depends(_require_mutating_auth), Depends(_validation_slot)])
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


@router.post("/audit/diff", dependencies=[Depends(_require_mutating_auth)])
def audit_diff(request: _DiffAuditRequest) -> JSONResponse:
    """Audit the files touched by a unified diff.

    Supply either ``diff`` (raw unified diff text) or ``compare_branch``
    (generates ``git diff <branch>...HEAD`` from the configured repo path). With ``background``, reviews not
    cached yet are sent as a Message Batch: the answer is ``status: pending`` with ``pending_batches`` (waiting,
    not failed), and the same request sent again after the batch ends answers from the cache.
    """
    from auditor.diff_auditor import blind_reason, get_diff_from_branch, run_diff_audit
    from auditor.repo_resolver import RESOLVE_ERRORS, resolve_repo_path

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
        except RESOLVE_ERRORS as exc:
            logger.warning("diff-audit: %s: checkout not resolved: %s", request.repo, exc)
            raise HTTPException(status_code=400, detail=CHECKOUT_UNRESOLVED) from exc
        try:
            diff_text = get_diff_from_branch(repo_path, request.compare_branch)
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=public_error(exc)) from exc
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


# ── Repo status + raw diff endpoints ─────────────────────────────────────────

@router.get("/audit/repos/status")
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
            logger.warning("repos status: %s: checkout not resolved: %s", repo.name, exc)
            entry["diff_error"] = f"path error: {CHECKOUT_UNRESOLVED}"
            entry["path_missing"] = True
            results.append(entry)
            continue
        except Exception as exc:  # anything else is a bug, still kept to its row, not the whole list
            logger.warning("repos status: %s: path error: %s", repo.name, exc, exc_info=True)
            entry["diff_error"] = f"path error: {CHECKOUT_UNRESOLVED}"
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
                    logger.warning("repos status: %s: git diff failed: %s", repo.name, redact_secrets(stderr)[:800])
                    entry["diff_error"] = f"git diff failed: {failure_cause(stderr, 'diff')}"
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
        except RuntimeError as exc:  # a GitError, or a base that is no plain ref
            entry["diff_error"] = public_error(exc)
        except Exception as exc:  # one repo's failure goes in its row, not the whole list
            logger.warning("repos status: %s: git failed: %s", repo.name, exc, exc_info=True)
            entry["diff_error"] = "the checkout could not be read; see the audit-api log"

        results.append(entry)

    return JSONResponse(results)


class _RawDiffRequest(BaseModel):
    repo: str
    compare_branch: str


@router.post("/audit/git/diff", dependencies=[Depends(_require_mutating_auth)])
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
        logger.warning("git diff: %s: checkout not resolved: %s", request.repo, exc, exc_info=True)
        return JSONResponse({
            "diff": "", "is_empty": True,
            "base_branch": request.compare_branch,
            "error": CHECKOUT_UNRESOLVED,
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
            error  = f"git diff failed: {failure_cause(stderr, 'diff')}"
            logger.warning("git diff: %s: %s", request.repo, redact_secrets(stderr)[:800])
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


def _git_checkout(repo_cfg: Any) -> Path:
    """The checkout a git route works in, or a 500 that says it can't be resolved."""
    from auditor.repo_resolver import RESOLVE_ERRORS, resolve_repo_path

    try:
        return resolve_repo_path(repo_cfg)
    except RESOLVE_ERRORS as exc:
        logger.exception("git: %s: checkout not resolved", repo_cfg.name)
        raise HTTPException(status_code=500, detail=CHECKOUT_UNRESOLVED) from exc


@router.post("/audit/git/branch", dependencies=[Depends(_require_mutating_auth)])
def git_create_branch(request: _GitBranchRequest) -> JSONResponse:
    """Create (and check out) a ``repair/<slug>`` branch for *repo*.

    Returns:
        branch:      str  — full branch name, e.g. "repair/ext-retry-001".
        base_branch: str  — branch forked from.
        is_new:      bool — False if the branch already existed.
    """
    from auditor.git_ops import create_repair_branch, GitError

    cfg = load_ecosystem_config()
    repo_cfg = next((r for r in cfg.repos if r.name == request.repo), None)
    if repo_cfg is None:
        raise HTTPException(status_code=404, detail=f"Repo {request.repo!r} not found.")

    repo_path = _git_checkout(repo_cfg)
    try:
        result = create_repair_branch(
            repo_path,
            slug=request.slug,
            base_branch=request.base_branch or None,
        )
    except GitError as exc:
        raise HTTPException(status_code=409, detail=public_error(exc)) from exc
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


@router.post("/audit/git/commit", dependencies=[Depends(_require_mutating_auth)])
def git_commit(request: _GitCommitRequest) -> JSONResponse:
    """Stage the repair-touched files and commit them to the current branch.

    Returns:
        sha:          str  — 40-char commit hash, or "" when nothing was staged.
        branch:       str  — branch committed to.
        files_staged: int  — number of files in the commit.
        skipped:      bool — True when nothing was staged (clean working tree).
    """
    from auditor.git_ops import commit_repair, GitError

    cfg = load_ecosystem_config()
    repo_cfg = next((r for r in cfg.repos if r.name == request.repo), None)
    if repo_cfg is None:
        raise HTTPException(status_code=404, detail=f"Repo {request.repo!r} not found.")

    repo_path = _git_checkout(repo_cfg)
    try:
        result = commit_repair(
            repo_path,
            message=request.message,
            patch_text=request.patch,
            author_name=request.author_name,
            author_email=request.author_email,
        )
    except GitError as exc:
        raise HTTPException(status_code=409, detail=public_error(exc)) from exc
    except Exception as exc:
        logger.exception("git_commit failed for %r", request.repo)
        raise HTTPException(status_code=500, detail="Internal error committing the repair; see the audit-api log.") from exc

    return JSONResponse({
        "repo":          request.repo,
        "sha":           result.sha,
        "branch":        result.branch,
        "files_staged":  result.files_staged,
        "short_message": result.short_message,
        "skipped":       result.sha == "",
    })


@router.post("/audit/git/push", dependencies=[Depends(_require_mutating_auth)])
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

    try:
        branch, remote = _push_args(request.branch, request.remote)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    cfg = load_ecosystem_config()
    repo_cfg = next((r for r in cfg.repos if r.name == request.repo), None)
    if repo_cfg is None:
        raise HTTPException(status_code=404, detail=f"Repo {request.repo!r} not found.")

    repo_path = _git_checkout(repo_cfg)
    try:
        result = push_repair_branch(
            repo_path,
            branch=branch or None,
            remote=remote,
        )
    except GitError as exc:
        raise HTTPException(status_code=409, detail=public_error(exc)) from exc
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


@router.get("/reports/mithrandir/LATEST.json")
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


@router.get("/reports/mithrandir/LATEST.md", response_class=PlainTextResponse)
def mithrandir_latest_md() -> str:
    """Serve the TTS-safe companion briefing for Holly."""
    from conductor.publish import mithrandir_dir

    path = mithrandir_dir(_output_dir()) / "LATEST.md"
    if not path.exists():
        raise HTTPException(status_code=404, detail="LATEST.md not published yet.")
    return path.read_text(encoding="utf-8")


@router.get("/audit/packs")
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


@router.get("/audit/packs/board.json")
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


@router.get("/audit/house-rules", response_class=PlainTextResponse)
def get_house_rules() -> PlainTextResponse:
    """How an agent takes work to a merged PR without being prompted at each step. Read-only, no auth."""
    return PlainTextResponse((Path(__file__).parent / "house_rules.md").read_text(encoding="utf-8"),
                             media_type="text/markdown; charset=utf-8")


@router.post("/audit/cleanup/{bot}/run", dependencies=[Depends(_require_mutating_auth)])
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


@router.get("/audit/agent-flow", response_class=PlainTextResponse)
def get_agent_flow(repo: str = Query(..., min_length=1, max_length=200)) -> PlainTextResponse:
    """The pack flow for one scanned repo (markdown): what each suite repo's committed stub fetches, so the flow
    changes here, in one commit, not in a PR per repo. 404 for a repo not enabled in the ecosystem config, so a
    name never reaches the text unchecked. Read-only, no auth."""
    from auditor.config import load_ecosystem_config
    from auditor.pack_awareness import render_flow

    if repo not in {r.name for r in load_ecosystem_config().repos if r.enabled}:
        raise HTTPException(status_code=404, detail=f"Unknown repo {repo!r}.")
    return PlainTextResponse(render_flow(repo), media_type="text/markdown; charset=utf-8")


@router.get("/audit/watchdog.json")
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


@router.get("/audit/validate/circuits.json")
def get_validate_circuits() -> JSONResponse:
    """The timeout circuit (``auditor/validate_circuit.py``): each (repo, base commit) with timed-out validate_patch
    runs counted, and which are open (refused at once). Read-only, no auth."""
    from auditor import validate_circuit

    rows = validate_circuit.entries(_output_dir())
    return JSONResponse({"threshold": validate_circuit.threshold(), "test_timeout_s": test_timeout_s(),
                         "open": [r for r in rows if r.get("opened_at")], "counting": [r for r in rows
                                                                                       if not r.get("opened_at")]})


@router.post("/audit/validate/circuits/clear", dependencies=[Depends(_require_person_auth)])
def post_validate_circuit_clear(body: _CircuitClear) -> JSONResponse:
    """A person closes a repo's timeout circuits (every base commit) after fixing the slow suite or raising
    ``validate.test_timeout_s``. A person only: no agent token (admin included) reopens validation it timed out. Same as
    ``ai-audit validate-circuit --clear <repo>``."""
    from auditor import validate_circuit

    who = action_log.agent() or "person"
    cleared = validate_circuit.clear(_output_dir(), body.repo.strip(), by=who)
    action_log.note(repo=body.repo.strip(), circuit="cleared", cleared=len(cleared))
    return JSONResponse({"repo": body.repo.strip(), "cleared": cleared, "reason": body.reason.strip()})


@router.get("/audit/pr-summary")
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


@router.post("/audit/pr-body", dependencies=[Depends(_require_mutating_auth)])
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


@router.post("/audit/issue-body", dependencies=[Depends(_require_mutating_auth)])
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


@router.get("/audit/packs/bundle")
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
    x_api_token: str | None = Header(default=None, alias="X-API-Token"),
) -> JSONResponse:
    """One-call mission bundle: world model + ranked specialist packs + capped briefs. A pack agents already refused
    is left out and counted in ``refused``. In a repo with too many open PRs agents can finish, the packs to claim are the
    HIGH and CRITICAL ones, and the briefs open with the PRs to clear first (``clear_first``, ``auditor/pr_cap.py``)."""
    from auditor import clear_packs, pack_feedback, pr_cap
    from auditor.agent_pack import build_pack_bundle, index_path, rebuild_index
    from conductor.publish import agent_api_base, public_base_url

    out = _output_dir()
    if not index_path(out).exists():
        rebuild_index(out, public_base_url=public_base_url())
    gate, capped = pr_cap.for_bundle(out, repo.strip(), _asker(x_api_token))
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
            capped=capped,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    bundle = pr_cap.lead_bundle(gate, bundle, agent_api_base())
    if bundle["refused"]:
        bundle["hints"].append(f"{bundle['refused']} pack(s) agents already refused are left out. Those that wait for a "
                               "person's decision: GET /audit/work/triage?kind=decide&format=text (MCP triage_list), to go "
                               "through with your user.")
    # an agent's first call: the packs beside the briefs quote the same repo text the briefs wrap
    return JSONResponse(untrusted.bundle(bundle))


@router.get("/audit/feedback.json")
def get_pack_feedback_json(limit: int = Query(default=100, ge=1, le=1000)) -> JSONResponse:
    """Agent feedback across packs (#242): counts by category and pack, latest entries first."""
    from auditor import pack_feedback

    return JSONResponse(pack_feedback.for_agents(pack_feedback.summary(_output_dir(), limit=limit)))


@router.get("/audit/feedback/patterns")
def get_pack_feedback_patterns() -> JSONResponse:
    """What agents' feedback says again and again: scanner rules they keep calling wrong, and what stops them."""
    from auditor import pack_feedback

    return JSONResponse(pack_feedback.for_agents(pack_feedback.patterns(_output_dir())))


@router.get("/audit/packs/{pack_id}")
def get_agent_pack(pack_id: str) -> JSONResponse:
    """Return the full agent coding pack for *pack_id*."""
    from auditor.agent_pack import load_pack

    data = load_pack(_output_dir(), pack_id)
    if data is None:
        raise HTTPException(status_code=404, detail=f"Pack {pack_id!r} not found.")
    return JSONResponse(data)


@router.get("/audit/area-recurrence.json")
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


@router.get("/audit/packs/{pack_id}/brief", response_class=PlainTextResponse)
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


@router.post("/audit/ingest", dependencies=[Depends(_require_mutating_auth)])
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
        logger.error("RAG ingest failed (exit %s): %s", result.returncode, log_output(result.stderr)[-4000:])
        raise HTTPException(
            status_code=500,
            detail=f"Ingest failed (exit {result.returncode}); see the audit-api log.",
        )
    logger.info("RAG ingest succeeded: %s", log_output(result.stdout)[-2000:])
    return JSONResponse({"status": "ok"})
