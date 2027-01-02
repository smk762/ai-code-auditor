"""The pack loop: after the nightly scan, work the most severe packs an agent can resolve, one headless Claude Code
session per pack, and record what each one cost and achieved.

Selection (:func:`select`) is free: it reads the pack index, feedback and attempt history, and drops what an agent
can't resolve before any money is spent:

* not work (the world model), or not open / unverified, unless it is a **stale claim**: claimed or in progress with
  no status change for ``stale_days`` and no PR. A stale claim is released (back to ``open``, compare-and-set on its
  current status, with a note) just before its session starts.
* agents refused it (:func:`auditor.pack_feedback.refused`): it waits for a person's decision,
* :data:`MAX_FAILED_ATTEMPTS` or more failed ``validate_patch`` runs, counted again from a person's answer to fix the
  pack (``pack_decisions``). A pack a lower model failed, raised to HIGH, is
  instead dropped once each model of the HIGH cell, then each ``last_resort`` one, had its one try (:func:`_nobody_left`);
  one pinned to Opus (security) keeps the plain limit,
* no working checkout ``~/<repo>`` (never a mirror), or a checkout with nothing ``validate_patch`` can isolate
  (no Python or TS/JS project: a CLAUDE.md known gap),
* a file whose change needs a person and a ``harness-change`` record (:data:`person_packs.HARNESS_PATHS`),
* a pack tonight's revalidate has reserved (``revalidate.reserved``): the loop starts beside the pipeline's tail
  (:mod:`auditor.night_start`), and revalidate re-checks that pack's merged fix through validate_patch.

What is left is in work order (:func:`auditor.work.work_order`, which the hand-off uses too): CRITICAL, then HIGH,
then the rest; within each, a merge's introduced findings first, then the most recently seen.

**Exclusive work first** (:func:`exclusive_first`, owner's rule, 2026-12-24): of its CRITICAL and of its HIGH packs, a
provider works those only it may do (:func:`exclusive`: CRITICAL, security, a repo that hasn't opted in, one an outside
model already failed) before those another provider's model could also take, so a night that ends early leaves shared
work. Another provider takes that only while its own model is down (below); else it waits for the next night. Below HIGH,
for each severity apart, ``pack_loop.shared_share_below_high_pct`` of the places go to shared packs, spread evenly (20:
four exclusive, one shared, repeating), so the comparisons' Claude arms still get work. The count starts anew each night,
and is of places in the queue: a pick the pre-flight skips has used its place. The packs only trade the places their
provider already had in the order, so no pack changes model and every other provider's packs keep their places: an
exclusive LOW pack never takes a MEDIUM pack's place. A forced run, a chosen sample and a compare lane keep their own order.

**Claude's money below HIGH** (``spend.pack_loop_below_high_night_usd``, owner's decision, 2026-12-24): HIGH packs take
nearly all of Claude's night budget, so the nightly run has a second one that only Claude's own MEDIUM and LOW packs may
use, each session under ``spend.pack_loop_below_high_session_usd``. Such a pack is paid from the night budget while that
has room, as before, and from the second one after that. HIGH and CRITICAL packs, packs handed over from another model
and CI sessions never use it, and nothing is taken off the night budget for it. It is spent inside the same run, so the
run lock, the deadline, the order, the per-severity cap (one count for both), the month's lane and the sessions at once
bind it as they do everything else. Such a session's line has ``below_high`` set.

**Pre-flight** (:mod:`auditor.pack_preflight`): just before a pick's session, a free check against the repo's
mirror that its finding can still hold on ``dev`` (its file or cited lines gone in a change since it was last seen,
with no merged PR naming it). A pick that fails is skipped without a session: its line in the run log has
``preflight`` set and costs nothing, it doesn't count toward ``limit`` or the misses, and the reason goes on the
pack as ``other`` feedback. The pack itself is untouched: only pack GC closes one. A pick whose worktree or branch an
earlier session left with work in it is skipped too (``worktree_left``, :func:`worktree_left`), without feedback:
``git worktree add`` would fail on it every night until a person clears it. A pick the hand-off refuses with a reason
(since the picks were read, another session claimed or closed it) keeps its line, with ``taken`` set, and counts toward
neither ``limit``, the per-severity caps nor the misses.

**Rule holds** (:mod:`auditor.rule_hold`, #639): a session that judges a scanner rule's finding a false positive
holds that rule's other packs in that repo at or below the judged pack's severity (never CRITICAL) for the rest of
the night (pre-flight ``rule_held``) and lists the pack on the rule's one ``rule_fix`` pack, which a person picks up.

**Model tiers** (:func:`route`): Opus for CRITICAL and for any security pack (a security class, autonomy's
irreversible areas, or a security word in the title). Every other pack is dealt by the hash-split comparisons of its
tier (``config/comparisons.yaml``, :mod:`auditor.comparisons`): today the outside models'
shares of HIGH, MEDIUM and LOW, and Opus 5.6's 20% of each, so agents can be compared on like work; what no comparison deals goes to the tier's model
(:data:`TIER_MODEL`: Opus for HIGH, Sonnet for MEDIUM, Haiku for LOW). Each
session signs as its own model's agent, so autonomy measures each model separately, and a PR's CI fixes run on the
model that opened it. ``--model`` overrides, and ``--assign <model>=<pack id>`` works the packs it names, each on its
model, side by side (:func:`run`'s *assign*).

**Outside models** (an arm whose model is xAI's or Google's, :func:`arm_hold`): held for the next comparison (and so
for Claude) in a repo that hasn't set ``allow_outside_models``, when the provider's key or night budget is missing,
the fix loop has no endpoint for it, or a fix-loop session already had the pack. A LOW pack gets one more
(:func:`outside_spent`): a second outside model may try it once, where the deal gives it one. An outside model has no Claude
Code: its session is the fix loop (:mod:`auditor.fix_loop`), a chat with file tools and no shell, in which the loop
itself validates, commits and opens the PR. It signs as ``fix-loop:<model>``, an agent that starts at autonomy's
``default`` like any other. Each provider has its own night budget (``spend.pack_loop_night_usd``) and its own count
of sessions that ended without a decision, so one provider running out, or failing, ends its night and nobody
else's. A pick a comparison dealt that the run passes over (its provider's budget, its per-severity cap, the run
stopping first) is written to ``pack_loop/skips-<date>.jsonl`` with why, so a comparison's report shows an uneven
split instead of hiding it.

**A model that is down** (:mod:`auditor.model_outage`) hands its packs to the others (owner's rule, 2026-12-22). Down is:

- its provider's credit is spent or its key refused, on the first refusal that plainly says so; or
- three sessions in a row, of the provider or of one of its models, ended on its server errors (5xx).

Only an explicit reply counts. Sessions that got no HTTP answer end the provider's night after three, like any misses, and
its packs wait, because our own network failing looks the same. **The lost case:** a provider that is really unreachable
(no connection, only timeouts) hands nothing over that night, and Claude Code gives no status for any error of that kind.

Nothing else hands anything over: with every provider up, the run is the same whatever the size of the backlog. Our own
night, month and per-severity limits, a suspension, a provider this run has no budget for, a rate limit (three in a row end
the provider's night, like any three misses), a refusal of one request (403), a model name the provider doesn't know (404,
logged as a config error), a monthly spending cap the owner set at the provider (which ends its night on the first refusal,
as asking again can't help) and misses for any other reason leave the packs waiting for their model.

:func:`next_model` picks who takes a pack: a hash of its id between the models of its tier (:func:`comparisons.tier_mix`)
by their relative shares, leaving out those that are down or may not have it. The taker passes every check it would for a
pack of its own (the repo's opt-in, :func:`outside_spent`, its night and month budget, its per-severity cap or the
room below), else the next one is asked, each once. With nobody left the pack waits. Every model does its own packs first:
handed-over HIGH packs come after the run's own CRITICAL and HIGH ones and all its security packs, the rest after all.

While a provider or model is down, each provider still running has **room**: up to
``pack_loop.hand_over_packs_per_severity`` packs of each severity past its cap, all of them handed over. Two that are down
open it once. The night and month budgets still bind. ``Report.room`` says when it was opened and why (``LATEST.json``,
:func:`render`, the run's line in ``skips-<date>.jsonl``), and a session that used it has ``handed.room``.

What never moves (:func:`may_move`): CRITICAL and security packs (Opus's), a fixed sample's, a forced run's, one with any
recorded attempt, and one the Claude **plan** would pay for (a taker's session costs money). A session that met a refusal
keeps its pack, unless that was a credit or key refusal before anything was done (:func:`untouched`). So at most one
session does work on a pack a night. Claude takes no handed-over pack while one of the run's own security packs waits for
a file another session holds. With billing in a trial, a refusal of Claude's API stops its API-billed packs only. A handed-over session belongs to no comparison: its line has ``handed`` (the first
model, its comparison, the reason, who else could have had it) in place of ``comparison``, and a later session of the
first model on that pack isn't counted either. The session that ended a night says so (``ended_night``), and the watchdog
alerts on it. An explicit refusal that lands after the night ended on silence is taken as the reason. A PR's CI fixes and reviews stay with the model that opened it, whoever is down.

**Mirror sync** (:class:`MirrorSync`): before a repo's first session of the run (a pick's, or a PR's in the CI pass),
its mirror's ``origin/*`` refs and tags are fetched from the forge (``conductor.mirrors.fetch_repo``; its work tree and
local branches are left alone), once per repo per run, before the pre-flight reads ``origin/dev``. A repo whose fetch
fails runs no pack session this run; its picks are logged as skipped with why (``preflight``,
``mirror_sync: <cause>: ...``), at no cost. A PR's CI fix still runs: it works from the PR branch in the working
checkout, never the mirror. The cause is classified from git's output (``conductor.mirrors.fetch_failure_cause``:
a left lock file, credentials, the network, no such repo), and only the cause and what to do about it leave the
server log: the run's ``mirror_sync`` summary (``LATEST.json``, :func:`render`), the night page, and a ``notice`` to
the status webhooks (:func:`notify_mirror_sync`). The night conductor's one-liner can't carry it: its wrap-up comes
before the loop's fetches.

Each pick runs in a fresh worktree of the repo's checkout, cut from ``origin/dev``, with the instructions the
session fetches from ``GET /audit/work/handoff?loop=1`` (the route the work page copies, in the variant whose last
step stops at the open PR instead of watching CI), with a 1-hour prompt cache (:func:`session_env`), under
``--max-budget-usd`` and at a fixed effort (:data:`EFFORT`). A session authenticates as its own agent, with a work-scoped token
(``AI_AUDIT_AGENT_TOKEN``, :func:`session_settings`); the host jobs' ``AI_AUDIT_JOB_TOKEN`` (#310, else the shared
``AI_AUDIT_API_TOKEN``) is the loop's own, for the hand-off and claim releases, and never reaches a session (#270). The loop stops at ``limit`` packs (the nightly
run has no total: each model provider works at most its ``pack_loop.night_packs_per_severity`` packs of each
severity instead), the
night's ``budget_usd`` (it never starts a session whose cap would overrun it), the ``deadline``, or :data:`MAX_CONSECUTIVE_MISSES` sessions in a row that ended
without a decision (an error, the session's cap, no RESULT line): that is the environment failing, where a pack
the agent judged wrong or blocked is a result. A session that leaves its pack claimed without a PR has the claim
released, and a worktree it left with no commits is removed. A run killed mid-session (a host restart) leaves both:
the next run cleans them up first (:func:`recover`).

A session ends when its PR is open: it doesn't watch CI. The loop's **CI pass** (:func:`ci_pass`) does, at the start
of a run and at its end (waiting up to ``ci_wait_s`` for checks still running, which costs nothing): green is done,
pending waits for the next pass, and red or conflicting starts one fix session on the PR's branch, with the failure
log. A PR whose only red check is the house rules' ``pre-merge review`` status, once its other checks are done,
gets a review session instead (:data:`REVIEW`, or :func:`fix_loop.run_review` for an outside model; at most :data:`MAX_REVIEWS`). Every session runs as the PR's author
(:mod:`auditor.unblock`; interactively, any agent may take a review), under the PR's lease; a PR no unattended harness can take as its author
waits for that agent to take it interactively. The run's ``deadline`` holds for these sessions too: a PR it leaves
without one is untouched, for the next pass or the hourly bots (:mod:`auditor.pr_scanner`). A red PR whose red checks
all fail on ``dev`` too gets no session: it is parked until ``dev`` passes them (:mod:`auditor.dev_blocked`). After
:data:`MAX_CI_FIXES` fix attempts, or one that says it can't, the PR is labelled ``needs-human`` with a
comment, as the house rules say. The PRs it follows are kept in ``pack_loop/prs.json``.

Tests and ``validate_patch`` run only when a rule in :data:`TEST_RULES` calls for them. Each session's transcript is
read after it ends (:func:`session_metrics`): its test runs, full-suite runs, ``validate_patch`` calls and CI watches,
with minutes, go on its line, and a breach of the rules is listed there (``breaches``), so it shows in the report.

Every pick appends one line to ``pack_loop/<date>.jsonl`` in the output dir: the pack, the session's cost, turns
and duration, what it ran, the pack's status after, and the PR, with the session token's sha256 prefix and its token
use (:func:`session_tokens`), so the action record (:mod:`auditor.action_record`) can join the session to its
requests and price it. The line also names the prompt version, this code's commit, the models that answered and the
kept conversation (:mod:`auditor.session_archive`), so a session can be replayed. Each CI fix session appends one line to ``pack_loop/ci-<date>.jsonl``. Nothing here resolves a
pack: only ``validate_patch`` does.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import threading
import time
import urllib.error
import urllib.parse
from bisect import insort
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar, copy_context
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from functools import cache, partial
from pathlib import Path
from typing import Any, NamedTuple

import yaml
from argus_cortex.fs import safe_name
from argus_cortex.timestamps import utc_now_iso

from auditor import (
    action_log,
    agent_box,
    agent_tokens,
    blast_radius,
    check_runs,
    comparisons,
    dev_blocked,
    effort_trial,
    dev_moved,
    error_signatures,
    followup_heads,
    http_credential,
    http_open,
    job_models,
    limits,
    local_models,
    model_outage,
    pack_feedback,
    pack_preflight,
    pr_labels,
    pr_lease,
    pr_progress,
    pr_read,
    pre_escalation,
    pre_merge_review,
    providers,
    review_findings,
    risk,
    rule_hold,
    session_archive,
    suspension,
    task_routing,
    untrusted,
    waiting_pr,
    work,
    yamlio,
)
from auditor import proc as procs
from auditor.autonomy import UNCLASSIFIED
from auditor.fsutil import atomic_write_text
from auditor.git_ops import redact_secrets
from auditor.model_registry import REGISTRY
from auditor.person_packs import HARNESS_PATHS, person_only
from auditor.providers import (
    BY_ID,
    OUTSIDE_TOOL,
    is_free_variant,
    is_outside,
    key_var,
    outside_key_vars,
    provider_of,
    runs_in_fix_loop,
)
from auditor.textio import LENIENT_TEXT, read_text_lenient
from auditor.trailers import (  # pack_loop.agent_for and session_agent are what callers use
    CLAUDE_CODE_TOOL,
    agent_for,
    harness_for,
    parse_agent,
    session_agent,
)
from auditor.validate_client import request_timeout_s

logger = logging.getLogger(__name__)

# The tiers' models, from config/models.yaml (pack_loop_tiers). MODEL is the most capable: CRITICAL, security packs, and
# a HIGH pack no comparison deals
MODEL = REGISTRY.pack_loop_tiers["HIGH"]
SONNET = REGISTRY.pack_loop_tiers["MEDIUM"]
HAIKU = REGISTRY.pack_loop_tiers["LOW"]
AGENT = session_agent(MODEL)
# What a run line or a PR with no model recorded ran on: every session before the tiers (2026-12-06) was this one.
# It stays when MODEL moves on, so a new model is never credited the old one's sessions or handed its PRs.
UNRECORDED_MODEL = "claude-opus-5-5"
# Billing trial (2026-12): a session bills the API key from .env ("api") or the Claude Code login's plan ("plan",
# the key dropped from its env). "trial" splits packs 50/50 by BILLING_TRIAL_SALT until BILLING_UNTIL_VAR's date,
# then falls back to "api". Only API sessions are money, so only they go in the ledger.
BILLING_VAR = "AI_AUDIT_PACK_LOOP_BILLING"
BILLING_UNTIL_VAR = "AI_AUDIT_PACK_LOOP_BILLING_TRIAL_UNTIL"
BILLING_TRIAL_SALT = "billing-1"
PLAN_NEEDS_HOST = ("plan billing can't run in the agent box, and with the box on no Claude session runs on the host: "
                   f"set {BILLING_VAR}=api, or turn the box off ({agent_box.ENV_VAR}=0)")
API_KEY_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
# A session never gets the people-and-CLI secrets, only its own agent token (#270); one list for every surface.
SHARED_SECRET_VARS = agent_tokens.SHARED_SECRET_VARS
# A plan session refused for usage: every later plan session that night would be refused too.
USAGE_LIMIT = re.compile(r"(?i)usage limit|rate.?limit|limit reached|hit your limit|out of (extra )?usage")
# Claude Code's words for an API account with no credit: the API answers that with 400, not 402.
NO_CREDIT = re.compile(r"(?i)credit balance is too low")
API_BILLED = "anthropic-api"  # in a billing trial: Claude's API-billed sessions, which its plan's don't end with
ANTHROPIC = "anthropic"  # the provider of every Claude Code session (auditor/providers.py)
LANE = "pack_loop"  # the spend-ledger lane every session is recorded in, so `ai-audit budget` and its cap see it
# The lane a session's spend is recorded in: LANE, except inside :func:`in_lane` (the PR scanner's, auditor/pr_scanner.py)
_LANE: ContextVar[str] = ContextVar("pack_loop_lane", default=LANE)


def current_lane() -> str:
    """The lane a session started now is recorded in (:func:`in_lane`)."""
    return _LANE.get()


@contextmanager
def in_lane(lane: str) -> Iterator[None]:
    """Record every session started in the block in the ledger's *lane* instead of :data:`LANE`."""
    token = _LANE.set(lane)
    try:
        yield
    finally:
        _LANE.reset(token)

# Security packs go to the most capable model whatever their severity: these classes, autonomy's sensitive
# areas (auth, secrets, migrations, payments, data deletion) and, for the many unclassified packs, a security word in
# the title. One definition with trust ranks (auditor/risk.py).
SECURITY_CLASSES = risk.SECURITY_CLASSES
SECURITY_TITLE = risk.SECURITY_TITLE
# The tiers as data, read by route() and shown on the trust policy page (auditor/trust_policy.py). Order: Opus
# severities first, then any security pack to Opus, then the tier's comparisons (config/comparisons.yaml), then the
# tier's model; anything else goes to Opus. The severities are the risk tiers trust ranks are earned in
# (auditor/risk.py), so the two can't drift: Opus always takes risk's HIGH tier less what a HIGH comparison may deal
# (comparisons.TIER_SEVERITIES), which leaves CRITICAL.
OPUS_SEVERITIES = tuple(s for s in risk.SEVERITIES["HIGH"] if s not in comparisons.TIER_SEVERITIES["HIGH"])
SONNET_SEVERITIES = risk.SEVERITIES["MEDIUM"]
LOW_SEVERITIES = risk.SEVERITIES["LOW"]
URGENT = risk.SEVERITIES["HIGH"]  # CRITICAL and HIGH: worked before anything else
# A pack of these that one outside model failed may go to one other (:func:`outside_spent`). On 2026-12-27, 31 of 39
# such LOW packs resolved on a second cheap model, started afresh, for $0.51. Nothing is known of MEDIUM yet.
OUTSIDE_RETRY_SEVERITIES = LOW_SEVERITIES
BELOW_HIGH = ("MEDIUM", "LOW")  # what spend.pack_loop_below_high_night_usd may pay for
# What a pack of a split tier goes to when no comparison deals it an arm.
TIER_MODEL = {"HIGH": MODEL, "MEDIUM": SONNET, "LOW": HAIKU}
_TIER_RANK = {"LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}
# The least an outside session's dollar cap may be: under it the cap wouldn't cover a few turns (a turn's worst
# case is a full reply), so what a provider has left below it is left unspent tonight.
OUTSIDE_MIN_SESSION_USD = 0.25
# The least a Claude CI fix session's cap may be (#637). New pack sessions stop once the next one's whole cap won't
# fit, which leaves up to a cap unspent; a fix session takes what is left instead, so the night's red PRs aren't left
# for the next one. Sessions averaged $0.42 and the dearest resolve $0.79 (2026-12-08/09).
CLAUDE_MIN_FIX_USD = 1.00
# Every Claude session's reasoning effort, passed explicitly so a person's own settings (effortLevel in
# ~/.claude/settings.json) can't change what the model comparisons measure or cost. medium is what every session on
# record ran at (2026-12-05 to 12-09 transcripts).
EFFORT = "medium"
EFFORT_VAR = "CLAUDE_CODE_EFFORT_LEVEL"
STALE_DAYS = 7
MAX_FAILED_ATTEMPTS = 2
REFUSED_WHY = "feedback says "  # how select's reason for a pack agents refused opens
MAX_CONSECUTIVE_MISSES = 3
CLAIMED = ("claimed", "in_progress")
FREE = ("open", "unverified")  # nobody holds it: a session may claim it
PROJECT_MARKERS = ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "package.json")
REPORT_DIR = pr_lease.REPORT_DIR
PRS_NAME = "prs.json"
MAX_CI_FIXES = 3
# A PR whose only red check is the house rules' `pre-merge review` status (auditor/pre_merge_review.py) needs a review,
# not a fix: the CI pass hands it to a separate session of the author's own model, which didn't write it. A session
# that pushes review fixes leaves the marker to a second review, as house rules §2 says.
MAX_REVIEWS = 2
MAX_CONFLICTS = 3  # apart from the CI fixes: a busy dev can conflict with a PR several times, through no fault of its own
USE_TASK_ROUTING_ENV = "AI_AUDIT_USE_TASK_ROUTING"
ROUTING_MODE_ENV = "AI_AUDIT_ROUTING_MODE"
STANDBY_HISTORY_NAME = "routing_standby_outcomes.jsonl"
_DAILY_LOG_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.jsonl$")

# blocked state → the PR's attempt counter in prs.json
COUNTERS = {"red": "fixes", "conflict": "conflicts", "test_missing": "fixes", "review": "reviews"}
MAX_VALIDATES = 3
CI_WAIT_S = 900
BRANCH_PREFIX = "fix/pack-loop-"
CACHE_TTL_VAR, CACHE_TTL = agent_box.CACHE_TTL_VAR, "1h"

TEST_RULES = """Tests: run one only when a rule here calls for it, and only that one.
1. Repro: a test you add or change to show the bug. Run that test alone once before the fix (it must fail) and once
   after (it must pass).
2. After the fix: the test file(s) of the module you changed, once. If one fails, fix it and re-run that file only.
Never run the whole suite or a directory of tests: validate_patch runs the full suite, isolated. Never re-run a test
with nothing changed since its last run. A pack you judge wrong or blocked needs no test unless a test is your evidence.

validate_patch: once for each fix you believe complete (rules 1 and 2 pass), at most {max_validates} times.
- Name your repro test in "pack_tests", a map from the pack id to its tests: {{"{pack_id}": ["tests/test_x.py::test_y"]}},
  say in "way_in" ({{"{pack_id}": "..."}}) where the failing input comes from and which code lets it through, and say
  "agent" on the first call.
- Save the whole response to a file and read it from there:
  curl -s --max-time {validate_max_time} -o /tmp/vp-{pack_id}.json ... (Bash timeout 600000). Read passed, the pack's
  status, reason and failures. Never send it again to see its output. If the call times out on your side or moves to
  the background, the run is still going: wait for the file, don't resend. If it says the tests timed out, or that
  the timeout circuit refuses the commit, don't validate again: that is the environment, not your fix.
- 429: sleep for the seconds its Retry-After header gives (add -D to save the headers), then resend; never sooner. A fail: read why, fix, and only then validate again.
The loop records every test and validate_patch command you run."""

PREAMBLE = """You are running unattended in the nightly pack loop of the ai-code-auditor. Nobody will answer a question:
decide, act, and finish.

- Your working directory is a fresh git worktree of {repo}, on branch {branch}, cut from origin/dev. Work only here;
  don't create another worktree or switch branch.
- Work exactly one pack, {pack_id}, by the instructions below. Say who you are as "{agent}".
- If you can't resolve it (wrong, blocked, too big), record pack feedback with the reason, set the pack back to
  "open" with a note, and stop. Don't commit a partial fix. If its fix lives in another repo and you moved the pack
  there, the move closed it: leave its status as it is, and stop with RESULT: blocked. If what to do is a person's
  choice (a breaking change, a version bump, a design question), the category is needs_human, and the message has the
  question, the options and what each costs. Never send "decided": that is a person's answer.
- If validate_patch resolves it: commit (TZ=UTC, with the pr-summary trailers), push, open the PR into dev ready
  for review (a draft only if it touches auth, secrets, migrations, data deletion or another sensitive area), and
  stop. If it leaves the pack unverified (the fix passes, the evidence is missing) and you can't add the evidence:
  the same, but open it as a draft whose body says what evidence it waits for.
- Don't watch CI or wait for it: the loop checks every PR it opened later and sends a session to fix it if it's
  red.
- End with one line: RESULT: resolved|unverified|gave_up|blocked, then the PR URL if there is one.

""" + TEST_RULES + "\n\n"

COASSIGN_PREAMBLE = """You are running unattended in the nightly pack loop of the ai-code-auditor. Nobody will answer a question:
decide, act, and finish.

- Your working directory is a fresh git worktree of {repo}, on branch {branch}, cut from origin/dev. Work only here;
  don't create another worktree or switch branch.
- Work this co-assigned bundle of coupled packs ({pack_ids}) on this single branch, by the instructions below. Say who
  you are as "{agent}".
- Validate all packs you fixed together in one validate_patch call with "pack_ids": [{pack_ids_json}], naming each
  pack's repro test in "pack_tests".
- Unproven-pack quarantine: include in pr-summary (?packs=...) and commit Pack: trailers ONLY the pack ids that
  validate_patch resolved with evidence on your final diff. For any co-assigned pack that is wrong, blocked, or could
  not be proven, revert any edit specific to it, record pack feedback with the reason, set that pack back to "open"
  (or "wontfix" if wrong), re-validate the remaining diff if it changed, and open the PR carrying ONLY the resolved
  packs. If NONE of the packs can be resolved, release them all and stop without a PR.
- If what to do about a pack is a person's choice (a breaking change, a version bump, a design question), its feedback
  category is needs_human, and the message has the question, the options and what each costs. Never send "decided":
  that is a person's answer.
- Don't watch CI or wait for it: the loop checks every PR it opened later and sends a session to fix it if it's
  red.
- End with one line: RESULT: resolved|unverified|gave_up|blocked, then the PR URL if there is one.

""" + TEST_RULES + "\n\n"

_SOLO_COASSIGN_KINDS = frozenset({"class_guard", "extraction", "module_cycle", "private_import", "readiness", "verification"})

CI_FIX = """You are running unattended in the CI pass of the ai-code-auditor's pack loop. Nobody will answer a question:
decide, act, and finish.

Your working directory is a git worktree of {repo} on branch {branch}: the branch of {pr_url} (pack {pack_id}). Work
only here. This is fix session {attempt} of at most {max_fixes} for this PR. The problem: {problem}

- Red CI: read the failure below. If you need more, `gh api repos/<owner>/<repo>/actions/jobs/<job>/logs | tail -200`
  (both are in the check's URL; `gh run view --log-failed` prints nothing for many runs), never the whole log
  uncapped (grep it for a name first if the tail misses it). If it looks unrelated or intermittent, rerun it once
  (`gh run rerun <run> --failed`) and stop. If its cause is outside this PR (the same check fails on dev or on PRs
  that share nothing with this one, or a dependency's new release broke it), change nothing and end with
  blocked_by_dev, the check and the cause: the loop merges dev in once dev passes that check. If it's real, fix it on
  this branch, commit (TZ=UTC), push.
- Conflict with dev: `git fetch origin && git merge origin/dev` (never rebase, never merge main), resolve it keeping
  both sides' intent, commit, push.
- Never make CI pass by skipping, xfailing or deleting a test, loosening a guard or lint rule, editing a guard seed,
  or --no-verify. If that's the only way, don't push.
- Don't watch CI: the loop checks it again.
- End with one line: RESULT: pushed|rerun|blocked_by_dev|cant_fix, then why in one sentence.

Tests: run only the failing test(s) the log names, once after your fix, and the tests of a file you resolved in a
merge. Never the whole suite or a directory of tests: CI runs it. Never re-run a test with nothing changed.

""" + untrusted.NOTE + """

{detail}
"""

_SAFE_PR_URL = re.compile(r"\Ahttps://[A-Za-z0-9._/-]+\Z")

TEST_MISSING_FIX = """You are running unattended in the evidence-test pass of the ai-code-auditor's pack loop. Nobody
will answer a question: decide, act, and finish.

Your working directory is a git worktree of {repo} on branch {branch}: the branch of {pr_url} (pack {pack_id}). Work
only here, strictly in-family as the PR's author model. This is fix session {attempt} of at most {max_fixes} for this
PR. The problem: this PR is labelled `test-missing` — its tests pass, but no regression test fails on `origin/dev`
and passes on this PR branch to prove the pack resolves.

1. Inspect the PR's diff against `origin/dev` (`git fetch origin dev && git diff origin/dev...HEAD`) and the pack's
   brief (`GET $AI_AUDIT_PUBLIC_BASE_URL/audit/packs/{brief_pack}/brief` if needed) to see the exact defect fixed.
2. Write or strengthen a focused regression test on this branch that fails on `origin/dev` (without this PR's
   production fix) and passes on this PR branch (with the fix). Run only that test file once to verify it passes.
3. Validate the full PR diff against `origin/dev` by calling `POST $AI_AUDIT_PUBLIC_BASE_URL/audit/validate_patch`
   using your own agent token (`-H @<(printf 'X-API-Token: %s' "$AI_AUDIT_AGENT_TOKEN")`), with `"repo": {repo_json}`,
   `"patch"` set to `git diff origin/dev...HEAD`, `"pack_id": {pack_json}` (or `"pack_ids"` for every `Pack:` trailer
   in the PR commits), and `"pack_tests"` naming your new regression test, saving the output to a temp file created
   with `OUT=$(mktemp)` (`-o "$OUT"` and `--max-time {validate_max_time}`), then read `"$OUT"` and remove it when done.
   Confirm `passed` is true and the pack resolves with `repro` evidence.
4. Commit (TZ=UTC) and push to this PR's own head branch {branch_quoted} (`git push origin {push_ref}`). NEVER open a
   second PR, and NEVER force-push or rebase.
- Never make tests pass by skipping, xfailing or deleting a test, loosening a guard or lint rule, editing a guard
  seed, or `--no-verify`.
- Don't watch CI: the loop checks it again.
- End with one line: RESULT: pushed|cant_fix, then why in one sentence.

""" + untrusted.NOTE + "\n"


def test_missing_prompt(*, repo: str, branch: str, pr_url: str, pack_id: str, attempt: int, max_fixes: int) -> str:
    """Build the focused in-family prompt for a ``test_missing`` PR fix session with validated, shell-safe values."""
    safe_repo = safe_name(repo, label="repo")
    safe_pack_id = safe_name(pack_id, label="pack id")
    safe_branch = plain_branch(branch)
    if not _SAFE_PR_URL.match(pr_url):
        raise ValueError(f"not a safe PR URL: {pr_url[:80]!r}")
    return TEST_MISSING_FIX.format(
        repo=safe_repo,
        branch=safe_branch,
        branch_quoted=shlex.quote(safe_branch),
        push_ref=shlex.quote(f"HEAD:{safe_branch}"),
        pr_url=pr_url,
        pack_id=safe_pack_id,
        brief_pack=urllib.parse.quote(safe_pack_id, safe=""),
        repo_json=json.dumps(safe_repo),
        pack_json=json.dumps(safe_pack_id),
        attempt=int(attempt),
        max_fixes=int(max_fixes),
        validate_max_time=request_timeout_s(),
    )

REVIEW = """You are running unattended in the review pass of the ai-code-auditor's pack loop. Nobody will answer a question:
decide, act, and finish.

Your working directory is a git worktree of {repo} on branch {branch}: the branch of {pr_url} (pack {pack_id}). Work
only here. Another session of your model wrote this PR and you are its reviewer: you didn't write it in this session,
so don't take its description's word for what it does. Its only red check is the `pre-merge review` status: the house rules require a review of its
head before it merges (it touches a sensitive path, the merge policy or the workflows). This is review session
{attempt} of at most {max_reviews} for this PR.

1. `git fetch origin`, then run the code-review skill on this PR, at high with --fix, naming the PR as its target
   (`""" + pre_merge_review.review_command("{pr_url}") + """`, through the Skill tool), so it
   reviews the PR's diff against its base (dev), not against whatever origin/HEAD names.
2. Before fixing, re-check each finding's severity against the code: the review over-grades. Fix what stays MEDIUM
   or above on this branch; leave LOWs to the nightly scan. """ + pre_merge_review.NIT_RULE + """
   Run only the tests of the files you changed, once. Commit (TZ=UTC) and push.
3. Record the marker only for a head you examined and did not write. If you pushed fix commits, do not record
   the marker on that new head: those commits have not been reviewed. Say so in the result and stop; a second
   reviewer records the marker. If you changed nothing, record it on the head you reviewed, from this worktree (its
   own HEAD, never the PR's latest: a commit pushed since you started is one you haven't reviewed):
   gh pr comment {pr_url} --body "<!-- pre-merge-review head=$(git rev-parse HEAD) level=high -->
   Pre-merge review: <n> findings; left for the nightly scan: <n> LOW; not real: <n>."
   """ + pre_merge_review.CAP_RULE + """
   The PR is public: name each finding in a few words, with no exploit detail.
- If a MEDIUM+ finding can't be fixed safely here, don't record the review: end with cant_fix and the finding.
- Never make anything pass by skipping, xfailing or deleting a test, loosening a guard or lint rule, editing a guard
  seed, or --no-verify. Don't watch CI: the loop checks it again.
- Before the last line, one line with every finding as JSON, for the loop's own record (it stays on the audit host,
  never on the PR): FINDINGS: [{{"file": "<path>", "lines": "<12 or 12-30>", "severity": "<LOW|MEDIUM|HIGH|CRITICAL,
  after your re-check>", "status": "<fixed|open|not_real>", "what": "<the bug in a few words>"}}] (FINDINGS: [] when
  there are none), all on that one line.
- End with one line: RESULT: reviewed|cant_fix, then the counts or the reason in one sentence.

""" + untrusted.NOTE



@dataclass
class Pick:
    id: str
    repo: str
    severity: str
    score: float
    status: str
    checkout: str
    stale_claim: bool = False
    title: str = ""
    finding_class: str = ""
    file_path: str = ""
    kind: str = ""
    # fix-loop sessions that already had the pack and left it unresolved: their failed validate_patch runs, or the
    # paid sessions that ended without one (a cap, a silent model, a provider error, a give_up)
    outside_failed: int = 0
    outside_agents: tuple[str, ...] = ()  # whose they were, each agent once (outside_spent)
    # attempts of anyone on the pack: the ones it records and the loop's sessions, paid or not. Never handed over then
    worked: int = 0
    was_handed: bool = False  # another model had a session on it while its own was down (Outcome.handed)
    # a lower model failed it, so it was raised to HIGH (auditor/pre_escalation.py): each model then gets one try
    raised: bool = False
    tried_since: tuple[str, ...] = ()  # the agents that had theirs, and left it unresolved
    line: int = 0


@dataclass(frozen=True)
class Route:
    """The model a pick goes to, its tier, and why; the comparison that dealt it, if one did."""
    model: str
    tier: str  # opus | sonnet | haiku | compare | forced | handed
    why: str
    comparison: str = ""
    deal: dict[str, Any] = field(default_factory=dict, compare=False)  # what decided it, for the run log (#1139)
    # set when *model* has the pack from one that is down: {"from", "comparison", "code", "reason", "why", "among"}, and
    # "room": True when it is one past the taker's own per-severity cap's packs (hand_over_packs_per_severity)
    handed: dict[str, Any] = field(default_factory=dict, compare=False)


def arm_hold(model: str, pick: Pick, *, runtime: bool = True) -> str:
    """Why *pick* may not go to the comparison arm on *model*, or "": :func:`arm_hold_code`'s reason."""
    return arm_hold_code(model, pick, runtime=runtime)[1]


# arm_hold_code's codes, for a run log's per-arm holds (#1139): which are fixed by config (endpoint, opt_in, budget;
# "stopped" comes from the comparison itself) and which only the running loop knows (failed, key)
HOLD_CODES = ("failed", "endpoint", "opt_in", "public", "key", "budget")


def had_its_try(model: str, pick: Pick) -> bool:
    """Whether *model* already had its one try at *pick* since a lower model's failure raised it to HIGH, in any harness
    (an interactive agent's try is its model's too)."""
    return pick.raised and any(pre_escalation.same_agent_or_model(model, agent) for agent in pick.tried_since)


def outside_spent(model: str, pick: Pick) -> str:
    """Why the outside *model* may not have *pick* after the fix-loop sessions it already had, or "". One is all a pack
    gets, but a pack of :data:`OUTSIDE_RETRY_SEVERITIES` may go to one other model, never to the one that failed it. One
    whose failing agent isn't known gets no second. A raised pack (:attr:`Pick.raised`) allows each model one."""
    if pick.raised:
        return "this model already had its try" if had_its_try(model, pick) else ""
    if not pick.outside_failed:
        return ""
    if pick.severity not in OUTSIDE_RETRY_SEVERITIES or not pick.outside_agents:
        return "a fix-loop session already failed to resolve it"
    if agent_for(model, OUTSIDE_TOOL) in pick.outside_agents:
        return "this model already failed to resolve it"
    return "two outside models already failed to resolve it" if len(pick.outside_agents) > 1 else ""


def arm_hold_code(model: str, pick: Pick, *, runtime: bool = True) -> tuple[str, str]:
    """Why *pick* may not go to the comparison arm on *model*, as a :data:`HOLD_CODES` code and the words, or
    ("", ""): an outside model's session needs the repo's opt-in (``auditor/model_scope.py``; a public repo for
    a provider in ``model_scope.PUBLIC_ONLY``), the provider's key and night budget and a fix-loop endpoint, and a
    pack has only so many (:func:`outside_spent`), whether they ended on failed validations or without one. A held pick
    goes on to the next comparison of its tier, then the tier's model. A Claude arm is never held. *runtime* False
    leaves out what only the running loop knows (the key in its env, a session already had): the comparison report
    deals by the config alone."""
    if provider_of(model) == providers.LOCAL:
        if not comparisons.sampled_for(pick.id, model):
            return "budget", "a local model works only packs a person names (--model, --assign, a comparison's fixed sample)"
        return ("failed", why) if runtime and (why := outside_spent(model, pick)) else ("", "")
    if not is_outside(model):
        return "", ""
    from auditor import fix_loop, model_scope
    from auditor.providers import key_set

    provider = provider_of(model)
    if runtime and (why := outside_spent(model, pick)):
        return "failed", why
    if provider not in fix_loop.ENDPOINTS:
        return "endpoint", f"the fix loop has no endpoint for {provider}"
    if is_free_variant(model):
        return "opt_in", f"{model} is a :free variant (public model-taste only, never pack-loop)"
    if not model_scope.opted_in(pick.repo):
        return "opt_in", f"{pick.repo} hasn't set allow_outside_models"
    if provider in model_scope.PUBLIC_ONLY and not model_scope.public(pick.repo):
        return "public", f"{model} sees public repos only, and {pick.repo} is not public on GitHub"
    if runtime and not key_set(provider):
        return "key", f"{key_var(provider)} isn't set"
    if not limits.pack_loop_night_usd().get(provider):
        return "budget", f"no night budget for {provider}"
    return "", ""


def security_reason(pick: Pick, *, cfg: Any = None) -> str:
    """Why *pick* counts as a security pack, or "": autonomy's sensitive rule (``autonomy.sensitive_reason``: a
    security class, a sensitive path or class, a data-deletion title, a security word in the title). *cfg*:
    autonomy's config, when the caller read it once for many packs (``action_record``); else it is read here."""
    if pick.finding_class in SECURITY_CLASSES:
        return f"class {pick.finding_class}"
    try:
        from auditor import autonomy

        return autonomy.sensitive_reason(cfg or autonomy.load_config(), [pick.finding_class],
                                         [pick.file_path] if pick.file_path else [], pick.title,
                                         pack_titles=[pick.title])
    except (OSError, ValueError) as exc:  # a bad autonomy config: treat the pack as security, the safe side
        return f"autonomy config unreadable ({exc})"[:200]


def security_cfg() -> Any:
    """autonomy's config, for :func:`security_reason` over many packs; None when it can't be read (each pack then reads it,
    and counts as security)."""
    from auditor import autonomy

    try:
        return autonomy.load_config()
    except (OSError, ValueError):
        return None


def tier_label(tier: str) -> str:
    """What a route to *tier*'s own model is called: the model's short name, else the tier's."""
    return {MODEL: "opus", SONNET: "sonnet", HAIKU: "haiku"}.get(TIER_MODEL[tier], tier.lower())


def use_task_routing() -> bool:
    """Whether ``pack_loop.route`` delegates to :mod:`auditor.task_routing` instead of ``comparisons.yaml``."""
    mode = os.getenv(ROUTING_MODE_ENV, "").strip().lower()
    if mode == "comparisons":
        return False
    if mode in ("task_routing", "routing", "task_policy"):
        return True
    return os.getenv(USE_TASK_ROUTING_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def routing_config() -> task_routing.RoutingConfig:
    """``config/routing.yaml`` as :func:`route` reads it."""
    return _load_task_routing_config()


def running_comparisons(comps: list[comparisons.Comparison] | None = None) -> list[comparisons.Comparison]:
    """The comparisons :func:`route` deals from now, of *comps* (default: the config's). All of them, or with
    :func:`use_task_routing` only the fixed samples ``config/routing.yaml`` has as trials: it deals every other pack."""
    comps = comparisons.load() if comps is None else comps
    if not use_task_routing():
        return comps
    trials = {t.name.split("@", 1)[0] for t in routing_config().trials}
    return [c for c in comps if c.sample and c.name in trials]


def _normalize_cell_standby(cell_raw: Mapping[str, Any]) -> dict[str, Any]:
    cell_out = dict(cell_raw)
    standby_raw = cell_raw.get("standby")
    if isinstance(standby_raw, list):
        norm_standby: list[Any] = []
        for arm in standby_raw:
            if isinstance(arm, Mapping) and "share_pct" in arm and "weight" not in arm:
                arm_out = {k: v for k, v in arm.items() if k != "share_pct"}
                arm_out["weight"] = arm["share_pct"]
                norm_standby.append(arm_out)
            else:
                norm_standby.append(arm)
        cell_out["standby"] = norm_standby
    return cell_out


def _normalize_routing_raw(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Adapt ``config/routing.yaml`` shorthand (``standby[*].share_pct`` and trials omitting ``task_type``) into
    the strict :func:`task_routing.parse_routing_config` schema without weakening any validation checks."""
    out: dict[str, Any] = dict(raw)
    tasks_raw = raw.get("tasks")
    if isinstance(tasks_raw, Mapping):
        tasks_out: dict[str, Any] = {}
        for ttype, tiers_raw in tasks_raw.items():
            if not isinstance(tiers_raw, Mapping):
                tasks_out[ttype] = tiers_raw
                continue
            tiers_out: dict[str, Any] = {}
            for tier_key, cell_raw in tiers_raw.items():
                if ttype == "bug_security" and str(tier_key).strip() == "subclasses" and isinstance(cell_raw, Mapping):
                    subs_out: dict[str, Any] = {}
                    for sub_key, sub_tiers in cell_raw.items():
                        if isinstance(sub_tiers, Mapping):
                            subs_out[sub_key] = {
                                sk: _normalize_cell_standby(sv) if isinstance(sv, Mapping) else sv
                                for sk, sv in sub_tiers.items()
                            }
                        else:
                            subs_out[sub_key] = sub_tiers
                    tiers_out[tier_key] = subs_out
                    continue
                if not isinstance(cell_raw, Mapping):
                    tiers_out[tier_key] = cell_raw
                    continue
                tiers_out[tier_key] = _normalize_cell_standby(cell_raw)
            tasks_out[ttype] = tiers_out
        out["tasks"] = tasks_out

    trials_raw = raw.get("trials")
    if isinstance(trials_raw, list):
        trials_out: list[Any] = []
        for trial in trials_raw:
            if isinstance(trial, Mapping) and not str(trial.get("task_type") or "").strip():
                orig_name = str(trial.get("name") or "").strip()
                orig_salt = str(trial.get("salt") or "").strip() or orig_name
                if orig_name:
                    for ttype in task_routing.TASK_TYPES:
                        expanded = dict(trial)
                        expanded["name"] = f"{orig_name}@{ttype}"
                        expanded["salt"] = orig_salt
                        expanded["task_type"] = ttype
                        trials_out.append(expanded)
                    continue
            trials_out.append(trial)
        out["trials"] = trials_out
    return out


def _load_task_routing_config(
    routing_cfg: task_routing.RoutingConfig | Mapping[str, Any] | str | Path | None = None,
) -> task_routing.RoutingConfig:
    """Load a :class:`task_routing.RoutingConfig` from an object, mapping, or YAML file."""
    if isinstance(routing_cfg, task_routing.RoutingConfig):
        return routing_cfg
    if isinstance(routing_cfg, Mapping):
        try:
            return task_routing.parse_routing_config(routing_cfg, source="<mapping>")
        except task_routing.RoutingConfigError:
            return task_routing.parse_routing_config(_normalize_routing_raw(routing_cfg), source="<mapping>")
    path = task_routing.default_config_path() if routing_cfg is None else Path(routing_cfg)
    try:
        raw = yamlio.safe_load(read_text_lenient(path))
    except (OSError, yaml.YAMLError) as exc:
        raise task_routing.RoutingConfigError(f"{path}: cannot read routing config: {exc}") from exc
    if not isinstance(raw, Mapping):
        raise task_routing.RoutingConfigError(f"{path}: routing config must be a YAML mapping")
    try:
        return task_routing.parse_routing_config(raw, source=str(path), base_dir=path.parent)
    except task_routing.RoutingConfigError:
        return task_routing.parse_routing_config(
            _normalize_routing_raw(raw), source=str(path), base_dir=path.parent
        )


def route_with_task_policy(
    pick: Pick,
    *,
    routing_cfg: task_routing.RoutingConfig | Mapping[str, Any] | str | Path | None = None,
    output_dir: str | Path | None = None,
    cfg: Any = None,
    public_repo: bool | None = None,
    allow_outside_models: bool | None = None,
    provider_usable: Callable[[str], bool] | None = None,
    hold: Callable[[str, Pick], tuple[str, str]] | None = None,
    today: date | None = None,
) -> Route:
    """Route *pick* via :func:`auditor.task_routing.route_task` with ``CRITICAL`` / security pinning and
    circuit-breaker checks.

    ``CRITICAL`` packs, security/sensitive packs, and unknown severities always stay pinned to :data:`MODEL`
    with ``standby_pct = 0.0``. Every returned :class:`Route` carries ``deal["pool"]`` and ``deal["task_type"]``
    so :func:`auditor.lifecycle_cost.infer_pool` reads the pool natively.
    """
    task_type = task_routing.classify_task_type(kind=pick.kind, finding_class=pick.finding_class)
    pinned_deal: dict[str, Any] = {
        "pool": "pinned",
        "task_type": task_type,
        "standby_pct": 0.0,
        "guarded": True,
        "routing_mode": "task_routing",
    }
    if pick.severity in OPUS_SEVERITIES:
        return Route(MODEL, "opus", pick.severity, deal=pinned_deal)
    if sec := security_reason(pick, cfg=cfg):
        return Route(MODEL, "opus", f"security: {sec}", deal=pinned_deal)
    tier = next((t for t in TIER_MODEL if pick.severity in comparisons.TIER_SEVERITIES[t]), "")
    if not tier:
        return Route(MODEL, "opus", f"severity {pick.severity or 'unknown'}", deal=pinned_deal)

    loaded = _load_task_routing_config(routing_cfg)
    day = today or datetime.now(UTC).date()
    esc = pre_escalation.get_pack_escalation(output_dir, pick.id) if output_dir is not None else None
    stig_meta: dict[str, Any] | None = None
    if esc is not None:
        min_sev = esc.min_severity.upper()
        if min_sev in TIER_MODEL and _TIER_RANK[min_sev] > _TIER_RANK[tier]:
            tier = min_sev
    elif output_dir is not None and tier in ("LOW", "MEDIUM"):
        in_trial = any(
            t.task_type == task_type and t.tier == tier and t.active(day) and pick.id in t.sample_ids
            for t in loaded.trials
        )
        if not in_trial:
            from auditor import stigmergy

            pressure = stigmergy.pack_pressure(output_dir, pick.id, repo=pick.repo, file_path=pick.file_path)
            if pressure.pre_escalate:
                orig_tier = tier
                tier = "MEDIUM" if tier == "LOW" else "HIGH"
                stig_meta = {
                    "from_tier": orig_tier,
                    "to_tier": tier,
                    "pressure_score": round(pressure.score, 3),
                    "pressure_tier": pressure.tier,
                }

    from auditor import model_scope

    is_public = model_scope.public(pick.repo) if public_repo is None else bool(public_repo)
    allow_outside = model_scope.opted_in(pick.repo) if allow_outside_models is None else bool(allow_outside_models)

    def usable(model: str) -> bool:
        if esc is not None and (
            pre_escalation.same_agent_or_model(model, esc.escalated_from_model)
            or pre_escalation.same_agent_or_model(model, esc.escalated_from_agent)
        ):
            return False
        if had_its_try(model, pick) or is_outside(model) and outside_spent(model, pick):
            return False
        if hold is not None and hold(model, pick)[1]:
            return False
        return provider_usable is None or bool(provider_usable(model))

    tr = task_routing.route_task(
        loaded,
        item_id=pick.id,
        task_type=task_type,
        kind=pick.kind,
        finding_class=pick.finding_class,
        tier=tier,
        raw_severity=pick.severity,
        sensitive=False,
        public_repo=is_public,
        allow_outside_models=allow_outside,
        provider_usable=usable,
        circuit_store=output_dir,
        today=today,
    )
    deal: dict[str, Any] = {
        **tr.deal,
        "pool": tr.pool,
        "task_type": tr.task_type,
        "tier": tr.tier,
        "agent": tr.agent,
        "routing_mode": "task_routing",
    }
    if stig_meta is not None:
        deal["stigmergic_pre_escalation"] = stig_meta
    if tr.fallback_from:
        deal["fallback_from"] = tr.fallback_from

    trial_name = ""
    if tr.pool == "trial" and isinstance(tr.deal.get("trial"), Mapping):
        raw_name = str(tr.deal["trial"].get("name") or "")
        trial_name = raw_name.split("@", 1)[0]

    if tr.pool == "trial":
        route_tier = "trial"
    elif tr.pool == "standby":
        route_tier = "standby"
    else:
        route_tier = tier_label(tier) if tr.model == TIER_MODEL[tier] else "regular_share"
    stig_note = (
        f"; stigmergic pre-escalation ({stig_meta['from_tier']}->{stig_meta['to_tier']}, "
        f"pressure={stig_meta['pressure_score']:.2f})"
        if stig_meta is not None
        else ""
    )
    return Route(tr.model, route_tier, f"{pick.severity}, {tr.why}{stig_note}", comparison=trial_name, deal=deal)


def route(
    pick: Pick,
    *,
    cfg: Any = None,
    hold: Callable[[str, Pick], tuple[str, str]] | None = None,
    routing_cfg: task_routing.RoutingConfig | Mapping[str, Any] | str | Path | None = None,
    output_dir: str | Path | None = None,
) -> Route:
    """Opus for CRITICAL and for any security pack. The rest by the hash-split comparisons of the pick's tier
    (:func:`auditor.comparisons.walk`, holds by :func:`arm_hold`); what none deals goes to the tier's model
    (:data:`TIER_MODEL`). When *routing_cfg* is supplied or :func:`use_task_routing` is enabled, delegates to
    :func:`route_with_task_policy`. An unknown severity goes to Opus. *cfg* (:func:`security_cfg`) and *hold*
    (:func:`arm_hold_code`, remembered): for a caller routing many packs, which would else read the config for each."""
    if routing_cfg is not None or use_task_routing():
        try:
            return route_with_task_policy(pick, routing_cfg=routing_cfg, output_dir=output_dir, cfg=cfg,
                                          hold=hold if routing_cfg is not None else hold or arm_hold_code)
        except task_routing.NoEligibleModelError:
            if not pick.raised:
                raise
            # somebody was left when it was selected (:func:`_nobody_left`): what changed since mustn't end the run
            return Route(MODEL, "opus", f"{pick.severity}: raised, and no model is left for it",
                         deal={"no_model_left": True})  # no session starts on it (work_one, run)
    if pick.severity in OPUS_SEVERITIES:
        return Route(MODEL, "opus", pick.severity)
    if sec := security_reason(pick, cfg=cfg):
        return Route(MODEL, "opus", f"security: {sec}")
    tier = next((t for t in TIER_MODEL if pick.severity in comparisons.TIER_SEVERITIES[t]), "")
    if not tier:
        return Route(MODEL, "opus", f"severity {pick.severity or 'unknown'}")
    esc = pre_escalation.get_pack_escalation(output_dir, pick.id) if output_dir is not None else None
    stig_meta: dict[str, Any] | None = None
    if esc is not None:
        min_sev = esc.min_severity.upper()
        if min_sev in OPUS_SEVERITIES:
            return Route(
                MODEL,
                "opus",
                f"{pick.severity}, escalated to {min_sev}",
                deal={
                    "escalated_from_agent": esc.escalated_from_agent,
                    "escalated_from_model": esc.escalated_from_model,
                    "escalated_min_severity": esc.min_severity,
                },
            )
        if min_sev in TIER_MODEL and _TIER_RANK[min_sev] > _TIER_RANK[tier]:
            tier = min_sev
    elif output_dir is not None and tier in ("LOW", "MEDIUM"):
        in_sample = any(
            c.sample and any(pid == pick.id for pid, _ in c.sample_ids)
            for c in comparisons.load()
        )
        if not in_sample:
            from auditor import stigmergy

            pressure = stigmergy.pack_pressure(output_dir, pick.id, repo=pick.repo, file_path=pick.file_path)
            if pressure.pre_escalate:
                orig_tier = tier
                tier = "MEDIUM" if tier == "LOW" else "HIGH"
                stig_meta = {
                    "from_tier": orig_tier,
                    "to_tier": tier,
                    "pressure_score": round(pressure.score, 3),
                    "pressure_tier": pressure.tier,
                }
    seen: dict[str, tuple[str, str]] = {}  # each arm's model asked once: the hold and every arm's code agree

    def held(arm: comparisons.Arm) -> tuple[str, str]:
        if esc is not None and (
            pre_escalation.same_agent_or_model(arm.model, esc.escalated_from_model)
            or pre_escalation.same_agent_or_model(arm.agent, esc.escalated_from_agent)
        ):
            return "escalated", f"escalated away from {esc.escalated_from_agent or esc.escalated_from_model}"
        if arm.model not in seen:
            seen[arm.model] = (hold or arm_hold_code)(arm.model, pick)
        return seen[arm.model]

    got = comparisons.walk(pick.id, tier, hold=lambda arm: held(arm)[1], codes=lambda arm: held(arm)[0])
    deal: dict[str, Any] = {"tier": tier, "config": got.config, "steps": [s.record() for s in got.steps]}
    if esc is not None:
        deal["escalated_from_agent"] = esc.escalated_from_agent
        deal["escalated_from_model"] = esc.escalated_from_model
        deal["escalated_min_severity"] = esc.min_severity
    if stig_meta is not None:
        deal["stigmergic_pre_escalation"] = stig_meta
    holds = "".join(f"; {s.comparison}: {s.why.split(': ', 1)[-1]}" for s in got.steps if s.outcome == "held")
    if stig_meta is not None:
        holds += (
            f"; stigmergic pre-escalation ({stig_meta['from_tier']}->{stig_meta['to_tier']}, "
            f"pressure={stig_meta['pressure_score']:.2f})"
        )
    if got.arm is not None and got.comparison is not None:
        dealt = got.steps[-1].why
        return Route(got.arm.model, "compare", f"{pick.severity}, {got.comparison.name}: {dealt}{holds}",
                     got.comparison.name, deal)
    model = TIER_MODEL[tier]
    return Route(model, tier_label(tier), pick.severity + holds, deal=deal)


# ── a model that is down: who takes its packs ─────────────────────────────────

# Why a provider runs no more sessions tonight, in our own words: its answer may quote a key.
AT_ONCE_WHY = {model_outage.NO_CREDIT: ("no_credit", "the provider says its credit is spent"),
               model_outage.KEY: ("offline", "the provider refused the key, or none is set"),
               model_outage.SPENDING_CAP: ("spending_cap", model_outage.SPENDING_CAP_WHY)}


def session_outage(res: dict[str, Any], billing: str) -> str:
    """What a session's result says of its provider being down (``model_outage.session_end``), or "". The fix loop says
    so itself; Claude Code gives the API error's HTTP status and words, and none when it couldn't connect. A plan
    session's refusal is the plan's, never the API's: ""."""
    if not res.get("is_error") or billing == "plan":
        return ""
    if res.get("outage"):
        return str(res["outage"])
    status, words = int(res.get("api_error_status") or 0), str(res.get("result") or "")
    return model_outage.session_end(400 if not status and NO_CREDIT.search(words) else status, words)


def _in_fixed_sample(r: Route) -> bool:
    if r.deal.get("pool") == "trial":
        trial = r.deal.get("trial")
        if isinstance(trial, Mapping) and trial.get("sample"):
            return True
    c = comparisons.by_name(r.comparison) if r.comparison else None
    return c is not None and bool(c.sample)


def may_move(pick: Pick, r: Route | None) -> bool:
    """Whether *pick*, which :func:`route` gave *r*, may go to another model when its own is down: a pack dealt within
    its tier (never CRITICAL, security or a forced run's), outside a fixed sample, with no recorded attempt by anyone.
    Never one whose own session the Claude plan would pay for: a taker's costs money."""
    if r is None or r.tier == "forced" or not r.deal.get("tier") or pick.worked or pick.outside_failed:
        return False
    if provider_of(r.model) == ANTHROPIC and billing_for(pick.id) == "plan":
        return False
    return not _in_fixed_sample(r)


def untouched(o: Outcome) -> bool:
    """Whether a session its provider turned away did nothing for its pack: no money (but for tries nothing answered),
    no tokens, no PR, no worktree kept for what is in it, and the pack free again. Only then may the pack go to another
    model tonight. Not ``turns``: the fix loop counts the refused one."""
    return not (o.cost_usd and not o.unanswered or any(o.tokens.values()) or o.pr_url or o.worktree and Path(o.worktree).exists()
                ) and o.status_after in FREE


def next_model(pick: Pick, tier: str, usable: Callable[[str], bool]) -> tuple[str, list[str]] | None:
    """Who takes *pick* of *tier* from a model that is down (``job_models.delegate``): its hash, between the models of
    the tier that are *usable* and may have it, by their relative shares; and the models it was between."""
    among = [m for m in may_have(pick, tier) if usable(m)]
    taker = job_models.delegate(comparisons.tier_mix(tier, TIER_MODEL[tier]), pick.id, lambda m: m in among)
    return (taker, among) if taker else None


def may_have(pick: Pick, tier: str, hold: Callable[[str, Pick], tuple[str, str]] = arm_hold_code) -> list[str]:
    """The models of *tier* that may work *pick* (:func:`arm_hold_code`), whichever one it was dealt to."""
    return [m for m in comparisons.tier_mix(tier, TIER_MODEL[tier]).models if not hold(m, pick)[1]]


def _task_routing_hosted_providers(
    routing_cfg: task_routing.RoutingConfig | Mapping[str, Any] | str | Path | None = None,
    *,
    today: date,
    queued: set[str],
) -> set[str]:
    """Providers referenced by active arms (regular_share, standby, or matching trials) in ``task_routing``."""
    loaded = _load_task_routing_config(routing_cfg)
    active_models: set[str] = set()
    for tiers in (*loaded.tasks.values(), *loaded.bug_security_subclasses.values()):
        for cell in tiers.values():
            for share_arm in cell.regular_share:
                if not share_arm.stopped(today):
                    active_models.add(share_arm.model)
            if cell.standby_pct > 0:
                for standby_arm in cell.standby:
                    if not standby_arm.stopped(today):
                        active_models.add(standby_arm.model)
    for trial in loaded.trials:
        if not trial.active(today):
            continue
        if trial.sample_ids and not (trial.sample_ids & queued):
            continue
        for trial_arm in trial.arms:
            if not trial_arm.stopped(today):
                active_models.add(trial_arm.model)
    return {provider_of(m) for m in active_models}


def _task_routing_cell_models(
    pick: Pick,
    routing_cfg: task_routing.RoutingConfig | Mapping[str, Any] | str | Path | None = None,
    *,
    output_dir: str | Path | None = None,
    hold: Callable[[str, Pick], tuple[str, str]] | None = None,
    today: date | None = None,
) -> list[str]:
    """Eligible models in *pick*'s ``task_routing`` cell (regular_share + standby, honoring scope & circuit breakers)."""
    from auditor import model_scope

    loaded = _load_task_routing_config(routing_cfg)
    day = today or datetime.now(UTC).date()
    task_type = task_routing.classify_task_type(kind=pick.kind, finding_class=pick.finding_class)
    raw_tier = next((t for t in TIER_MODEL if pick.severity in comparisons.TIER_SEVERITIES[t]), "")
    tier = raw_tier
    escalation = pre_escalation.get_pack_escalation(output_dir, pick.id) if output_dir is not None else None
    pinned_to_top = not tier
    if escalation is not None and tier and tier != "CRITICAL":
        min_sev = escalation.min_severity.upper()
        if min_sev in OPUS_SEVERITIES:
            pinned_to_top = True
        elif min_sev in TIER_MODEL and _TIER_RANK.get(min_sev, 0) > _TIER_RANK.get(tier, 0):
            tier = min_sev
    elif output_dir is not None and tier in ("LOW", "MEDIUM"):
        in_trial = any(
            t.task_type == task_type and t.tier == tier and t.active(day) and pick.id in t.sample_ids
            for t in loaded.trials
        )
        if not in_trial:
            from auditor import stigmergy

            if stigmergy.pack_pressure(output_dir, pick.id, repo=pick.repo, file_path=pick.file_path).pre_escalate:
                tier = "MEDIUM" if tier == "LOW" else "HIGH"
    keep_last_resort_out = escalation is not None or raw_tier in ("LOW", "MEDIUM")
    last_models = {a.model for a in loaded.last_resort} if keep_last_resort_out else set()
    sub_cls = risk.classify_bug_security_subclass(pick.finding_class) if task_type == "bug_security" else ""
    cell = (
        None
        if pinned_to_top
        else (
            (loaded.bug_security_subclasses.get(sub_cls) or {}).get(tier)
            or (loaded.tasks.get(task_type) or {}).get(tier)
        )
    )
    check_tier = "CRITICAL" if pick.severity in OPUS_SEVERITIES or pinned_to_top and escalation is not None else (tier or "HIGH")
    is_public = model_scope.public(pick.repo)
    allow_outside = model_scope.opted_in(pick.repo)
    store = task_routing.CircuitBreakerStore(output_dir) if output_dir is not None else None
    models: list[str] = []
    fallback_last: list[str] = []
    seen: set[str] = set()
    if cell is None:
        arms: list[tuple[str, str, bool]] = [(session_agent(MODEL), MODEL, False)]
    else:
        arms = [
            *((a.agent, a.model, a.stopped(day)) for a in cell.regular_share),
            *((a.agent, a.model, a.stopped(day)) for a in cell.standby if cell.standby_pct > 0),
        ]
    for agent, model, stopped in arms:
        if model in seen or stopped:
            continue
        if escalation is not None and (
            pre_escalation.same_agent_or_model(agent, escalation.escalated_from_agent)
            or pre_escalation.same_agent_or_model(model, escalation.escalated_from_model)
        ):
            continue
        if not is_public and task_routing.is_public_only_model(model):
            continue
        if not allow_outside and is_outside(model):
            continue
        if had_its_try(model, pick) or is_outside(model) and outside_spent(model, pick):
            continue
        if store is not None and store.is_tripped(task_type=task_type, tier=check_tier, agent=agent):
            continue
        if hold is not None and hold(model, pick)[1]:
            continue
        seen.add(model)
        if model in last_models:
            fallback_last.append(model)
        else:
            models.append(model)
    return models or (fallback_last if escalation is not None else [])


# ── the work only one provider may do goes first ─────────────────────────────

def exclusive(
    pick: Pick,
    r: Route,
    hold: Callable[[str, Pick], tuple[str, str]] = arm_hold_code,
    *,
    routing_cfg: task_routing.RoutingConfig | Mapping[str, Any] | str | Path | None = None,
    output_dir: str | Path | None = None,
) -> bool:
    """Whether only one provider may work *pick*, which :func:`route` gave *r*: no comparison was asked (CRITICAL,
    security), or the models of its tier that may have it are all one provider's."""
    tier = r.deal.get("tier")
    if not tier:
        return True
    if routing_cfg is not None or r.deal.get("routing_mode") == "task_routing" or use_task_routing():
        models = _task_routing_cell_models(
            pick,
            routing_cfg=routing_cfg,
            output_dir=output_dir,
            hold=None if (routing_cfg is not None and hold is arm_hold_code) else hold,
        )
        return len({provider_of(m) for m in models}) == 1
    return len({provider_of(m) for m in may_have(pick, tier, hold)}) == 1


def exclusive_first(
    picks: list[Pick],
    *,
    routing_cfg: task_routing.RoutingConfig | Mapping[str, Any] | str | Path | None = None,
    output_dir: str | Path | None = None,
) -> list[Pick]:
    """*picks* with each provider's :func:`exclusive` packs of a severity before its shared ones, both in the order they
    were in; below HIGH, ``limits.shared_share_below_high_pct`` of the places, spread evenly, are the shared ones'. They
    trade only the places that provider had at that severity: nothing else moves."""
    known: dict[tuple[Any, ...], tuple[str, str]] = {}

    def hold(model: str, pick: Pick) -> tuple[str, str]:  # all arm_hold_code reads of a pick is in the key
        # a local model's answer is the pack's own: whether a fixed sample names it
        key = (model, pick.repo, outside_spent(model, pick), provider_of(model) == providers.LOCAL and pick.id)
        if key not in known:
            known[key] = arm_hold_code(model, pick)
        return known[key]

    cfg = security_cfg()
    use_tr = routing_cfg is not None or use_task_routing()
    places: dict[tuple[str, str], list[tuple[int, bool]]] = {}
    for i, p in enumerate(picks):
        if use_tr:
            r = route(
                p,
                cfg=cfg,
                hold=None if routing_cfg is not None else hold,
                routing_cfg=routing_cfg,
                output_dir=output_dir,
            )
            is_excl = (
                exclusive(p, r, routing_cfg=routing_cfg, output_dir=output_dir)
                if routing_cfg is not None
                else exclusive(p, r, hold, output_dir=output_dir)
            )
        elif output_dir is not None and _needs_escalated_route(output_dir, p):
            r = route(p, cfg=cfg, hold=hold, output_dir=output_dir)
            is_excl = exclusive(p, r, hold, output_dir=output_dir)
        else:
            r = route(p, cfg=cfg, hold=hold)
            is_excl = exclusive(p, r, hold)
        places.setdefault((provider_of(r.model), p.severity), []).append((i, is_excl))
    got, below_high = list(picks), limits.shared_share_below_high_pct()
    for (_, severity), at in places.items():
        pct = 0 if severity in URGENT else below_high
        alone, shared = (deque(i for i, x in at if x is only) for only in (True, False))
        for n, (i, _) in enumerate(at, 1):
            due = n * pct // 100 > (n - 1) * pct // 100  # place n is one of the pct in 100 (whole numbers: no drift)
            got[i] = picks[(shared if shared and (due or not alone) else alone).popleft()]
    return got


@dataclass
class Outcome:
    pick: Pick
    started_at: str
    model: str = ""
    agent: str = ""  # the agent the session ran as: its harness and model (trailers.agent_for), the token it was given
    tier: str = ""
    route_why: str = ""
    effort: str = ""  # the effort asked for: a Claude session's --effort, an outside one's in the trial; "" none was
    effort_arm: str = ""  # its side of the thinking trial (effort_trial.deal), "" when it isn't in it
    effort_salt: str = ""  # which trial that was: its salt
    comparison: str = ""  # the hash-split comparison that dealt the pick (auditor/comparisons.py), if one did
    # how the route was decided (Route.deal): the tier, the comparisons config's digest and each comparison's step with
    # the hash's position and the arm's share; {} for a route no comparison was asked about (Opus's, security, forced)
    deal: dict[str, Any] = field(default_factory=dict)
    handed: dict[str, Any] = field(default_factory=dict)  # Route.handed: whose pack this was, and why it moved
    ended_night: str = ""  # the code its provider's (or its model's) night ended with, when this session ended it
    billing: str = "api"
    limited: bool = False  # a plan session refused for usage
    refused: bool = False  # its provider turned it away (provider_refused)
    outage: str = ""  # session_outage(): what the error that ended it says of its provider
    unanswered: bool = False  # no turn was ever answered, though its tries were charged (model_outage.worked_usd)
    box_refused: bool = False  # the agent box refused to start it: a fault of the host, not of the work
    taken: bool = False  # the hand-off refused the pack, saying why (another session has it, it is closed): nobody's miss
    started: bool = False  # a model was asked: not so when the hand-off, the claim, the worktree or a token failed first
    ended_at: str = ""
    released_stale: bool = False
    below_high: bool = False  # paid from spend.pack_loop_below_high_night_usd, not from Claude's night budget
    cost_usd: float = 0.0
    turns: int = 0
    duration_s: float = 0.0
    is_error: bool = False
    status_after: str = ""
    pr_url: str = ""
    result_line: str = ""
    subtype: str = ""
    error: str = ""
    worktree: str = ""
    branch: str = ""
    box: str = ""  # the agent box the session ran in (auditor/agent_box.py), "" on the host
    session_id: str = ""
    token_sha: str = ""  # the session token's sha256 prefix, as the action log writes it: joins its requests
    tokens: dict[str, int] = field(default_factory=dict)  # session_tokens(): what it used, on any billing
    tools: dict[str, Any] = field(default_factory=dict)
    breaches: list[str] = field(default_factory=list)
    prompt_sha: str = ""      # the version of the prompt template it ran on (session_archive.prompt_sha)
    harness_commit: str = ""  # the commit of this code (session_archive.harness_commit)
    served_models: list[str] = field(default_factory=list)  # the models that answered, as the provider names them
    transcript: str = ""      # its kept conversation, in pack_loop/transcripts/ (auditor/session_archive.py)
    preflight: str = ""  # why the pre-flight skipped this pick without a session (pack_preflight); "" when it ran
    coassigned: list[str] = field(default_factory=list)  # passenger pack ids co-assigned into this session
    pr_packs: list[str] = field(default_factory=list)    # pack ids actually carried by pr_url (after quarantine)

    @property
    def hit(self) -> bool:
        """A result worth the spend: the pack resolved, or a PR is open for it."""
        return self.status_after == "resolved" or bool(self.pr_url)

    @property
    def decided(self) -> bool:
        """The session reached a verdict (resolved, a PR, wrong, blocked), as opposed to failing to finish."""
        # a boxed session that gave its verdict and opened no PR (wrong, blocked) has its box kept, and where it
        # was kept is noted in ``error``: that note is not a failure to finish
        failed = self.is_error or error_signatures.without_box_note(self.error)
        return self.hit or (not failed and self.result_line.startswith("RESULT:"))


@dataclass
class Report:
    started_at: str
    picks: list[Pick] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    outcomes: list[Outcome] = field(default_factory=list)
    preflight: list[Outcome] = field(default_factory=list)  # picks skipped before a session: no spend
    stopped: str = ""
    recovered: list[str] = field(default_factory=list)
    ci: list[CiResult] = field(default_factory=list)
    mirror_sync: list[dict[str, Any]] = field(default_factory=list)  # mirror_sync_summary(): repos a fetch failed
    # each time a provider or model that is down opened room for its packs: {"at", "down", "code", "why",
    # "packs_per_severity", "providers"} (those that may use it)
    room: list[dict[str, Any]] = field(default_factory=list)
    ended: dict[str, str] = field(default_factory=dict)  # a provider, or one model → why it ran no more sessions
    # repos whose new packs waited for open PRs (auditor/pr_cap.py): repo → {"why", "packs": how many it passed over}
    held_back: dict[str, dict[str, Any]] = field(default_factory=dict)
    cap_unknown: dict[str, str] = field(default_factory=dict)  # repos whose open PRs couldn't be counted, so held nothing back → why

    @property
    def spent(self) -> float:
        return round(sum(o.cost_usd for o in self.outcomes) + sum(c.cost_usd for c in self.ci), 4)


@dataclass
class CiResult:
    """One PR the CI pass looked at, and what it did about it."""
    url: str
    pack_id: str
    repo: str
    state: str  # green | pending | red | test_missing | review | conflict | merged | closed | unknown
    action: str = "none"  # none | fix | review | needs_human | suspended | left (no harness runs as its author) | leased
    started_at: str = ""
    model: str = ""
    agent: str = ""  # the agent the session ran as: its harness and model (trailers.agent_for), the token it was given
    effort: str = ""
    effort_arm: str = ""  # as Outcome's: a CI fix runs at the effort its pack was dealt
    effort_salt: str = ""
    billing: str = "api"
    box: str = ""  # the agent box the session ran in (auditor/agent_box.py), "" on the host
    limited: bool = False
    refused: bool = False  # its provider turned it away (provider_refused)
    unanswered: bool = False  # no turn was ever answered, though its tries were charged (model_outage.worked_usd)
    box_refused: bool = False  # the agent box refused to start it: a fault of the host, not of the work
    cost_usd: float = 0.0
    turns: int = 0
    duration_s: float = 0.0
    result_line: str = ""
    error: str = ""
    session_id: str = ""
    token_sha: str = ""
    tokens: dict[str, int] = field(default_factory=dict)
    tools: dict[str, Any] = field(default_factory=dict)
    breaches: list[str] = field(default_factory=list)
    prompt_sha: str = ""      # the version of the prompt template it ran on (session_archive.prompt_sha)
    harness_commit: str = ""  # the commit of this code (session_archive.harness_commit)
    served_models: list[str] = field(default_factory=list)  # the models that answered, as the provider names them
    transcript: str = ""      # its kept conversation, in pack_loop/transcripts/ (auditor/session_archive.py)
    bot: str = ""  # the cleanup crew's bot that started it (auditor/pr_scanner.py), "" for the loop's own CI pass
    start_head: str = ""  # the commit its clone or worktree was at when the session started, "" when it wasn't read
    left_head: str = ""  # and when it ended

    @property
    def untried(self) -> bool:
        """The provider, or the agent box, turned the session away before it cost anything, so nobody worked on the
        PR."""
        return (self.refused or self.limited or self.box_refused) and (self.unanswered or not self.cost_usd)


# ── selection: free, from the index, feedback and attempts ───────────────────

@dataclass(frozen=True)
class _Tried:
    """What a pack's file says of its validation attempts: all that a selection needs from it."""
    failed: int = 0   # by anyone but the fix loop
    outside: int = 0  # failed by the fix loop
    total: int = 0
    outside_agents: frozenset[str] = frozenset()


_TRIED: dict[str, tuple[tuple[int, int, int], _Tried]] = {}  # pack file -> (its identity, what it said)


def _tried(output_dir: Path, pack_id: str) -> _Tried:
    """*pack_id*'s attempts, parsed again only when its file changed: a selection asks for every open pack of a repo
    (a thousand, 4 s of YAML per ``GET /audit/work/next``). A pack is written by an atomic replace, so a new version is
    a new inode as well as a new time."""
    from auditor.agent_pack import load_pack, pack_file_path

    path = pack_file_path(output_dir, pack_id)
    try:
        st = path.stat()
    except OSError:  # named otherwise (load_pack looks it up), or gone
        key = None
    else:
        key = (st.st_ino, st.st_mtime_ns, st.st_size)
        if (kept := _TRIED.get(str(path))) and kept[0] == key:
            return kept[1]
    pack = load_pack(output_dir, pack_id)  # read after the stat: a write in between is read again next time
    data = pack or {}
    got = _Tried(_attempts_failed(data, outside=False), _attempts_failed(data, outside=True), _attempts(data),
                 _outside_agents(data))
    if key and pack is not None:
        _TRIED[str(path)] = (key, got)
    return got


def _failed_attempts(output_dir: Path, pack_id: str) -> int:
    return _tried(output_dir, pack_id).failed


def _outside_agents(pack: dict[str, Any]) -> frozenset[str]:
    """The agents of the validation runs :func:`_attempts_failed` counts as the fix loop's."""
    attempts = (pack.get("verification") or {}).get("attempts") or []
    return frozenset(a for x in attempts if isinstance(x, dict) and x.get("outcome") != "resolved"
                     and (a := str(x.get("agent") or "")).startswith(f"{OUTSIDE_TOOL}:"))


def _attempts(pack: dict[str, Any]) -> int:
    """The validation attempts a pack records, whoever made them and however they ended."""
    got = (pack.get("verification") or {}).get("attempts")
    return len(got) if isinstance(got, list) else 0


def _attempts_failed(pack: dict[str, Any], *, outside: bool) -> int:
    """The pack's validate_patch runs that didn't resolve it: the fix loop's (*outside*) or everyone else's. They
    are counted apart so an outside model's failed session can't use up the tries the loop allows a pack
    (:data:`MAX_FAILED_ATTEMPTS`): after it, the pack goes on to the next comparison (:func:`arm_hold`) with those
    tries intact."""
    attempts = (pack.get("verification") or {}).get("attempts") or []
    return sum(1 for a in attempts if isinstance(a, dict) and a.get("outcome") != "resolved"
               and str(a.get("agent") or "").startswith(f"{OUTSIDE_TOOL}:") == outside)


@dataclass
class _History:
    """What the run log says of each pack, by id."""
    # the fix loop's paid sessions: one that cost nothing (the provider refused the first turn, the claim was taken)
    # isn't counted, except a local model's, which are all free
    outside: Counter[str] = field(default_factory=Counter)
    outside_agents: dict[str, set[str]] = field(default_factory=dict)  # and whose they were
    # anyone's sessions, one that cost nothing (a plan session that timed out) too, unless it was turned away before any
    # work (:func:`_no_attempt`)
    worked: Counter[str] = field(default_factory=Counter)
    handed: set[str] = field(default_factory=set)  # had a paid one from a model that was down
    paid: dict[str, list[tuple[str, str]]] = field(default_factory=dict)  # anyone's paid ones: when each began, its agent


def _no_attempt(row: dict[str, Any]) -> bool:
    """Whether a run-log line is no attempt on its pack: the pre-flight's, a session that never started (a line from
    before that was kept counts as started), one its provider or the agent box refused before anything was done, or one
    no turn of which was answered, whatever its tries were charged."""
    got = row.get("tokens")
    tokens = got if isinstance(got, dict) else {}
    return bool(row.get("preflight") or row.get("box_refused") or row.get("unanswered") or not row.get("started", True)) or not (
        row.get("cost_usd") or any(tokens.values())) and bool(row.get("refused") or row.get("outage"))


# How a run-log line's error opens when the provider's HTTP answer ended the session: the fix loop's, and Claude Code's.
_ANSWERED = re.compile(r"(?:session ended on error: HTTPError|API Error): (\d{3})\b")


def refused_outright(row: dict[str, Any]) -> bool:
    """Whether a run-log line's session was turned away by its provider's own answer before any work: its key refused,
    its credit spent, or the account at its usage limit (``model_outage.account_refused``). A fixed sample then hasn't
    used the pack's one attempt. Narrower than :func:`_no_attempt`: a rate limit, a server error, no answer, a key we
    never set, our own budget and a Claude plan's limit are not it, nor is a session that got as far as a second turn,
    a token, a cost or a PR. A local model's is one its server never answered, whatever the cause (:func:`_no_attempt`):
    it is off or busy on our side, or the session failed before it began, which says nothing of the model."""
    if provider_of(str(row.get("model") or MODEL)) == providers.LOCAL:
        return not row.get("preflight") and _no_attempt(row)
    got = row.get("tokens")
    did = model_outage.worked_usd(row) or row.get("pr_url") or (isinstance(got, dict) and any(got.values()))
    if did or not row.get("is_error") or row.get("preflight") or row.get("billing") == "plan" or int(row.get("turns") or 0) > 1:
        return False
    if row.get("outage") in (model_outage.NO_CREDIT, model_outage.SPENDING_CAP) or row.get("outage") == model_outage.KEY and row.get("refused"):
        return True  # as read when it ended, from the whole answer; ``refused`` leaves out a key we never set
    said = _ANSWERED.match(error := str(row.get("error") or ""))
    return said is not None and model_outage.account_refused(int(said.group(1)), error)


def turned_away(row: dict[str, Any]) -> bool:
    """Whether a run-log line's session ended before its model did anything because its provider wouldn't serve it, a
    rate limit or an outage included. It says nothing of how well the model works packs. :func:`refused_outright` also
    reads the lines from before the loop kept ``refused`` and ``outage``. One never answered (``unanswered``) can have a
    cost all the same, its tries charged at their worst case: that is spend, though no attempt."""
    if row.get("preflight") or row.get("box_refused") or not row.get("started", True):
        return False  # our own doing
    return row.get("unanswered") is True or refused_outright(row) or _no_attempt(row)


def _history(out: Path) -> _History:
    got = _History()
    for f in sorted((out / REPORT_DIR).glob("*.jsonl")):
        if f.name.startswith("ci-"):
            continue  # CI fix sessions: a PR is open, so the pack isn't picked anyway
        try:
            lines = read_text_lenient(f).splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or _no_attempt(row):
                continue
            pick = row.get("pick")
            if not isinstance(pick, dict) or not pick.get("id"):
                continue
            pid = str(pick["id"])
            got.worked[pid] += 1
            if provider_of(str(row.get("model") or MODEL)) == providers.LOCAL:  # free, so never a paid one below
                got.outside[pid] += 1
                got.outside_agents.setdefault(pid, set()).add(agent_for(str(row["model"]), OUTSIDE_TOOL))
            if not row.get("cost_usd"):
                continue
            got.paid.setdefault(pid, []).append((str(row.get("started_at") or ""),
                                                 session_agent(str(row.get("model") or MODEL))))
            if row.get("handed"):
                got.handed.add(pid)
            if is_outside(str(row.get("model") or MODEL)):
                got.outside[pid] += 1
                got.outside_agents.setdefault(pid, set()).add(agent_for(str(row["model"]), OUTSIDE_TOOL))
    return got


def _validatable(checkout: Path, repo: str, file_path: str) -> bool:
    """A Python or TS/JS project holds the pack's file: a marker in its directory or one above it, up to the
    checkout (monorepos keep theirs in subprojects). Without a file, the checkout or one directory down."""
    rel = work._rel(repo, file_path) if file_path else ""
    if rel and not rel.startswith("/"):
        d = (checkout / rel).parent
        while True:
            if any((d / m).exists() for m in PROJECT_MARKERS):
                return True
            if d == checkout or checkout not in d.parents:
                return False
            d = d.parent
    if not checkout.is_dir():
        return False
    return any((c / m).exists() for c in (checkout, *(x for x in checkout.iterdir() if x.is_dir()))
               for m in PROJECT_MARKERS)


def checkouts() -> dict[str, Path]:
    from auditor import stranded

    return {name: path for name, path in stranded.suite_checkouts()}


def _tried_since(failures: list[str], paid: list[tuple[str, str]], esc: pre_escalation.PackEscalation) -> tuple[str, ...]:
    """The agents that had a try at a raised pack since *esc* and left it unresolved: whose validations failed
    (*failures*), and whose paid sessions began since (*paid*), also one that ended without validating."""
    at = _parse_iso_utc(esc.escalated_at)
    began = [agent for ts, agent in paid if at is None or (t := _parse_iso_utc(ts)) is not None and t > at]
    return tuple(sorted({parse_agent(a) for a in (*failures, *began)} - {""}))


def _post_escalation_failures(output_dir: Path, pack_id: str, esc: pre_escalation.PackEscalation) -> list[str]:
    """The agent of each failed ``validate_patch`` attempt recorded strictly after Option A tier-up escalation."""
    from auditor.agent_pack import load_pack

    data = load_pack(output_dir, pack_id) or {}
    attempts = (data.get("verification") or {}).get("attempts") or []
    esc_at = _parse_iso_utc(esc.escalated_at)
    agents: list[str] = []
    for a in attempts:
        if not isinstance(a, dict) or a.get("outcome") == "resolved":
            continue
        agent = str(a.get("agent") or "")
        if pre_escalation.same_agent_or_model(agent, esc.escalated_from_agent):
            continue
        att_ts = _parse_iso_utc(str(a.get("at") or a.get("timestamp") or ""))
        if esc_at is not None and (att_ts is None or att_ts <= esc_at):
            continue
        agents.append(agent)
    return agents


def _failed_since(output_dir: Path, pack_id: str, since: datetime) -> int:
    """The failed ``validate_patch`` runs of anyone but the fix loop after *since*. One without a time counts."""
    from auditor.agent_pack import load_pack

    pack = load_pack(output_dir, pack_id) or {}
    attempts = (pack.get("verification") or {}).get("attempts") or []
    late = [a for a in attempts if isinstance(a, dict)
            and ((at := _parse_iso_utc(str(a.get("at") or a.get("timestamp") or ""))) is None or at > since)]
    return _attempts_failed({"verification": {"attempts": late}}, outside=False)


def _nobody_left(pick: Pick, out: Path, failures: int, routing_cfg: task_routing.RoutingConfig, *, cfg: Any = None,
                 hold: Callable[[str, Pick], tuple[str, str]] | None = None) -> str:
    """Why no model may try the raised *pick* again, or "". Each model of the HIGH cell gets one try, then each
    ``last_resort`` one (``config/routing.yaml``). A pack pinned to Opus (security) keeps the plain limit."""
    try:
        r = route_with_task_policy(pick, routing_cfg=routing_cfg, output_dir=out, cfg=cfg, hold=hold)
    except task_routing.NoEligibleModelError:
        return f"raised to HIGH, and no model is left that may have it (tried: {', '.join(pick.tried_since) or 'none'})"
    if r.deal.get("pool") == "pinned" and failures >= MAX_FAILED_ATTEMPTS:
        return f"{failures} failed validate_patch runs already"
    return ""


def _stale(entry: Mapping[str, Any], before: datetime) -> bool:
    """Whether the claim on *entry* (an index entry, or the pack) is one nobody works any more: held since before
    *before*, and no PR, the place to finish work in flight. One whose age can't be read is live."""
    at = work._ts(entry.get("status_updated_at"))
    pr = entry.get("draft_pr_url") or (entry.get("repair") or {}).get("draft_pr_url")
    return str(entry.get("status") or "") in CLAIMED and not pr and at is not None and at <= before


def select(output_dir: str | Path, *, now: datetime | None = None, stale_days: int = STALE_DAYS,
           severities: list[str] | None = None, repos: list[str] | None = None, ids: list[str] | None = None,
           checkout_map: dict[str, Path] | None = None, interactive: bool = False,
           failed_attempts: Callable[[Path, str], int] = _failed_attempts,
           routing_cfg: task_routing.RoutingConfig | Mapping[str, Any] | str | Path | None = None,
           ) -> tuple[list[Pick], list[dict[str, str]]]:
    """The packs the loop may work, most severe first, and each pack it skipped with why. *interactive*: the selection
    for an interactive agent (``auditor/clear_packs.py``), which may take a readiness pack the unattended loop leaves."""
    out = Path(output_dir)
    now = now or datetime.now(UTC)
    stale_before = now - timedelta(days=stale_days)
    sevs = {s.upper() for s in severities} if severities else None
    cos = checkout_map if checkout_map is not None else checkouts()
    history = _history(out)
    from auditor.revalidate import reserved

    revalidating = reserved(out, now=now)  # tonight's revalidate batch (auditor/night_start.py): left to it
    picks: list[Pick] = []
    order: dict[str, tuple[Any, ...]] = {}  # work.work_order of each pick's index entry
    skipped: list[dict[str, str]] = []

    def skip(e: dict[str, Any], why: str) -> None:
        skipped.append({"id": str(e.get("id")), "repo": str(e.get("repo")), "why": why})

    @cache
    def raised_rules() -> tuple[task_routing.RoutingConfig, Any] | None:
        """The routing and autonomy configs, read once for every raised pack. None when the routing config is broken:
        that fails the run at the first pack to route, after the clean-up and the CI pass, never here."""
        try:
            return _load_task_routing_config(routing_cfg), security_cfg()
        except (ValueError, OSError):
            logger.exception("pack-loop: couldn't read the routing config; raised packs aren't checked for who is left")
            return None

    for e in work._index_entries(out):
        pid, repo = str(e.get("id") or ""), str(e.get("repo") or "")
        status = str(e.get("status") or "open")
        sev = str(e.get("severity") or "").upper()
        if not pid or not work.is_work(str(e.get("kind") or "")):
            continue
        if ids and pid not in ids:
            continue
        if repos and repo not in repos:
            continue
        esc = pre_escalation.get_pack_escalation(out, pid)
        effective_sev = (
            esc.min_severity
            if (esc is not None and sev != "CRITICAL" and esc.min_severity in TIER_MODEL)
            else sev
        )
        if sevs and effective_sev not in sevs:
            continue
        stale = False
        if status in CLAIMED:
            if not _stale(e, stale_before):
                continue
            stale = True
        elif status not in FREE:
            continue
        if pid in revalidating:
            skip(e, "revalidate re-checks its merged fix tonight: a session beside it would validate the same pack")
            continue
        checkout = cos.get(repo)
        if checkout is None:
            skip(e, f"no working checkout ~/{repo}")
            continue
        if why := person_only(e):
            skip(e, why)
            continue
        if str(e.get("kind") or "") == "readiness" and not ids and not interactive and not limits.flag("readiness.pack_loop_eligible"):
            skip(e, "a readiness pack: it edits the repo's CI, so a person or an interactive agent picks it "
                    "(readiness.pack_loop_eligible)")
            continue
        if not _validatable(Path(checkout), repo, str(e.get("file_path") or "")):
            skip(e, "no Python or TS/JS project: validate_patch can't isolate its tests")
            continue
        if refusal := pack_feedback.refused(out, pid):
            skip(e, f"{REFUSED_WHY}{refusal.get('category')}: {str(refusal.get('message') or '')[:120]}")
            continue
        # A person who said to fix it after the tries ran out gives it those tries again, each model's one included.
        # What was tried stays on record: `worked` below counts it all.
        told = pack_feedback.told_to_fix(out, pid)
        if told and esc is not None and ((at := _parse_iso_utc(esc.escalated_at)) is None or told > at):
            esc = replace(esc, escalated_at=told.isoformat())
        failures = _post_escalation_failures(out, pid, esc) if esc is not None else []
        post_esc_fails = len(failures)
        one_each = esc is not None and (routing_cfg is not None or use_task_routing())
        if not one_each and (n := failed_attempts(out, pid)) >= MAX_FAILED_ATTEMPTS and not (
                told and _failed_since(out, pid, told) < MAX_FAILED_ATTEMPTS):
            if esc is None or post_esc_fails >= MAX_FAILED_ATTEMPTS:
                skip(e, f"{n} failed validate_patch runs already")
                continue
        tried = _tried(out, pid)
        outside_failed = 0 if (esc is not None and post_esc_fails == 0) else (tried.outside or history.outside[pid])
        outside_agents = tried.outside_agents | history.outside_agents.get(pid, set()) if outside_failed else ()
        pick = Pick(id=pid, repo=repo, severity=effective_sev, score=float(e.get("score") or 0), status=status,
                          checkout=str(checkout), stale_claim=stale, title=work._one_line(e.get("title"))[:160],
                          finding_class=str(e.get("finding_class") or ""), file_path=str(e.get("file_path") or ""),
                          kind=str(e.get("kind") or ""),
                          outside_failed=outside_failed, outside_agents=tuple(sorted(outside_agents)),
                          worked=history.worked[pid] + tried.total, was_handed=pid in history.handed,
                          raised=one_each,
                          tried_since=_tried_since(failures, history.paid.get(pid, []), esc) if one_each and esc else (),
                          line=int(e.get("line") or 0))
        if one_each and (rules := raised_rules()) and (why := _nobody_left(
                pick, out, post_esc_fails, rules[0], cfg=rules[1],
                hold=None if routing_cfg is not None else arm_hold_code)):
            skip(e, why)
            continue
        picks.append(pick)
        order[pid] = work.work_order({**e, "severity": effective_sev} if effective_sev != sev else e)
    picks.sort(key=lambda p: order[p.id])
    if ids:  # a chosen sample runs in the order given, so a run cut short still covers what it was chosen for
        given = {pid: i for i, pid in enumerate(ids)}
        picks.sort(key=lambda p: given.get(p.id, len(given)))
    return picks, skipped


# ── one session ──────────────────────────────────────────────────────────────

class Api:
    """The audit API calls the loop makes: the hand-off, stale-claim release, a pack's status."""

    def __init__(self, base: str, token: str, timeout: float = 30):
        self.base, self.token, self.timeout = base.rstrip("/"), token, timeout

    def refused(self) -> str:
        """Why no call of this client would be sent (its token stays off a plain-http network), or "". Asked before a
        run starts: found call by call, it reads as sessions that failed and ends each provider's night."""
        try:
            http_credential.with_header(self.base, "X-API-Token", self.token)
        except http_credential.CredentialRefused as exc:
            return str(exc)
        return ""

    def _req(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        data = json.dumps(body).encode() if body is not None else None
        # over https or to this machine only (http_credential): the token never crosses a network in the clear
        req = http_credential.request(self.base + path, credential=("X-API-Token", self.token), data=data,
                                      method=method, headers={"Content-Type": "application/json",
                                                              **action_log.origin_headers("pack-loop")})
        with http_open.urlopen(req, timeout=self.timeout) as r:
            return json.loads(r.read().decode() or "{}")

    def handoff(self, repo: str, pack_id: str) -> dict[str, Any]:
        # loop=1: the hand-off whose last step stops at the open PR, so it doesn't contradict PREAMBLE (#417)
        q = urllib.parse.urlencode({"repo": repo, "ids": pack_id, "loop": 1})
        return self._req("GET", f"/audit/work/handoff?{q}")

    def release(self, pack_id: str, current: str, note: str) -> None:
        """Back to ``open``, only if it is still *current* (compare-and-set)."""
        self._req("POST", f"/audit/packs/{urllib.parse.quote(pack_id, safe='')}/status",
                  {"status": "open", "expect_status": [current], "note": note})

    def release_stale(self, pick: Pick, stale_days: int) -> None:
        self.release(pick.id, pick.status,
                     f"pack-loop: released a stale {pick.status} claim (no change for {stale_days}+ days, no PR)")


def _git(cwd: str | Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, **LENIENT_TEXT,
                          timeout=300).stdout


class MirrorSync:
    """Each repo's mirror fetched from the forge once a run, before the run's first session there.

    The worktree itself comes from the working checkout, fetched just before (:func:`make_worktree`); the mirror's
    ``origin/dev`` is what the pre-flight reads. The fetch (``conductor.mirrors.fetch_repo``) moves only the mirror's
    ``origin/*`` refs and tags, never its work tree or local branches: a scan may be reading those files beside the
    loop (the ecosystem scan at 02:00, the batch review's tail), and they stay as the nightly sync left them.
    Calling it with a repo answers ``""`` once its mirror is fetched, else why it couldn't be (``mirror_sync: ...``),
    remembered for the run: a failed fetch is never retried into a stale base. Shared by the lanes of a compare run:
    one lane's slow fetch holds only the lanes that want the same repo."""

    def __init__(self) -> None:
        self.done: dict[str, str] = {}
        self.failed: dict[str, str] = {}  # repo → the failed fetch's cause (conductor.mirrors.fetch_failure_cause)
        self._lock = threading.Lock()
        self._repo_locks: dict[str, threading.Lock] = {}

    def __call__(self, repo: str) -> str:
        from conductor import mirrors

        with self._lock:
            if repo in self.done:
                return self.done[repo]
            lock = self._repo_locks.setdefault(repo, threading.Lock())
        with lock:
            if repo not in self.done:
                cause = ""
                try:
                    with repo_git_lock(f"mirror:{repo}"):  # the PR scanner fetches beside the loops
                        r = mirrors.fetch_repo(repo)
                    if not r.ok:
                        cause = r.cause or mirrors.fetch_failure_cause(r.error)
                        # git's own output (it can hold the remote's URL or host paths) goes to the log only, and
                        # without a URL's credentials
                        logger.warning("pack-loop: %s: mirror fetch failed (%s, %s): %s", repo, cause, r.action,
                                       redact_secrets(r.error))
                except Exception as exc:  # noqa: BLE001 — a sync that raised is a sync that failed
                    cause = mirrors.fetch_failure_cause(exc=exc)
                    logger.warning("pack-loop: %s: mirror fetch raised (%s): %s", repo, cause,
                                   redact_secrets(f"{type(exc).__name__}: {exc}"))
                if cause:
                    self.failed[repo] = cause
                self.done[repo] = mirror_sync_reason(cause) if cause else ""
            return self.done[repo]


MIRROR_SYNC = "mirror_sync"


def mirror_sync_reason(cause: str) -> str:
    """A pick's skip reason for a repo whose mirror fetch failed: the cause's class and what to do, never git's
    output. ``mirror_sync: <cause>: ...``, which :func:`mirror_sync_summary` reads back."""
    from conductor.mirrors import FETCH_FAILURE_ACTIONS

    return f"{MIRROR_SYNC}: {cause}: the mirror could not sync, skipped this run; {FETCH_FAILURE_ACTIONS[cause]}"


def mirror_sync_cause(why: str) -> str:
    """The cause class of a ``mirror_sync:`` skip reason: the word this build writes, or for a reason from before
    the cause was recorded (it held git's output), that output classified again."""
    from conductor.mirrors import FETCH_FAILURE_ACTIONS, fetch_failure_cause

    word = why.split(":", 2)[1].strip() if why.count(":") >= 2 else ""
    return word if word in FETCH_FAILURE_ACTIONS else fetch_failure_cause(why)


def mirror_sync_summary(failed: dict[str, str], skipped: Iterable[tuple[str, str]]) -> list[dict[str, Any]]:
    """Each repo whose mirror fetch failed this run: its cause, what to do, and how many packs it skipped.

    *failed* is :attr:`MirrorSync.failed` (repo → cause); *skipped* the run's pre-flight skips as (repo, reason). A
    reason from before the cause was recorded is classified again; only the cause, never the reason's text, goes
    out, so git's output in an old reason never reaches a page or a webhook."""
    from conductor.mirrors import FETCH_FAILURE_ACTIONS

    causes, packs = dict(failed), Counter[str]()
    for repo, why in skipped:
        if not str(why).startswith(f"{MIRROR_SYNC}:"):
            continue
        packs[repo] += 1
        if repo not in causes:
            causes[repo] = mirror_sync_cause(str(why))
    causes = {repo: cause if cause in FETCH_FAILURE_ACTIONS else "other" for repo, cause in causes.items()}
    return [{"repo": repo, "cause": cause, "packs_skipped": packs[repo], "action": FETCH_FAILURE_ACTIONS[cause]}
            for repo, cause in sorted(causes.items())]


def mirror_sync_line(rows: list[dict[str, Any]]) -> str:
    """One line (at most 120 characters) naming the repos a failed mirror fetch skipped and the packs they held."""
    n = sum(int(r.get("packs_skipped") or 0) for r in rows)
    repos = ", ".join(str(r.get("repo")) for r in rows)
    line = (f"Pack loop: mirror sync failed for {len(rows)} repo{'s' if len(rows) != 1 else ''}, "
            f"{n} pack{'s' if n != 1 else ''} skipped ({repos})")
    return line if len(line) <= 120 else line[:117].rstrip() + "..."


def mirror_sync_rows(rows: list[dict[str, Any]]) -> list[str]:
    return [f"  {r['repo']}: {r['cause']}, {r['packs_skipped']} pack(s) skipped. {r['action']}" for r in rows]


MIRROR_SYNC_LOG = "mirror_sync-"  # mirror_sync-<date>.jsonl: one line per run that skipped a repo (the night page)
MIRROR_SYNC_NOTICE = "mirror_sync_notice.json"  # the last notice sent: what it named and when
NOTICE_REPEAT_H = 20  # the same repos and causes are told again after this, so once a night while they last


def record_mirror_sync(output_dir: Path, rep: Report) -> None:
    """One line per run to ``mirror_sync-<date>.jsonl`` when the run skipped a repo for a failed mirror fetch, so a
    later run rewriting ``LATEST.json`` (the compare run before the night's loop, the day loop, a CI-only run) can't
    take a night's failure off the night page."""
    if not rep.mirror_sync:
        return
    d = output_dir / REPORT_DIR
    d.mkdir(parents=True, exist_ok=True)
    with _LOG_LOCK, (d / f"{MIRROR_SYNC_LOG}{rep.started_at[:10]}.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"run_started_at": rep.started_at, MIRROR_SYNC: rep.mirror_sync}) + "\n")


def publish_mirror_sync(output_dir: Path, rep: Report) -> bool:
    """The end of a real run: log its mirror-sync skips for the night page and tell the status webhooks."""
    try:
        record_mirror_sync(output_dir, rep)
    except OSError:
        logger.exception("pack-loop: couldn't log the run's mirror-sync skips")
    return notify_mirror_sync(rep, output_dir=output_dir)


def notify_mirror_sync(rep: Report, *, notify: Callable[[dict[str, Any]], Any] | None = None,
                       output_dir: Path | None = None, now: datetime | None = None) -> bool:
    """Send the status webhooks a ``notice`` when the run skipped a repo for a failed mirror fetch. The pack loop
    runs after the night conductor's wrap-up has built its one-liner, so this, the night page and the run's own
    summary are where the morning reader finds it. Repo names, causes, counts and actions only.

    With *output_dir*, the same repos and causes are told once per :data:`NOTICE_REPEAT_H`: the compare run before
    the night's loop, the loop itself and the day loop each fetch again, and a broken mirror fails each of them.
    Whether a notice got out (a target took it); one that didn't is tried again by the next run."""
    if not rep.mirror_sync:
        return False
    now = now or datetime.now(UTC)
    key = sorted([str(r.get("repo")), str(r.get("cause"))] for r in rep.mirror_sync)
    state_path = output_dir / REPORT_DIR / MIRROR_SYNC_NOTICE if output_dir is not None else None
    if state_path is not None:
        try:
            last = json.loads(state_path.read_text(encoding="utf-8"))
            if last.get("key") == key and now - datetime.fromisoformat(last["sent_at"]) < timedelta(
                    hours=NOTICE_REPEAT_H):
                logger.info("pack-loop: mirror-sync notice already sent at %s", last["sent_at"])
                return False
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass  # no notice sent yet, or a state file this can't read: send
    one = mirror_sync_line(rep.mirror_sync)
    try:
        from conductor.webhook import notify_extra_targets, reached

        if notify is None:
            def notify(status: dict[str, Any]) -> Any:
                return notify_extra_targets(status=status)
        res = notify({"type": "pack_loop_mirror_sync", "source": "ai-code-auditor", "severity": "notice",
                      "requires_ack": False, "quiet_exempt": False, "started_at": rep.started_at,
                      "summary_one_liner": one, "summary": "\n".join([one, *mirror_sync_rows(rep.mirror_sync)]),
                      "mirror_sync": rep.mirror_sync})
    except Exception:  # the report is written either way; the night page still lists it
        logger.exception("pack-loop: the mirror-sync notice failed")
        return False
    if not reached(res):
        logger.warning("pack-loop: the mirror-sync notice reached no status webhook")
        return False
    if state_path is not None:
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(state_path, json.dumps({"key": key, "sent_at": now.isoformat(timespec="seconds")}))
        except OSError:
            logger.exception("pack-loop: couldn't record the mirror-sync notice")
    return True


BOX_NOTE = """You are in an agent box: a throwaway container with a fresh clone (not a worktree) on branch {branch}. It
reaches only GitHub, the package indexes and the audit API over HTTPS. gh and git push are signed in as the agent
App: push with `git push -u origin {branch}`. Nothing outside this clone is here.
Python here is 3.13 and scratch space is small. Where a project's tests need torch or another Python version, don't
install either: write the test, and let validate_patch run it. It has the environments this box lacks.

"""


def make_box(pick: Pick) -> agent_box.Box:
    """A box for *pick* (:mod:`auditor.agent_box`): the network and proxy up, then a fresh clone on the branch
    :func:`make_worktree` would have made. Raises ``BoxRefused`` (an ``OSError``-free refusal) with the reason."""
    branch = BRANCH_PREFIX + safe_name(pick.id.removeprefix("pack-")[:60], label="pack id")
    # it fetches in the checkout, as make_worktree does
    return agent_box.open_box(pick.repo, pick.checkout, pick.id, branch, lock=repo_git_lock(Path(pick.checkout)))


def make_pr_box(repo: str, checkout: str, pack_id: str, branch: str) -> agent_box.Box:
    """A box on a PR's own *branch*, for its CI fix or review session (#954): a fresh clone of ``origin/<branch>``,
    pushing back to it."""
    # it fetches in the checkout, as branch_worktree does
    return agent_box.open_box(repo, checkout, pack_id, branch, lock=repo_git_lock(Path(checkout)), start=branch)


WORKTREE_LEFT = "worktree_left"  # the pre-flight reason's code
CONFIG_LOCK_WAIT_S = 0.5
GIT_LOCK_DIR = Path.home() / ".cache" / "ai-audit" / "git-locks"


@contextmanager
def repo_git_lock(key: str | Path) -> Iterator[None]:
    """Hold one repo's git setup lock across processes, for one short git step (a fetch, a worktree add or
    remove, a branch delete, the fix loop's push of a new branch), never for a session. *key* is a checkout path or a mirror's name. The PR scanner
    runs beside the nightly and day loops and shares no run lock with them, and two git processes updating one
    repo's refs at once fail on a ref or index lock, which would spend one of a PR's fix attempts on an error.
    ``push -u`` and ``worktree add`` also both write the shared ``.git/config``, whose lock git never waits for."""
    name = hashlib.sha256(str(Path(key).expanduser().resolve() if isinstance(key, Path) else key).encode()).hexdigest()
    GIT_LOCK_DIR.mkdir(parents=True, exist_ok=True)
    with (GIT_LOCK_DIR / f"{name[:24]}.lock").open("a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def make_worktree(checkout: str | Path, pack_id: str) -> tuple[Path, str]:
    """A fresh worktree beside *checkout*, on a new branch from ``origin/dev`` (house rules §1)."""
    with repo_git_lock(Path(checkout)):
        return _make_worktree(Path(checkout), pack_id)


def _worktree_names(checkout: Path, pack_id: str) -> tuple[Path, str]:
    slug = safe_name(pack_id.removeprefix("pack-")[:60], label="pack id")  # a path segment and a branch name
    return checkout.parent / f"{checkout.name}-pl-{slug}", f"{BRANCH_PREFIX}{slug}"


def worktree_left(checkout: str | Path, pack_id: str) -> str:
    """Why :func:`make_worktree` would fail on what an earlier session of this pack left, or "". :func:`recover`
    removes what is empty; the rest may be work, so a person decides, and the pack gets no session until then."""
    path, branch = _worktree_names(Path(checkout), pack_id)
    if os.path.lexists(path):
        what = f"the worktree {path.name}"
    else:
        try:
            if _git(checkout, "rev-list", "--count", f"origin/dev..refs/heads/{branch}").strip() == "0":
                return ""  # make_worktree drops a branch that holds nothing
        except (subprocess.SubprocessError, OSError):
            return ""  # no such branch
        what = f"the branch {branch}"
    return (f"{WORKTREE_LEFT}: an earlier session left {what}: open a PR from its work or remove it "
            "(`ai-audit stranded` lists it)")


def _attempt_closed(output_dir: Path, pack_id: str) -> bool:
    """Whether an attempt at the pack ended in a closed PR: it was raised, or the loop's record of one of its PRs says
    closed. The second alone is a tier-up whose close GitHub didn't confirm in time, or a person who closed the PR."""
    return pre_escalation.is_pack_escalated(output_dir, pack_id) or any(
        p.get("pack_id") == pack_id and p.get("state") == "closed" for p in _load_prs(output_dir).values())


def clear_closed_attempt(checkout: str | Path, pack_id: str, *, boxed: bool = False) -> str:
    """Remove what a pack's closed attempt left under the branch name its next attempt uses, or say why it stays
    (then the pack gets no session). A pack whose PR was closed is worked again from ``origin/dev`` on that same name, so
    an old worktree or local branch stops the start, and an old remote branch would refuse the push.

    Nothing that is only here is removed: a dirty worktree and a commit that is in neither a closed PR nor
    ``origin/dev`` stay. The remote branch goes only while it still points at the head of a closed or merged PR,
    whose commits GitHub keeps, and only when no open PR is based on it. A *boxed* attempt works in a clone of its
    own, so for it only the remote branch matters."""
    checkout = Path(checkout)
    path, branch = _worktree_names(checkout, pack_id)
    ref = f"refs/heads/{branch}"

    def kept(why: str) -> str:
        return f"{WORKTREE_LEFT}: the closed attempt's leftovers were kept: {why}"

    try:
        remote = _git(checkout, "ls-remote", "origin", ref).split("\t")[0].strip()
        here = os.path.lexists(path) or bool(_git(checkout, "for-each-ref", ref).strip())
        if not remote and not here:
            return ""
        prs = agent_box.branch_prs(branch, cwd=checkout)
        if prs is None:
            return kept(f"GitHub couldn't list the PRs of {branch}")
        if live := [str(p.get("url")) for p in prs if p.get("state") not in ("CLOSED", "MERGED")]:
            return kept(f"{live[0]} is still open")
        heads = {str(p.get("headRefOid") or ""): int(p.get("number") or 0) for p in prs}
        if remote and remote not in heads:
            return kept(f"origin's {branch} has commits that no closed PR has")
        if remote:
            stacked = agent_box.branch_prs(branch, cwd=checkout, of="base", state="open")
            if stacked is None or stacked:
                return kept(f"an open PR is, or may be, based on {branch}")
        with repo_git_lock(checkout):
            if here and (why := _clear_local_attempt(checkout, path, branch, heads)) and not boxed:
                return kept(why)
            if remote:  # the lease: gone only while it still points at the PR's head
                _git(checkout, "push", "-q", f"--force-with-lease={ref}:{remote}", "origin", f":{ref}")
        return ""
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        logger.warning("pack-loop: couldn't clear %s's closed attempt: %s", pack_id, exc)
        return kept(f"{type(exc).__name__}: {exc}"[:300])


def _clear_local_attempt(checkout: Path, path: Path, branch: str, heads: Mapping[str, int]) -> str:
    """Remove the worktree at *path* and the local *branch*, or say why not. *heads*: closed PRs' heads, with their
    numbers."""
    ref = f"refs/heads/{branch}"
    trees = {}  # every worktree git knows, one whose directory is gone included: that one blocks the path too
    for block in _git(checkout, "worktree", "list", "--porcelain").split("\n\n"):
        row = dict(line.partition(" ")[::2] for line in block.splitlines())
        if row.get("worktree"):
            trees[Path(row["worktree"]).resolve()] = row.get("branch", "")
    mine = trees.pop(path.resolve(), None)
    exists = os.path.lexists(path)
    if (exists or mine is not None) and mine != ref:
        return f"{path.name} is not a worktree of {branch}"
    if ref in trees.values():
        return f"another worktree has {branch} checked out"
    if exists and _git(path, "status", "--porcelain").strip():
        return f"{path.name} has uncommitted changes"
    sha = _git(checkout, "for-each-ref", "--format=%(objectname)", ref).strip()
    if sha and not _in_closed_pr(checkout, sha, heads):
        return f"{branch} has commits that no closed PR has"
    if mine is not None:
        _git(checkout, "worktree", "remove", str(path))  # git itself refuses a tree that got dirty since
    if sha:
        _delete_branch_at(checkout, branch, sha)
    return ""


def _in_closed_pr(checkout: Path, sha: str, heads: Mapping[str, int]) -> bool:
    """Whether commit *sha* is in ``origin/dev`` or in one of the PR heads *heads*."""
    def has(tip: str) -> bool:
        try:
            _git(checkout, "merge-base", "--is-ancestor", sha, tip)
            return True
        except subprocess.CalledProcessError:
            return False

    if sha in heads or has("origin/dev"):
        return True
    for head, number in heads.items():
        with suppress(subprocess.CalledProcessError):  # a head this checkout never fetched: GitHub keeps it here
            _git(checkout, "fetch", "-q", "origin", f"refs/pull/{number}/head")
        if head and has(head):
            return True
    return False


def _make_worktree(checkout: Path, pack_id: str) -> tuple[Path, str]:
    path, branch = _worktree_names(checkout, pack_id)
    try:
        _git(checkout, "fetch", "-q", "origin")
    except subprocess.CalledProcessError:
        # a session running in this repo pushes without the lock, and its push and this fetch can want one tracking
        # ref at once: the fetch fails, though nothing is wrong. Once more, now that the ref is there
        _git(checkout, "fetch", "-q", "origin")
    # `worktree add -b` makes the branch before it checks the path, so a failed add (the path exists) leaves the
    # branch behind, and every later attempt on this pack fails on "already exists". A branch with no commits
    # past origin/dev holds nothing: drop one left like that, and the one a failed add here just made.
    _drop_empty_branch(checkout, branch)
    for tries_left in (1, 0):
        try:
            _git(checkout, "worktree", "add", "-q", str(path), "-b", branch, "origin/dev")
            break
        except subprocess.SubprocessError:
            _drop_empty_branch(checkout, branch)
            if not tries_left or os.path.lexists(path):
                raise
            # it writes the branch's upstream to .git/config, and git doesn't wait for that file's lock. A push by
            # someone who doesn't take ours (a person, a session outside the box) holds it for a moment
            time.sleep(CONFIG_LOCK_WAIT_S)
    return path, branch


def _delete_branch_at(checkout: str | Path, branch: str, sha: str) -> None:
    """Delete *branch* only while it still points at *sha*; raises when it has moved. ``update-ref`` leaves the branch's
    ``.git/config`` section, which ``branch -D`` would take, so that goes too."""
    _git(checkout, "update-ref", "-d", f"refs/heads/{branch}", sha)
    try:
        _git(checkout, "config", "--local", "--remove-section", f"branch.{branch}")
    except subprocess.SubprocessError:
        pass  # it has none: the branch never had an upstream


def _drop_empty_branch(checkout: Path, branch: str) -> None:
    """Delete *branch* if it exists, has no commits past ``origin/dev`` and no worktree has it checked out.

    The delete names the SHA that was empty (``update-ref -d``). A commit that lands after the check moves the
    ref, the delete fails, and the branch is kept."""
    try:
        ref = f"refs/heads/{branch}"
        sha = _git(checkout, "rev-parse", "--verify", ref).strip()
        if _git(checkout, "rev-list", "--count", f"origin/dev..{sha}").strip() != "0":
            return
        if f"\nbranch {ref}\n" in f"\n{_git(checkout, 'worktree', 'list', '--porcelain')}\n":
            return  # a worktree has it checked out: deleting the ref would strand that checkout
        _delete_branch_at(checkout, branch, sha)
    except (subprocess.SubprocessError, OSError):
        pass  # no such branch, or it moved, or it's checked out: nothing to drop


def billing_mode(today: str | None = None) -> str:
    """api | plan | trial, from the env; a trial past its end date, or with one that isn't a date, reads as api."""
    mode = (os.getenv(BILLING_VAR) or "api").strip().lower()
    if mode not in ("api", "plan", "trial"):
        logger.warning("%s=%r is not api, plan or trial: using api", BILLING_VAR, mode)
        return "api"
    until = (os.getenv(BILLING_UNTIL_VAR) or "").strip()
    if mode == "trial" and until:
        try:
            end = date.fromisoformat(until)
        except ValueError:  # an end nobody can read must not mean a trial that never ends
            logger.warning("%s=%r is not a YYYY-MM-DD date: using api", BILLING_UNTIL_VAR, until)
            return "api"
        if (date.fromisoformat(today) if today else datetime.now(UTC).date()) > end:
            return "api"
    return mode


def billing_for(pack_id: str, mode: str | None = None) -> str:
    """The billing one pack's sessions (and its PR's CI fixes) use: the mode, or in a trial a stable 50/50 split."""
    mode = mode or billing_mode()
    if mode != "trial":
        return mode
    h = int(hashlib.sha256(f"{BILLING_TRIAL_SALT}:{pack_id}".encode()).hexdigest(), 16)
    return "plan" if h % 2 == 0 else "api"


def usage_limited(res: dict[str, Any]) -> bool:
    return bool(res.get("is_error")) and bool(USAGE_LIMIT.search(str(res.get("result") or "")))


def provider_refused(res: dict[str, Any]) -> bool:
    """Whether the provider turned the session away: the fix loop says so itself, Claude Code gives the API error's
    HTTP status (``api_error_status``), which for an account with no credit is a plain 400."""
    from auditor.fix_loop import REFUSED_STATUS

    return bool(res.get("is_error")) and (bool(res.get("refused")) or res.get("api_error_status") in REFUSED_STATUS
                                          or bool(NO_CREDIT.search(str(res.get("result") or ""))))


def session_env(base: dict[str, str] | None = None, *, billing: str = "api", agent_token: str = "") -> dict[str, str]:
    """The environment a session runs in: the loop's own, with a 1-hour prompt cache unless the host set one,
    without the shared API secrets (people and the CLI only), the suite file's agent token lines (other agents'
    tokens: the loop's env holds them once the suite file is loaded) or the outside providers' keys and the local model's token (a
    Claude session never calls Gemini, Grok or Ollama), and with *agent_token* as ``AI_AUDIT_AGENT_TOKEN``.

    A session waits on ``validate_patch`` (an isolated full-suite run, often 10+ minutes) in one tool call. With a
    5-minute cache, the default on API-key billing, every turn after that wait re-writes the whole prompt (#417).
    On a subscription the default is already 1 hour, so this changes nothing there."""
    env = dict(os.environ if base is None else base)
    env[CACHE_TTL_VAR] = env.get(CACHE_TTL_VAR, "").strip() or CACHE_TTL  # set but blank is not set
    for var in (*SHARED_SECRET_VARS, *sorted(outside_key_vars()), local_models.TOKEN_VAR, EFFORT_VAR):  # effort: --effort's, not the host's
        env.pop(var, None)
    for var in [v for v in env if agent_tokens.is_suite_token_var(v)]:  # a session holds its own token, no other's
        env.pop(var)
    if agent_token:
        env[agent_tokens.ENV_VAR] = agent_token
    if billing == "plan":  # with a key in its env, a headless session bills the key, not the login's plan
        for var in API_KEY_VARS:
            env.pop(var, None)
    return env


def record_spend(res: dict[str, Any], model: str, note: str, *, agent: str = "") -> None:
    """Record a session's cost in the spend ledger's ``pack_loop`` lane (#412), or the lane :func:`in_lane` set.

    One row per model from the JSON's ``modelUsage`` (tokens, cache included, priced by the ledger like every
    other lane), else the session's own ``total_cost_usd`` as one manual row. On a subscription that figure is
    Claude Code's estimate, not an invoice. Cache writes are priced at the TTL the session ran with
    (:data:`CACHE_TTL`, 1 hour unless the host set another), as ``total_cost_usd`` prices them. Every row names
    the agent the session ran as (*agent*, whose work token it was given; Claude Code's agent for *model* when the
    caller names none), never one a
    trailer or the session's output claims, and carries the session id as its idempotency key, so recording the
    same session twice charges once (#501). A ledger failure is logged, never fatal: the session's work stands."""
    from auditor.spend_ledger import get_ledger

    agent = agent or agent_for(model, CLAUDE_CODE_TOOL)
    lane = _LANE.get()
    sid = str(res.get("session_id") or "").strip()
    # the session wrote its cache with the TTL session_env gave it: at 1 hour every write bills at 2x input, not 1.25x
    one_hour = (os.getenv(CACHE_TTL_VAR) or CACHE_TTL) == "1h"
    try:
        led = get_ledger()
        usage = res.get("modelUsage") if isinstance(res.get("modelUsage"), dict) else {}
        rows = [(m, u) for m, u in usage.items() if isinstance(u, dict)]
        if rows:
            for m, u in rows:
                written = int(u.get("cacheCreationInputTokens") or 0)
                led.record(lane, m, int(u.get("inputTokens") or 0), int(u.get("outputTokens") or 0),
                           cache_write=written, cache_write_1h=written if one_hour else 0,
                           cache_read=int(u.get("cacheReadInputTokens") or 0), note=note,
                           key=f"{lane}:{sid}:{m}" if sid else None, agent=agent)
        elif res.get("total_cost_usd"):
            led.record_manual(lane, float(res["total_cost_usd"]), note=f"{note} ({model})",
                              key=f"{lane}:{sid}" if sid else None, agent=agent)
    except Exception:  # the ledger is accounting: losing a row must not lose the session's result
        logger.exception("could not record pack-loop spend for %s", note)


def lane_left() -> float:
    """USD left in the ledger's ``pack_loop`` lane this budget month (and the total cap)."""
    from auditor.spend_ledger import get_ledger

    return get_ledger().remaining(LANE)


def _run_group(cmd: list[str], *, cwd: Path, timeout_s: float, env: dict[str, str]) -> subprocess.CompletedProcess:
    """``subprocess.run`` in a session of its own: on timeout the whole process group is killed, not only the
    direct child, so a session's tool processes (a test run, a validate_patch curl) don't outlive it."""
    child = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **LENIENT_TEXT, env=env,
                             start_new_session=True)
    try:
        out, err = child.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        procs.stop(child)  # bounded: a tool process that left the group still holds the pipes
        raise
    finally:
        procs.release(child)
    return subprocess.CompletedProcess(cmd, child.returncode, out, err)


def session_settings(agent: str) -> tuple[str, Path]:
    """*agent*'s work-scoped session token (:func:`agent_tokens.session_token`) and a 0600 Claude Code settings
    file beside the store that sets it as ``AI_AUDIT_AGENT_TOKEN`` and blanks the shared secrets. The session
    gets it with ``--settings``, which outranks ``~/.claude/settings.json``, so a shared token (or another agent's
    token) set there never reaches it. The outside providers' keys are blanked too, as :func:`session_env` drops
    them: a launcher that passes only this file still gives its session none."""
    token = agent_tokens.session_token(agent)
    path = agent_tokens.session_store_path().parent / f"{re.sub(r'[^A-Za-z0-9._-]', '_', agent)}.settings.json"
    env = {agent_tokens.ENV_VAR: token, **dict.fromkeys(SHARED_SECRET_VARS, ""),
           **dict.fromkeys(sorted(outside_key_vars()), ""), local_models.TOKEN_VAR: ""}
    atomic_write_text(path, json.dumps({"env": env}, indent=1) + "\n", mode=0o600)
    return token, path


def run_session(binary: str, prompt: str, cwd: Path, *, budget_usd: float, model: str = MODEL,
                timeout_s: int = 5400, note: str = "", billing: str = "api",
                box: agent_box.Box | None = None) -> dict[str, Any]:
    """One headless Claude Code session; its JSON result (``total_cost_usd``, ``num_turns``, ``result`` …).
    On *billing* "api" its cost goes in the ledger's ``pack_loop`` lane under *note*; a "plan" session's
    ``total_cost_usd`` is Claude Code's estimate of plan usage, not money, so it stays in the run log only.

    The session signs as Claude Code's agent for *model* (:func:`agent_for`, harness ``claude-code``, whoever made
    or hosts the model) and authenticates with that agent's own work-scoped token, never the shared one
    (:func:`session_settings`); with no token to give it, it doesn't start. Nor does it with no *box* while the box is
    on: :func:`agent_box.session_command` gives the command, and refuses that one."""
    note = note or f"session:{cwd.name}"
    agent = agent_for(model, CLAUDE_CODE_TOOL)
    try:
        token, settings = session_settings(agent)
    except (OSError, ValueError, yaml.YAMLError, agent_tokens.TokenRefused) as exc:
        return {**_unpriced(f"no agent token for {agent}: {type(exc).__name__}: {exc}"[:500], ran=False,
                            budget_usd=budget_usd, model=model, note=note, billing=billing, agent=agent),
                **({"box_refused": True} if box is not None else {})}
    # the prefix the action log writes for the session's requests (never the token): the action record joins them
    sha = {"token_sha": agent_tokens.digest(token)[:agent_tokens.SHA_SHOWN]}
    args = ["-p", prompt, "--output-format", "json", "--model", model, "--effort", EFFORT, "--permission-mode", "auto",
            "--max-budget-usd", f"{budget_usd:.2f}"]
    host_env = session_env(billing=billing, agent_token=token)
    try:
        cmd, env = agent_box.session_command(box, binary, args, token=token, billing=billing, settings=settings,
                                             host_env=host_env, cache_ttl=host_env[CACHE_TTL_VAR])
    except (agent_box.BoxRefused, OSError, ValueError, yaml.YAMLError) as exc:
        # nothing has started yet, whatever went wrong: the caller may discard the clone
        why = str(exc) if isinstance(exc, agent_box.BoxRefused) else f"{type(exc).__name__}: {exc}"
        return {**_unpriced(f"agent box: {why}"[:500], ran=False, budget_usd=budget_usd, model=model, note=note,
                            billing=billing, agent=agent), **sha, "box_refused": True, "box_fault": True}
    try:
        proc = _run_group(cmd, cwd=box.dir if box else cwd, timeout_s=timeout_s, env=env)
    except subprocess.TimeoutExpired:
        return {**_unpriced(f"session timed out after {timeout_s}s", ran=True, budget_usd=budget_usd, model=model,
                            note=note, billing=billing, agent=agent), **sha}
    finally:
        if box is not None:
            agent_box.stop(box)  # a killed docker client leaves its container running
    try:
        res = json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {**_unpriced((proc.stderr or proc.stdout)[-500:], ran=bool((proc.stdout or "").strip()),
                            budget_usd=budget_usd, model=model, note=note, billing=billing, agent=agent), **sha}
    if billing == "api":
        record_spend(res, model, note, agent=agent)
    return {**res, **sha} if isinstance(res, dict) else res


def session_tokens(res: dict[str, Any]) -> dict[str, int]:
    """A session's token use from its JSON's ``modelUsage``, summed over models: ``in`` (uncached input), ``out``,
    ``cache_read``, ``cache_write``. {} when it has none. Kept on the run log line for every billing, so a
    plan-billed session's use is known even though it is no money."""
    usage = res.get("modelUsage") if isinstance(res.get("modelUsage"), dict) else {}
    out = {"in": 0, "out": 0, "cache_read": 0, "cache_write": 0}
    found = False
    for u in usage.values():
        if not isinstance(u, dict):
            continue
        found = True
        for k, src in (("in", "inputTokens"), ("out", "outputTokens"), ("cache_read", "cacheReadInputTokens"),
                       ("cache_write", "cacheCreationInputTokens")):
            out[k] += int(u.get(src) or 0)
    return out if found else {}


def _unpriced(result: str, *, ran: bool, budget_usd: float, model: str, note: str, billing: str,
              agent: str = "") -> dict[str, Any]:
    """The result of a session whose JSON never came back (a timeout, output that doesn't parse), so its cost is
    unknown. On *billing* "api" it still gets a ledger row: a session that *ran* (it timed out, or printed
    something) is charged at its ``--max-budget-usd`` cap, the most it could have spent, because the ledger is the
    budget guard and must err high; one that printed nothing gets a $0 row saying so."""
    if billing != "api":
        return {"is_error": True, "result": result, "total_cost_usd": None}
    usd = budget_usd if ran else 0.0
    why = "charged at the session cap" if ran else "nothing ran"
    try:
        from auditor.spend_ledger import get_ledger

        get_ledger().record_manual(_LANE.get(), usd, note=f"{note} ({model}; cost unknown, {why})",
                                   agent=agent or agent_for(model, CLAUDE_CODE_TOOL))
    except Exception:  # accounting only, as in record_spend
        logger.exception("could not record pack-loop spend for %s", note)
    return {"is_error": True, "result": result, "total_cost_usd": usd}


def _is_empty(worktree: Path) -> bool:
    """A clean tree with no commits past origin/dev; False when git can't tell."""
    try:
        return not _git(worktree, "status", "--porcelain").strip() and \
            _git(worktree, "rev-list", "--count", "origin/dev..HEAD").strip() == "0"
    except (subprocess.SubprocessError, OSError):
        return False


def remove_if_empty(checkout: str | Path, worktree: Path, branch: str) -> bool:
    """Remove *worktree* and *branch* when the session left nothing: a clean tree with no commits past origin/dev.

    The check and the delete share the repo git lock. The branch is deleted only while it still points at the
    commit the check read (``update-ref -d``), so a commit that lands after the check is not deleted: its worktree
    is put back, since the stranded sweep and :func:`recover` find work only through one."""
    try:
        with repo_git_lock(Path(checkout)):
            if not _is_empty(worktree):
                return False
            head = _git(worktree, "rev-parse", "HEAD").strip()
            if not _is_empty(worktree):  # a commit landed before *head* was read
                return False
            _git(checkout, "worktree", "remove", str(worktree))
            try:
                _delete_branch_at(checkout, branch, head)
            except subprocess.SubprocessError:
                try:
                    _git(checkout, "worktree", "add", "-q", str(worktree), branch)
                except (subprocess.SubprocessError, OSError):
                    logger.exception("pack-loop: %s moved while its worktree was being removed, and the worktree "
                                     "couldn't be put back: its commit is on the branch only", branch)
                    return False
                logger.warning("pack-loop: %s moved while its worktree was being removed; kept both", branch)
                return False
        return True
    except (subprocess.SubprocessError, OSError):
        return False


def _claim_began(pack: Mapping[str, Any], worktree: Path) -> tuple[datetime | None, bool]:
    """When the claim *pack* is under now was made (None: no claim, or nobody can say), and whether that claim is
    someone else's: *worktree* is older than it, so an earlier attempt's, and a live interactive agent may hold it. Not
    once it is stale: the worktree stops every session on the pack, so nothing else would free it."""
    began = last = None
    for entry in reversed(pack.get("status_history") or []):
        if not isinstance(entry, Mapping) or entry.get("status") not in CLAIMED:
            break
        began = work._ts(entry.get("at"))
        last = last or began
    if began is None:
        return None, False
    try:  # git writes `commondir` once, when it makes the worktree
        git_dir = Path(_git(worktree, "rev-parse", "--absolute-git-dir").strip())
        made = datetime.fromtimestamp((git_dir / "commondir").stat().st_mtime, UTC)
    except (subprocess.SubprocessError, OSError):
        return None, False
    live = last is not None and last > datetime.now(UTC) - timedelta(days=STALE_DAYS)
    return began, live and made < began - agent_box.PR_CLOCK_SKEW


def recover(output_dir: Path, api: Api, checkout_map: dict[str, Path]) -> list[str]:
    """Clean up after a run that died mid-session. Called under the run lock, so no session of ours is live: each
    loop worktree with nothing in it and no PR is removed, and its pack, if still claimed, is released. A PR from
    before that claim is an earlier attempt's (:func:`_claim_began`), so it doesn't keep the dead session's claim. A
    claim newer than the worktree is someone else's: until it is stale, it and the worktree stay."""
    from auditor import stranded
    from auditor.agent_pack import load_pack

    done = []
    for repo, checkout in checkout_map.items():
        try:
            trees = stranded.worktrees(Path(checkout))
        except (subprocess.SubprocessError, OSError):
            continue
        for wt in trees:
            branch = str(getattr(wt, "branch", "") or "").removeprefix("refs/heads/")
            if not branch.startswith(BRANCH_PREFIX) or not _is_empty(Path(wt.path)):
                continue  # work in it: the stranded sweep reports it, a person decides
            pack_id = "pack-" + branch.removeprefix(BRANCH_PREFIX)
            try:
                since, others = _claim_began(load_pack(output_dir, pack_id) or {}, Path(wt.path))
            except Exception as exc:  # one bad pack must not stop the others' recovery
                logger.warning("pack-loop: couldn't read %s, keeping its worktree: %s", pack_id, exc, exc_info=True)
                continue
            if others or pr_for(Path(wt.path), branch, since=since) != "":  # None: GitHub couldn't say, so ask next run
                continue
            # release first, remove after: the worktree is what brings this pack back to the next pass, so it
            # goes only once the claim is freed (a failed release keeps it for a retry)
            try:
                status = str((load_pack(output_dir, pack_id) or {}).get("status") or "")
                if status in CLAIMED:
                    api.release(pack_id, status, "pack-loop: the run holding this claim died mid-session; released")
            except urllib.error.HTTPError as exc:
                if exc.code not in (404, 409):  # moved on or gone: no claim of ours left to free
                    logger.warning("pack-loop: couldn't release %s, keeping its worktree for a retry: %s", pack_id, exc)
                    continue
            except Exception as exc:  # one bad pack must not stop the others' recovery
                logger.warning("pack-loop: couldn't release %s, keeping its worktree for a retry: %s", pack_id, exc,
                               exc_info=True)
                continue
            if remove_if_empty(checkout, Path(wt.path), branch):
                done.append(f"{repo}: {branch}")
    return done


def pr_for(worktree: Path, branch: str, *, since: datetime | None = None) -> str | None:
    """The PR a host session opened from *branch* since *since*: :func:`agent_box.pr_for`, in *worktree*'s repo."""
    return agent_box.pr_for("", branch, since=since, cwd=worktree)


# ── what a session ran: read from its transcript ─────────────────────────────

_VALIDATE_CMD = re.compile(r"\bcurl\b.*?/audit/validate_patch", re.DOTALL)
_TEST_CMD = re.compile(r"\b(pytest|vitest|jest|npm (?:run )?test|pnpm (?:run )?test|yarn test|go test|cargo test)\b")
_NAMED_TEST = re.compile(r"(\S+\.(?:py|[cm]?[jt]sx?)\b|::|\s-k\s)")


def classify(cmd: str) -> str:
    """What a shell command is, for the test rules: validate, ci_watch, full_suite, test, or other."""
    if _VALIDATE_CMD.search(cmd):  # a POST to the route, not a PR body or a wait that only names it
        return "validate"
    if "gh pr checks" in cmd and "--watch" in cmd:
        return "ci_watch"
    m = _TEST_CMD.search(cmd)
    if not m:
        return "other"
    tail = re.split(r"[|;&]", cmd[m.end():], maxsplit=1)[0]
    return "test" if _NAMED_TEST.search(tail) else "full_suite"


_SESSION_ID = re.compile(r"[A-Za-z0-9-]{1,64}")  # a Claude Code session id is a UUID


def transcript_path(session_id: str, home: Path | None = None) -> Path | None:
    """The session's transcript under ``~/.claude/projects``, or None. The id goes into a glob, so only an id-shaped
    one is looked up: ``*``, ``?``, ``[`` or a ``/`` would match another session's transcript or leave the tree."""
    if not session_id or not _SESSION_ID.fullmatch(session_id):
        return None
    hits = list(((home or Path.home()) / ".claude" / "projects").glob(f"*/{session_id}.jsonl"))
    return hits[0] if hits else None


def _session_transcript(box: agent_box.Box | None, session_id: str) -> Path | None:
    """The transcript of a session that has ended, in its box or on the host."""
    if box is None:
        return transcript_path(session_id)
    return agent_box.transcript(box, session_id) if session_id else agent_box.only_transcript(box)


def _model_usage(res: dict[str, Any]) -> dict[str, Any]:
    usage = res.get("modelUsage")
    return usage if isinstance(usage, dict) else {}


def session_metrics(path: Path | None) -> tuple[dict[str, Any], list[str]]:
    """Counts and minutes of each kind of command the session ran, and each breach of :data:`TEST_RULES`."""
    counts: dict[str, int] = {}
    seconds: dict[str, float] = {}
    if path is None or not path.exists():
        return {}, []
    started: dict[str, tuple[datetime, str]] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        msg = row.get("message") or {}
        ts = work._ts(row.get("timestamp"))
        if ts is None or not isinstance(msg.get("content"), list):
            continue
        for c in msg["content"]:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use" and c.get("name") == "Bash":
                kind = classify(str((c.get("input") or {}).get("command") or ""))
                counts[kind] = counts.get(kind, 0) + 1
                if c.get("id"):  # a command with no id can't be paired with its result: count it, don't time it
                    started[str(c["id"])] = (ts, kind)
            elif (c.get("type") == "tool_result" and c.get("tool_use_id")
                  and str(c["tool_use_id"]) in started):
                t0, kind = started.pop(str(c.get("tool_use_id")))
                seconds[kind] = seconds.get(kind, 0.0) + (ts - t0).total_seconds()
    counts.pop("other", None)
    seconds.pop("other", None)
    minutes = {kind: round(s / 60, 1) for kind, s in seconds.items()}  # once: a short command alone rounds to 0
    breaches = []
    if counts.get("full_suite"):
        breaches.append(f"ran the whole suite {counts['full_suite']}x (validate_patch or CI runs it)")
    if counts.get("ci_watch"):
        breaches.append(f"watched CI {counts['ci_watch']}x (the CI pass does)")
    if counts.get("validate", 0) > MAX_VALIDATES:
        breaches.append(f"{counts['validate']} validate_patch calls (at most {MAX_VALIDATES})")
    return {"counts": counts, "minutes": minutes}, breaches


def _result_line(text: str) -> str:
    for line in reversed(str(text or "").splitlines()):
        if line.strip().startswith("RESULT:"):
            return line.strip()[:300]
    return ""


def _needs_escalated_route(output_dir: str | Path, pick: Pick) -> bool:
    if pre_escalation.is_pack_escalated(output_dir, pick.id):
        return True
    from auditor import stigmergy

    return stigmergy.pack_pressure(output_dir, pick.id, repo=pick.repo, file_path=pick.file_path).pre_escalate


def work_one(pick: Pick, *, api: Api, output_dir: Path, binary: str, budget_usd: float, stale_days: int,
             model: str | None = None, handed: Route | None = None,
             routing_cfg: task_routing.RoutingConfig | Mapping[str, Any] | str | Path | None = None,
             coassigned: Iterable[Pick] = ()) -> Outcome:
    """Work one pick (plus optional *coassigned* coupled passengers) on *model*, or on the model :func:`route` gives it
    when *model* is None. *handed*: the route of a pack another model has from one that is down. A plan-billed Claude
    session with the agent box on raises :class:`NotStarted` before the pack is claimed (#1143)."""
    from auditor.agent_pack import load_pack

    extra_picks = tuple(p for p in coassigned if p.id != pick.id)

    if model:
        r = Route(model, "forced", "--model")
    elif handed is not None:
        r = handed
    elif routing_cfg is not None or use_task_routing() or _needs_escalated_route(output_dir, pick):
        r = route(pick, routing_cfg=routing_cfg, output_dir=output_dir)
    else:
        r = route(pick)
    # an outside-hosted model's session is the fix loop's, billed to its provider's key; the session signs as the
    # harness that runs it (trailers.agent_for), so a Claude model in the fix loop never gets Claude Code's agent
    harness = harness_for(r.model)
    outside = harness == OUTSIDE_TOOL
    arm = effort_trial.deal(r.model, pick.id) if outside else ""
    o = Outcome(pick=pick, started_at=datetime.now(UTC).isoformat(timespec="seconds"), model=r.model,
                agent=agent_for(r.model, harness), tier=r.tier,
                route_why=r.why, effort=effort_trial.sent(arm) if outside else EFFORT, effort_arm=arm,
                effort_salt=effort_trial.salt(arm), comparison=r.comparison, deal=r.deal,
                handed=r.handed, billing="api" if outside else billing_for(pick.id))
    if pick.was_handed and r.comparison and not _in_fixed_sample(r):  # a sample counts each pack it holds, once
        o.comparison = ""
        o.route_why += "; not counted: another model had this pack while its own was down"
    # who was left at selection can't start any more. A pack pinned to Opus (security) has two tries: select() counts them
    if r.deal.get("no_model_left") or (
            r.tier != "forced" and r.deal.get("pool") != "pinned" and had_its_try(r.model, pick)):
        o.error = "no model is left for it tonight: each gets one try at a raised pack"
        return o
    if not outside and o.billing == "plan" and agent_box.wanted():
        raise NotStarted("plan_unboxed", PLAN_NEEDS_HOST)
    o.harness_commit = session_archive.harness_commit()
    t0 = time.monotonic()
    box: agent_box.Box | None = None
    box_ran = False  # the boxed session started: a clone it may have committed to
    handed = False  # the hand-off claimed the pack: from here on, every way out frees it unless a PR holds it
    pr_unknown = False  # the session ran and GitHub couldn't say whether it opened a PR: one may hold the pack
    asked = False  # GitHub was asked for that PR: a session that raised never got that far
    passengers: list[Pick] = []
    res_pr_packs: list[str] = []

    def find_pr() -> str | None:
        since = datetime.fromisoformat(o.started_at)
        return agent_box.pr_for(box.slug, branch, since=since) if box is not None else pr_for(wt, branch, since=since)

    try:
        if pick.stale_claim:
            api.release_stale(pick, stale_days)
            o.released_stale = True
        want_ids = [pick.id, *(p.id for p in extra_picks)]
        hand = api.handoff(pick.repo, ",".join(want_ids))
        handed_ids = list(hand.get("ids") or [])
        if pick.id not in handed_ids:
            o.taken = bool(hand.get("skipped"))
            o.error = "hand-off skipped it: " + "; ".join(s.get("why", "") for s in hand.get("skipped") or [])[:300]
            return o
        passengers = [p for p in extra_picks if p.id in handed_ids]
        o.coassigned = [p.id for p in passengers]
        handed = True
        if not outside and agent_box.wanted():
            box = make_box(pick)
            wt, branch = box.work, box.branch
            o.box, o.branch = box.name, branch
        else:
            wt, branch = make_worktree(pick.checkout, pick.id)
            o.worktree, o.branch = str(wt), branch
        o.started = pr_unknown = True  # also when what follows raises: it may have run, and opened a PR
        if outside:
            from auditor import fix_loop

            res = fix_loop.run_pack(
                repo=pick.repo, pack_id=pick.id, title=pick.title,
                finding_class=pick.finding_class, file_path=pick.file_path, kind=pick.kind,
                worktree=wt, branch=branch, model=o.model,
                agent=o.agent, lane=LANE, harness_paths=HARNESS_PATHS,
                max_validates=MAX_VALIDATES, budget_usd=budget_usd, api_base=api.base,
                output_dir=output_dir, effort=o.effort,
                push_lock=repo_git_lock(Path(pick.checkout)),
                **({"coassigned": [
                    {"id": p.id, "title": p.title, "finding_class": p.finding_class,
                     "file_path": p.file_path, "kind": p.kind}
                    for p in passengers
                ]} if passengers else {}),
            )
        else:
            if passengers:
                bundle_ids = [pick.id, *o.coassigned]
                pre = COASSIGN_PREAMBLE.format(
                    repo=pick.repo, branch=branch, pack_id=pick.id,
                    pack_ids=", ".join(bundle_ids),
                    pack_ids_json=", ".join(json.dumps(i) for i in bundle_ids),
                    agent=o.agent, max_validates=MAX_VALIDATES, validate_max_time=request_timeout_s(),
                )
                tmpl = COASSIGN_PREAMBLE
            else:
                pre = PREAMBLE.format(repo=pick.repo, branch=branch, pack_id=pick.id, agent=o.agent,
                                      max_validates=MAX_VALIDATES, validate_max_time=request_timeout_s())
                tmpl = PREAMBLE
            prompt = pre + str(hand.get("prompt") or "")
            if box is not None:
                prompt = BOX_NOTE.format(branch=branch) + prompt
            o.prompt_sha = session_archive.prompt_sha(BOX_NOTE if box is not None else "", tmpl)
            # Before the call: a raise after the session starts (the client dies once it has committed)
            # must not discard the clone. box_refused means the session never started.
            box_ran = box is not None
            res = run_session(binary, prompt, wt, budget_usd=budget_usd, model=o.model, note=f"pack:{pick.id}",
                              billing=o.billing, **({"box": box} if box is not None else {}))
            if res.get("box_refused"):
                box_ran = False
            o.box_refused = bool(res.get("box_fault"))
            o.started = not (res.get("box_refused") or o.box_refused)
        pr_unknown, asked = o.started, True  # until GitHub answers: a session that started may have opened one
        found = find_pr()
        o.pr_url, pr_unknown = found or "", pr_unknown and found is None
        o.limited = o.billing == "plan" and usage_limited(res)
        o.refused = provider_refused(res)
        o.unanswered = bool(res.get("unanswered"))
        o.outage = "" if o.box_refused else session_outage(res, o.billing)
        o.cost_usd = float(res.get("total_cost_usd") or 0)
        o.turns = int(res.get("num_turns") or 0)
        o.is_error = bool(res.get("is_error"))
        o.subtype = str(res.get("subtype") or "")
        o.session_id = str(res.get("session_id") or "")
        o.token_sha = str(res.get("token_sha") or "")
        if outside:  # the fix loop counts its own tokens and validations: there is no Claude Code transcript
            o.started = bool(o.turns)  # it asked for its first turn: past its token and its claim
            o.tokens, o.tools = dict(res.get("tokens") or {}), dict(res.get("tools") or {})
            o.prompt_sha, o.transcript = str(res.get("prompt_sha") or ""), str(res.get("transcript") or "")
            o.served_models = list(res.get("served_models") or [])
            res_pr_packs = [str(x) for x in (res.get("pr_packs") or []) if str(x)]
        else:
            o.tokens = session_tokens(res)
            path = _session_transcript(box, o.session_id)
            o.tools, o.breaches = session_metrics(path)
            o.served_models = sorted(_model_usage(res))
            o.transcript = session_archive.save_transcript(output_dir, path)
        o.result_line = _result_line(res.get("result") or "")
        if o.is_error:
            o.error = str(res.get("result") or "")[:500]
        if o.outage == model_outage.UNKNOWN_MODEL:  # ours to fix, and nobody's outage
            o.error = (f"config error: {provider_of(o.model)} knows no model {o.model} (config/comparisons.yaml, "
                       f"auditor/model_registry.py): {o.error}")[:500]
            logger.error("pack-loop: %s", o.error)
    except (urllib.error.URLError, subprocess.SubprocessError, OSError, ValueError, agent_box.BoxRefused) as exc:
        o.error = f"{type(exc).__name__}: {exc}"[:500]
        o.box_refused = isinstance(exc, agent_box.BoxRefused)
    finally:
        freed = True
        if pr_unknown and not asked:  # the session raised: what it pushed before that still counts
            try:
                found = find_pr()
                o.pr_url, pr_unknown = found or "", found is None
            except Exception as exc:  # still unknown: the claim is kept below
                logger.warning("pack-loop: couldn't look for %s's PR: %s", pick.id, exc, exc_info=True)
        if handed and not o.pr_url:
            # the session stopped (its cap, an error, a crash here) holding the claim: free it for the next agent.
            # Guarded, so a failed release never masks the error that brought us here.
            for rel_id in (pick.id, *o.coassigned):
                try:
                    now_status = str((load_pack(output_dir, rel_id) or {}).get("status") or "")
                    if now_status in CLAIMED and pr_unknown:
                        # Released, the pack would go to a second agent beside a PR that may be open. recover() asks again
                        # for an empty worktree; any other claim is taken back once it is stale.
                        freed = False
                        if rel_id == pick.id:
                            o.error = (o.error + "; " if o.error else "") + error_signatures.PR_UNKNOWN
                            logger.warning("pack-loop: %s: %s", pick.id, o.error)
                    elif now_status in CLAIMED:
                        why = o.subtype or (o.error and "error") or "no result"
                        api.release(rel_id, now_status, f"pack-loop: session ended without a PR ({why}); claim released")
                except Exception as exc:  # the worktree stays, so recover() retries it on the next run
                    logger.warning("pack-loop: couldn't release %s: %s", rel_id, exc, exc_info=True)
                    freed = False
        elif handed and o.pr_url and o.coassigned:
            # Determine which co-assigned packs actually entered the PR and release any left merely claimed.
            bundle_picks = (pick, *passengers)
            by_id = {bp.id: bp for bp in bundle_picks}
            statuses = {bp.id: str((load_pack(output_dir, bp.id) or {}).get("status") or "") for bp in bundle_picks}
            if res_pr_packs:
                kept = [pid for pid in res_pr_packs if pid in by_id]
                to_release = [bp.id for bp in bundle_picks if bp.id not in kept and statuses[bp.id] == "claimed"]
            else:
                progressed = [
                    bp.id for bp in bundle_picks if statuses[bp.id] in ("resolved", "in_progress", "unverified")
                ]
                if progressed:
                    kept = progressed
                    to_release = [bp.id for bp in bundle_picks if statuses[bp.id] == "claimed"]
                else:
                    kept = [pick.id]
                    to_release = [pid for pid in o.coassigned if statuses.get(pid) == "claimed"]
            for rel_id in to_release:
                try:
                    api.release(rel_id, "claimed", "pack-loop: quarantined unclaimed/unproven co-assigned pack")
                except (urllib.error.URLError, OSError, ValueError) as exc:
                    logger.warning("pack-loop: couldn't release unused co-assigned pack %s: %s", rel_id, exc)
            o.pr_packs = kept or [pick.id]
            if o.pr_packs[0] != pick.id and o.pr_packs[0] in by_id:
                o.pick = by_id[o.pr_packs[0]]
                o.coassigned = [bp.id for bp in bundle_picks if bp.id != o.pick.id]
        elif handed and o.pr_url:
            o.pr_packs = [pick.id]
        if o.worktree and not o.pr_url and freed:
            remove_if_empty(pick.checkout, Path(o.worktree), o.branch)
        if box is not None and box_ran and not o.pr_url:  # work with no PR: kept for a person, like a worktree
            agent_box.keep(box, o.error[:200] or o.result_line[:200] or "no PR found")
            o.error = (o.error + "; " if o.error else "") + \
                f"agent box kept at {box.dir} (no PR; {agent_box.KEPT_HOW})"
        elif box is not None:  # the PR (if any) is on GitHub; the clone is the session's and never read again
            agent_box.discard(box)
        o.status_after = str((load_pack(output_dir, o.pick.id) or {}).get("status") or "")
        o.duration_s = round(time.monotonic() - t0, 1)
        o.ended_at = datetime.now(UTC).isoformat(timespec="seconds")
    return o


# ── the CI pass: every PR the loop opened, to green or needs-human ───────────

_JOB_URL = re.compile(r"https://github\.com/([\w-][\w.-]*/[\w-][\w.-]*)/actions/runs/\d+/job/(\d+)")
_LOG_STAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ")
MAX_JOB_LOGS = 2
# A PR's head branch comes from its author: it names a git argument, a worktree path and a line of a session prompt,
# so it must be a plain ref name (no leading dash, no "..", no spaces or control characters).
_PLAIN_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
DETAIL_LINE_CHARS = 400
DETAIL_MAX_CHARS = 12_000


def plain_branch(branch: str) -> str:
    """*branch* if it is a plain ref name, else :class:`ValueError`."""
    if (not _PLAIN_BRANCH.fullmatch(branch) or ".." in branch or "//" in branch or "/." in branch
            or branch.endswith((".", "/", ".lock"))):
        raise ValueError(f"not a plain branch name: {branch[:80]!r}")
    return branch


def ci_state(view: dict[str, Any]) -> str:
    """green, pending, red, conflict, merged or closed, from ``gh pr view --json state,mergeable,statusCheckRollup``.
    A PR that shows no check at all is pending, never green: it shows none for a moment after a push, and nothing
    has passed on a head no check has run on."""
    state = str(view.get("state") or "").upper()
    if state in ("MERGED", "CLOSED"):
        return state.lower()
    if str(view.get("mergeable") or "").upper() == "CONFLICTING":
        return "conflict"
    checks = check_runs.current(view.get("statusCheckRollup"))
    if any(check_runs.is_red(c) for c in checks):
        return "red"
    if not checks or any(check_runs.pending(c) for c in checks):
        return "pending"
    return "green"


def review_only(view: dict[str, Any]) -> bool:
    """Whether the PR's only red check is the `pre-merge review` status: it waits on a review, not a fix."""
    from auditor.pre_merge_review import STATUS_CONTEXT

    red = [check_runs.label(c) for c in check_runs.current(view.get("statusCheckRollup")) if check_runs.is_red(c)]
    return bool(red) and all(n == STATUS_CONTEXT for n in red)


def gh_view(url: str) -> dict[str, Any]:
    """One PR for the CI pass, through ``gh``. As :func:`unblock.gh_view`: read again while GitHub doesn't know
    whether it merges, and with a read-only agent App token where the host's can't read its check runs."""
    return pr_read.settled(url, _gh_pr_view)


def _gh_pr_view(url: str) -> dict[str, Any]:
    cmd = ["gh", "pr", "view", url, "--json",
           "state,mergeable,headRefName,headRefOid,statusCheckRollup,labels,isDraft,body"]
    try:
        out = subprocess.run(cmd, capture_output=True, **LENIENT_TEXT, timeout=60, check=True).stdout
    except subprocess.CalledProcessError as exc:
        if "not accessible by" not in str(exc.stderr) or not (app := pr_read.app_read_token(url)):
            raise
        out = subprocess.run(cmd, capture_output=True, **LENIENT_TEXT, timeout=60, check=True,
                             env={**os.environ, "GH_TOKEN": app}).stdout
    return json.loads(out or "{}")


class LogUnreadable(ValueError):
    """CI is red and no failed job's log could be read: a session would only guess, so none is paid for."""


def _job_log(slug: str, job: str, cwd: Path, tail: int) -> list[str]:
    """The *tail* lines of a job's log that end at its last error, without what the runner prints after it (cleanup)
    and its timestamps; [] when it can't be read.

    The job's own log, not ``gh run view --log-failed``: that answers nothing, exit 0, for every failed run of the repos
    whose CI calls a reusable workflow, and for a run still going (2026-12-20: 12 of 12 sampled)."""
    try:
        got = subprocess.run(["gh", "api", f"repos/{slug}/actions/jobs/{job}/logs"], cwd=cwd, capture_output=True,
                             **LENIENT_TEXT, timeout=120, check=False)
    except (subprocess.SubprocessError, OSError):
        return []
    if got.returncode:  # its stdout is then the API's error, not a log
        return []
    lines = [_LOG_STAMP.sub("", ln) for ln in got.stdout.splitlines()]
    last = max((i for i, ln in enumerate(lines) if ln.startswith("##[error]")), default=len(lines) - 1)
    return lines[max(0, last + 1 - tail):last + 1]


def failure_detail(view: dict[str, Any], cwd: Path, *, tail: int = 80) -> str:
    """The failed checks and the end of the log of :data:`MAX_JOB_LOGS` failed jobs, as untrusted data (CI output quotes
    the repo). Jobs of different names come first (one test on three Pythons usually fails one way), cancelled ones
    last. Raises :class:`LogUnreadable` when jobs failed and not one log could be read; a job that was only cancelled
    may have none, and wants a rerun."""
    head: list[str] = []
    jobs: dict[str, tuple[str, str, bool]] = {}  # job id → its repo, its name, whether it was only cancelled
    for c in check_runs.current(view.get("statusCheckRollup")):
        if not check_runs.is_red(c):
            continue
        outcome = check_runs.outcome(c)
        url, name = str(c.get("detailsUrl") or c.get("targetUrl") or ""), str(c.get("name") or c.get("context") or "")
        head.append(f"- {name}: {url}")
        if m := _JOB_URL.match(url):
            jobs.setdefault(m.group(2), (m.group(1), name, outcome == "CANCELLED"))
    seen: dict[str, int] = {}
    ranked = []
    for job, (slug, name, cancelled) in jobs.items():
        base = name.split(" (")[0]
        ranked.append((cancelled, seen.get(base, 0), slug, job, name))
        seen[base] = seen.get(base, 0) + 1
    logs: list[tuple[str, str]] = []
    for _, _, slug, job, name in sorted(ranked, key=lambda x: x[:2]):
        if len(logs) < MAX_JOB_LOGS and (lines := _job_log(slug, job, cwd, tail)):
            logs.append((f"{name} (job {job}), up to {tail} lines to its last error:",
                         "\n".join(ln[:DETAIL_LINE_CHARS] for ln in lines)))
    failed = sum(not cancelled for cancelled, *_ in ranked)
    if failed and not logs:
        raise LogUnreadable(f"no log could be read for {failed} failed job(s), so no session was started")
    text = "\n".join(head)[:DETAIL_MAX_CHARS // 4]  # the list always survives; the logs share the rest
    room = (DETAIL_MAX_CHARS - len(text)) // max(1, len(logs))
    for title, log in logs:
        text += f"\n\n{title[:DETAIL_LINE_CHARS]}\n{log[-room:]}"
    return untrusted.NOTE + "\n\n" + untrusted.block(text or "(no failed check found)")


def _ci_fix_prompt_detail(detail: str) -> str:
    """Ensure CI failure *detail* interpolated into :data:`CI_FIX` is wrapped in an untrusted fence without
    duplicating :data:`untrusted.NOTE`."""
    text = str(detail or "").strip()
    if not text:
        return ""
    if text.startswith(untrusted.NOTE):
        text = text[len(untrusted.NOTE):].lstrip()
        if not text:
            return ""
    fence_open = f"{untrusted.FENCE}{untrusted.LABEL}\n"
    if text.startswith(fence_open):
        return text
    return untrusted.block(text)


class PrsUnreadable(RuntimeError):
    """``prs.json`` is there but can't be read. Taken for empty, the next save would wipe every PR's attempt counts and
    ``needs_human``, and paid sessions would start over."""


def _load_prs(out: Path) -> dict[str, dict[str, Any]]:
    """The PRs the loop follows: ``prs.json``, plus any PR on a run's line that isn't in it yet. Raises
    :class:`PrsUnreadable` for a file that is there and can't be read."""
    d = out / REPORT_DIR
    try:
        prs = json.loads((d / PRS_NAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        prs = {}
    except (OSError, ValueError) as exc:
        raise PrsUnreadable(f"{d / PRS_NAME} can't be read ({exc}): repair it, or restore it from a backup") from exc
    if not isinstance(prs, dict):
        raise PrsUnreadable(f"{d / PRS_NAME} holds no PRs by URL: repair it, or restore it from a backup")
    for f in sorted(d.glob("*.jsonl")):
        for line in read_text_lenient(f).splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            url = row.get("pr_url")
            if url and url not in prs:
                pick = row.get("pick") or {}
                raw_pr_packs = row.get("pr_packs")
                pr_packs = (
                    [str(x).strip() for x in raw_pr_packs if str(x).strip()]
                    if isinstance(raw_pr_packs, list)
                    else []
                )
                primary_pack = pr_packs[0] if pr_packs else pick.get("id")
                prs[url] = {"pack_id": primary_pack,
                            **({"pack_ids": pr_packs} if len(pr_packs) > 1 else {}),
                            "repo": pick.get("repo"), "checkout": pick.get("checkout"),
                            "branch": row.get("branch"), "model": row.get("model") or "", "fixes": 0, "state": "",
                            "needs_human": False, "box": row.get("box") or "",
                            # its CI fixes run at the effort its session ran at (auditor/effort_trial.py)
                            "effort_arm": row.get("effort_arm") or "", "effort_salt": row.get("effort_salt") or ""}
            elif url and row.get("effort_arm") and "effort_arm" not in prs[url]:
                # an entry saved before entries kept it (the trial's first sessions, 2026-12-24)
                prs[url].update(effort_arm=row["effort_arm"], effort_salt=row.get("effort_salt") or "")
    return prs


def _save_prs(out: Path, prs: dict[str, dict[str, Any]]) -> None:
    (out / REPORT_DIR).mkdir(parents=True, exist_ok=True)
    atomic_write_text(out / REPORT_DIR / PRS_NAME, json.dumps(prs, indent=1, sort_keys=True))


@contextmanager
def _prs_locked(out: Path) -> Iterator[None]:
    """``prs.json``'s write lock: a nightly or day run and the PR scanner (auditor/pr_scanner.py) update it at once."""
    with pr_lease.locked(out / REPORT_DIR / PRS_NAME):  # loop_handoff takes the same one
        yield


_TERMINAL_PR_STATES = frozenset({"merged", "closed"})


def _update_pr(out: Path, url: str, entry: dict[str, Any], *, bump: str = "", most: int | None = None,
               fields: Iterable[str] = ("state", "checked_at", "needs_human")) -> bool:
    """Write *entry*'s *fields* (and one more on its *bump* counter) onto *url*'s line of ``prs.json`` as it is now,
    under its lock, so a pass that read the file earlier never writes back another pass's counts or PRs. *entry* gets
    the counter's new value. ``needs_human`` only ever goes on here (``handed_at`` says when;
    ``loop_handoff.hand_back`` ends it), and a terminal ``state`` (``merged`` or ``closed``) never reverts: a pass that read the PR before another ended or handed it to a person never undoes that.

    With *bump*, the attempt is taken only while the file's count is under *most*, the PR is still open, and no pass
    handed it to a person: else nothing is written, *entry* gets the file's count, ``needs_human`` and terminal
    ``state``, and the answer is False."""
    with _prs_locked(out):
        prs = _load_prs(out)
        cur = prs.setdefault(url, dict(entry))
        terminal = cur.get("state") in _TERMINAL_PR_STATES
        if bump and (terminal or cur.get("needs_human") or (most is not None and int(cur.get(bump) or 0) >= most)):
            entry[bump], entry["needs_human"] = int(cur.get(bump) or 0), bool(cur.get("needs_human"))
            if terminal:
                entry["state"] = cur["state"]
            return False
        for k in fields:
            if k in entry:
                if k == "needs_human":
                    if entry[k] and not (cur.get(k) and cur.get("handed_at")):
                        cur["handed_at"] = datetime.now(UTC).isoformat(timespec="seconds")
                    cur[k] = bool(cur.get(k) or entry[k])
                elif k == "state" and terminal:
                    entry[k] = cur[k]
                else:
                    cur[k] = entry[k]
        if bump:
            cur[bump] = entry[bump] = int(cur.get(bump) or 0) + 1
            # when the attempt was taken: the PR scanner spaces a PR's sessions by it (config/agents.yaml, retry_minutes)
            at = cur["attempt_at"] = entry["attempt_at"] = datetime.now(UTC).isoformat(timespec="seconds")
            # and per kind: a review that follows a CI fix doesn't wait for it
            cur["attempts_at"] = entry["attempts_at"] = {**(cur.get("attempts_at") or {}), bump: at}
        _save_prs(out, prs)
    return True


def set_dev_red(out: Path, url: str, entry: dict[str, Any], checks: list[str]) -> None:
    """Keep on *url*'s line of ``prs.json`` which checks it is parked for (``dev_blocked.waiting``); [] once it isn't."""
    if checks != (entry.get("dev_red") or []):
        entry["dev_red"] = checks
        _update_pr(out, url, entry, fields=("dev_red",))


def _give_back(out: Path, url: str, entry: dict[str, Any], counter: str) -> None:
    """Take back the attempt *entry*'s session took: the provider or the agent box refused it, so nobody tried. When it was taken stays
    (``attempts_at``), so the next one still waits its turn."""
    with _prs_locked(out):
        prs = _load_prs(out)
        cur = prs.setdefault(url, dict(entry))
        cur[counter] = entry[counter] = max(0, int(cur.get(counter) or 0) - 1)
        _save_prs(out, prs)


def branch_worktree(checkout: str | Path, branch: str, *, detached: bool = False) -> Path:
    """The PR branch's worktree beside *checkout*: the one the pick used, or a new one from ``origin/<branch>``.
    *detached* is for a PR an interactive agent opened: that agent may have the branch checked out in a worktree of
    its own, which git allows only once, so the session works at the branch's tip with no local branch."""
    with repo_git_lock(Path(checkout)):
        get = _detached_worktree if detached else _branch_worktree
        return get(Path(checkout), plain_branch(branch))


def _forget_missing(checkout: Path, path: Path) -> None:
    """Drop git's record of a worktree at *path* whose folder is gone: git refuses to add one there again while it is
    kept. Only this path's record, not ``git worktree prune``, which would drop every other missing one too."""
    with suppress(subprocess.CalledProcessError):  # no such record: the usual case
        _git(checkout, "worktree", "remove", "--force", str(path))


def _detached_worktree(checkout: Path, branch: str) -> Path:
    # the hash keeps feat/x and feat-x apart: one folder for both would let one's session reset the other's edits
    name = f"{safe_name(branch.replace('/', '-'), label='branch')}-{hashlib.sha256(branch.encode()).hexdigest()[:8]}"
    path = checkout.parent / f"{checkout.name}-pr-{name}"
    _git(checkout, "fetch", "-q", "origin", branch)
    tip = f"origin/{branch}"
    if not path.exists():
        _forget_missing(checkout, path)
        _git(checkout, "worktree", "add", "-q", "--detach", str(path), tip)
        return path
    if _git(path, "rev-parse", "--abbrev-ref", "HEAD").strip() != "HEAD":
        raise RuntimeError(f"{path} is on a branch, so it isn't this loop's; refusing to move it")
    if (ahead := _git(path, "rev-list", "--count", f"{tip}..HEAD").strip()) != "0":
        raise RuntimeError(f"{path} has {ahead} commit(s) not on {tip}; refusing to move it")
    # a session killed part-way leaves its edits, or a merge it had started: git would refuse the checkout, or the
    # next session would push them as its own
    _git(path, "reset", "-q", "--hard")
    _git(path, "clean", "-q", "-fd")
    _git(path, "checkout", "-q", "--detach", tip)
    return path


def _drop_detached(checkout: Path, path: Path) -> None:
    """Remove a session's detached worktree: what it did is on the PR's branch or was undone, and the stranded sweep's
    prune (auditor/stranded.py) finds a merged PR by the worktree's branch, which this one has none of."""
    try:
        with repo_git_lock(checkout):
            _git(checkout, "worktree", "remove", "--force", str(path))
    except (subprocess.SubprocessError, OSError) as exc:  # the next session on the PR reuses it
        logger.warning("pack-loop: couldn't remove %s: %s", path, exc)


def _branch_worktree(checkout: Path, branch: str) -> Path:
    path = checkout.parent / f"{checkout.name}-pl-{branch.removeprefix(BRANCH_PREFIX)}"
    _git(checkout, "fetch", "-q", "origin", branch)
    if not path.exists():
        _forget_missing(checkout, path)
        # ``-B`` would reset an existing local branch to origin, dropping commits whose
        # worktree is gone. Check the branch out as it is, and refuse when it is ahead.
        try:
            _git(checkout, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")
            exists = True
        except subprocess.CalledProcessError:
            exists = False
        if exists:
            ahead = _git(checkout, "rev-list", "--count", f"origin/{branch}..{branch}").strip()
            if ahead != "0":
                raise RuntimeError(f"{branch} has {ahead} commit(s) not on origin/{branch}; "
                                   "refusing to reset it")
            _git(checkout, "worktree", "add", "-q", str(path), branch)
            _git(path, "merge", "-q", "--ff-only", f"origin/{branch}")
        else:
            _git(checkout, "worktree", "add", "-q", str(path), "-b", branch, f"origin/{branch}")
    else:
        with suppress(subprocess.CalledProcessError):  # none started: the usual case
            _git(path, "merge", "--abort")  # one a killed conflict session left makes every later merge fail
        _git(path, "merge", "-q", "--ff-only", f"origin/{branch}")
    return path


_PR_SLUG = re.compile(r"^https://github\.com/([^/]+/[^/]+)/pull/(\d+)$")


def _gh_labels(cwd: Path, slug: str, number: int, names: list[str]) -> None:
    """Add *names* to PR *number* through ``gh api`` (the same REST call, on gh's own login), each label created with
    its colour and meaning first. Raises when the add fails."""
    for lb in (pr_labels.LABELS[n] for n in names if n in pr_labels.LABELS):
        subprocess.run(["gh", "label", "create", lb.name, "--color", lb.color, "--description", lb.description,
                        "--force", "-R", slug], cwd=cwd, capture_output=True, **LENIENT_TEXT, timeout=60, check=False)
    subprocess.run(["gh", "api", "--method", "POST", f"repos/{slug}/issues/{number}/labels",
                    *[x for n in names for x in ("-f", f"labels[]={n}")]],
                   cwd=cwd, capture_output=True, **LENIENT_TEXT, timeout=60, check=True)


def needs_human(url: str, cwd: Path, why: str, *, reason: str = "", must_label: bool = False) -> None:
    """Hand PR *url* to a person: ``needs-human`` and *reason* (default ``fix-attempts-exhausted``; #1456) through
    the REST API, then a comment saying why. ``gh pr edit --add-label`` exits 1 on these repos and changes nothing,
    so the label never landed while the comment did. A label that can't be put on is logged; the comment still goes.
    With *must_label* it raises :class:`OSError` instead, with no comment: the caller keeps the PR and tries again."""
    from auditor import secret_screen

    reason = reason or pr_labels.FIX_ATTEMPTS_EXHAUSTED
    body = (f"**needs-human** (pack loop CI pass, `{reason}`): {why}\n\nThe loop stops sending fix sessions to this "
            "PR. What has to change, or who has to act, is in the failure above and the last session's result.")
    body = secret_screen.redact(body, where=f"needs-human comment {url}")  # leaves the host (#759 task 3)
    if m := _PR_SLUG.match(url):
        slug, number, names = m.group(1), int(m.group(2)), [pr_labels.NEEDS_HUMAN, reason]
        try:
            from auditor.awaiting_evidence import GitHubHub

            try:
                hub = GitHubHub()
            except RuntimeError:  # no token in the env: the loop's services log in through gh, so label through it
                hub = None
            if hub is None:
                _gh_labels(cwd, slug, number, names)
            else:
                pr_labels.apply(hub, slug, number, add=names)
        except Exception as exc:  # the comment still tells a person; the nightly sweep can't add this one
            if must_label:
                raise OSError(f"couldn't label {url} {pr_labels.NEEDS_HUMAN}: {type(exc).__name__}") from exc
            logger.warning("pack-loop: couldn't label %s needs-human", url, exc_info=True)
    elif must_label:
        raise OSError(f"couldn't label {url} {pr_labels.NEEDS_HUMAN}: not a GitHub PR URL")
    else:
        logger.warning("pack-loop: %s is not a GitHub PR URL; not labelled", url)
    subprocess.run(["gh", "pr", "comment", url, "--body", body], cwd=cwd, capture_output=True, **LENIENT_TEXT,
                   timeout=60, check=False)


def _close_pr_gh(url: str, cwd: Path, body: str) -> bool:
    """Post redacted explanation *body* and close PR *url* via ``gh pr close``. Returns False on error."""
    if not cwd.is_dir():
        return False
    try:
        subprocess.run(
            ["gh", "pr", "close", url, "--comment", body],
            cwd=cwd,
            capture_output=True,
            **LENIENT_TEXT,
            timeout=60,
            check=True,
        )
        return True
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning("pack-loop: couldn't close %s for tier-up: %s", url, exc)
        return False


def _comment_pr_gh(url: str, cwd: Path, body: str) -> bool:
    """Post a redacted comment on PR *url* via ``gh pr comment``. Returns False on error."""
    if not cwd.is_dir():
        return False
    try:
        subprocess.run(
            ["gh", "pr", "comment", url, "--body", body],
            cwd=cwd,
            capture_output=True,
            **LENIENT_TEXT,
            timeout=60,
            check=True,
        )
        return True
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning("pack-loop: couldn't post senior counsel comment on %s: %s", url, exc)
        return False


def _swap_test_failing_to_stale(url: str, cwd: Path) -> bool:
    """Swap ``test-failing`` -> ``evidence-stale`` via REST API (or ``gh api`` fallback) after a fix commit is pushed.
    Never uses ``gh pr edit`` label flags, and logs & tolerates errors without crashing ``ci_pass``."""
    m = _PR_SLUG.match(url)
    if not m:
        logger.warning("pack-loop: %s is not a GitHub PR URL; not swapping test-failing", url)
        return False
    slug, number = m.group(1), int(m.group(2))
    try:
        from auditor.awaiting_evidence import GitHubHub

        try:
            hub = GitHubHub()
        except RuntimeError:
            hub = None
        if hub is not None:
            hub.labels(slug, number, add=[pr_labels.EVIDENCE_STALE], remove=[pr_labels.TEST_FAILING])
            return True
        if not cwd.is_dir():
            return False
        _gh_labels(cwd, slug, number, [pr_labels.EVIDENCE_STALE])
        subprocess.run(
            ["gh", "api", "--method", "DELETE", f"repos/{slug}/issues/{number}/labels/{pr_labels.TEST_FAILING}"],
            cwd=cwd,
            capture_output=True,
            **LENIENT_TEXT,
            timeout=60,
            check=False,
        )
        return True
    except (subprocess.SubprocessError, OSError, urllib.error.URLError, RuntimeError, ValueError) as exc:
        logger.warning("pack-loop: couldn't swap test-failing -> evidence-stale on %s: %s", url, exc, exc_info=True)
        return False


def hand_over_parked(cwd: Path, url: str, why: str) -> None:
    """:func:`needs_human` for ``dev_blocked.release`` and ``pr_scanner`` (a PR parked for another PR): its label must
    go on before the parking label comes off. No try was used up: the cause was found outside the PR, and its wait
    ended."""
    needs_human(url, cwd, why, reason=pr_labels.AGENT_CANT_FIX, must_label=True)


STOPPED = "stopped on request (interrupt)"  # Report.stopped of a run whose *stopping* answered True
PAST_DEADLINE = "the run's deadline passed before its session"  # CiResult.error of a PR ci_pass left for the next pass


def past_deadline(results: Iterable[CiResult]) -> int:
    """How many PRs the run's CI passes left without the session they were due because its deadline had passed."""
    return len({r.url for r in results if r.error == PAST_DEADLINE})


def past_deadline_line(n: int) -> str:
    return (f"CI pass: {n} PR(s) left without a session, because the run's deadline had passed; the next pass or the "
            "hourly PR bots take them")


def _awaiting_evidence_detail(output_dir: Path | None, url: str) -> str:
    """Read the last ``awaiting_evidence.json`` failure detail for *url*, or ``""``."""
    if output_dir is None or not url:
        return ""
    path = Path(output_dir) / "awaiting_evidence.json"
    if not path.exists():
        return ""
    try:
        data = json.loads(read_text_lenient(path))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, Mapping):
        return ""
    for row in reversed(data.get("outcomes") or []):
        if isinstance(row, Mapping) and str(row.get("url") or "") == url:
            if detail := str(row.get("detail") or "").strip():
                return detail[:pre_escalation.MAX_DETAIL_CHARS]
    return ""


def _pr_diff_excerpt(url: str, cwd: Path, branch: str) -> str:
    """Fetch a bounded PR diff excerpt from local git or ``gh pr diff`` for senior counsel; ``""`` when unavailable."""
    if not cwd.is_dir():
        return ""
    try:
        if branch:
            safe_br = plain_branch(branch)
            proc = subprocess.run(
                ["git", "-C", str(cwd), "diff", f"origin/dev...origin/{safe_br}"],
                capture_output=True,
                **LENIENT_TEXT,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout[:pre_escalation.MAX_DIFF_CHARS]
    except (subprocess.SubprocessError, OSError, ValueError):
        pass
    try:
        proc = subprocess.run(
            ["gh", "pr", "diff", url],
            cwd=cwd,
            capture_output=True,
            **LENIENT_TEXT,
            timeout=30,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout[:pre_escalation.MAX_DIFF_CHARS]
    except (subprocess.SubprocessError, OSError):
        pass
    return ""


def pr_state(out: Path, url: str, v: dict[str, Any]) -> str:
    """What the CI pass calls PR *url* as *v* shows it: :func:`ci_state`, ``review`` where only the review is missing,
    ``test_missing`` where evidence tests are missing, ``red`` where ``test-failing`` is on, ``conflict`` where dev
    is to be merged in."""
    st = ci_state(v)
    if st in ("merged", "closed"):
        return st
    names = {str((lb or {}).get("name") or "").lower() for lb in v.get("labels") or []}
    wants_test = (
        pr_labels.TEST_MISSING in names
        and pr_labels.NEEDS_HUMAN not in names
        and pr_labels.HUMAN_ONLY not in names
        and pr_labels.BLOCKED_BY_DEV not in names
        and pr_labels.WAITING_FOR_PR not in names
    )
    test_failing = (
        pr_labels.TEST_FAILING in names
        and pr_labels.NEEDS_HUMAN not in names
        and pr_labels.HUMAN_ONLY not in names
        and pr_labels.BLOCKED_BY_DEV not in names
        and pr_labels.WAITING_FOR_PR not in names
    )
    if (wants_test or test_failing) and v.get("isDraft") and not pr_progress.marked(v):
        reasons = pr_labels.draft_reasons(str(v.get("body") or ""))
        if reasons and reasons != {pr_labels.DRAFT_EVIDENCE}:
            wants_test = False
            test_failing = False
    is_review_only = st == "red" and review_only(v)
    if st == "conflict":
        return "conflict"
    if (st == "red" and not is_review_only) or test_failing:
        return dev_moved.shown(out, url, str(v.get("headRefOid") or ""), "red")
    if wants_test:
        return "test_missing"
    if is_review_only:
        # the review waits for the other checks: a fix after it moves the head and voids its marker
        return "pending" if any(check_runs.pending(c) for c in v.get("statusCheckRollup") or []) else "review"
    # conflict: the merge route refused it until dev is merged in, or dev has its fix
    return dev_moved.shown(out, url, str(v.get("headRefOid") or ""), st)


class Reread(NamedTuple):
    """A PR read again just before it is acted on: its *state* ("" when it couldn't be read) and *view*, and *why*
    nothing may be done to it on the strength of the pass's first reading; "" when that still holds."""
    state: str
    view: dict[str, Any]
    why: str


def reread(out: Path, url: str, was: str, view: Callable[[str], dict[str, Any]]) -> Reread:
    """PR *url*, which the pass read as *was*, as the forge shows it now (one :func:`gh_view`)."""
    try:
        v = view(url)
        st = pr_state(out, url, v)
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        return Reread("", {}, f"it couldn't be read again before its session, so the next pass takes it: {exc}"[:500])
    names = {str((lb or {}).get("name") or "").lower() for lb in v.get("labels") or []}
    parked = names & {pr_labels.WAITING_FOR_PR, pr_labels.BLOCKED_BY_DEV}
    if st != was:
        return Reread(st, v, f"it was {was} when the pass began and is {st} now")
    if parked or pr_labels.handed_off(names):
        return Reread(st, v, "it was parked, or handed to a person, after the pass began")
    return Reread(st, v, "")


def ci_pass(output_dir: Path, *, binary: str, per_pack_usd: float, budget_left: Callable[..., float],
            wait_s: int = 0, model: str | None = None, view: Callable[[str], dict[str, Any]] = gh_view,
            fixer: Callable[..., CiResult] | None = None, sleep: Callable[[float], None] = time.sleep,
            max_fixes: int = MAX_CI_FIXES, sync: Callable[[str], str] | None = None,
            urls: Iterable[str] | None = None, states_only: Iterable[str] | None = None,
            progress: Callable[..., AbstractContextManager[None]] | None = None,
            stopping: Callable[[], bool] = lambda: False, deadline: datetime | None = None,
            senior_llm_fn: pre_escalation.SeniorLlmFn | None = None,
            close_pr: Callable[[str, Path, str], bool] | None = None,
            post_comment: Callable[[str, Path, str], bool] | None = None,
            swap_test_failing: Callable[[str, Path], bool] | None = None,
            routing_cfg: task_routing.RoutingConfig | Mapping[str, Any] | str | Path | None = None) -> list[CiResult]:
    """Look at every open PR the loop follows (only *urls* of them, when given); send one fix session to each red or
    conflicting one. With *states_only*, a PR that now shows another block gets no session (``action`` ``left``): one
    bot of the cleanup crew (:mod:`auditor.pr_scanner`) works one kind.

    A PR's session waits for its repo's mirror sync (*sync*, a :class:`MirrorSync`; a new one when None), so the
    repo's one fetch of the run comes first; when that fails the session still runs (owner, 2026-12-13: it works
    from the PR branch in the working checkout, fetched on its own, never from the mirror), and only the repo's
    packs are skipped.

    Like works on like (owner, 2026-12-17; :mod:`auditor.unblock`): every session, fix or review, runs as the agent
    that opened the PR, on its recorded model (else :data:`UNRECORDED_MODEL`), never another. Where the loop has no unattended
    harness for a fix-loop agent, no interactive agent can take its PR
    either, so it goes to a person (``needs-human``); any other agent without one is left (``action`` ``left``) for
    its author to take through ``GET /audit/work/unblock``. *model* (``pack-loop --model``) picks the packs' sessions
    only, never a PR's. Each session holds the PR's lease (:func:`auditor.pr_lease.claim`), the one interactive
    agents take, so a PR another session holds is passed over (``action`` ``leased``) before anything is written to
    it. A ``needs-human`` label on the forge stops sessions while it stays on the PR.

    A session the agent box refuses to start takes no attempt, and no other boxed session is tried in this pass
    (``action`` ``left``): what refuses one is nearly always the host. ``watchdog.check_refusals`` tells a person.

    Once *stopping* answers True (the run was asked to stop) it waits for no check and starts no session.

    Nor does it once *deadline* (the run's) has passed; a session already running finishes. A PR then due one is
    ``left`` with :data:`PAST_DEADLINE`: no lease, attempt, label or draft mark was taken for it, and its entry in
    ``prs.json`` still says red, so the next pass or the hourly bots pick it up as they would have.

    A red PR whose every red check fails on ``dev``'s head too is parked just before its session would start
    (``dev_blocked.red_on_dev``, ``park``): no lease, attempt or session. ``dev``'s checks are read once per repo and
    pass, and again after a session says ``cant_fix``, since ``dev`` may have moved while it ran. Where they can't be
    read, or the label won't go on, the session runs. So it does on a commit that was parked before: whoever took the
    label off (off the PR that fixes ``dev``, say) wants the PR worked.

    A pass can run for hours, so a PR due a session, or due to be handed to a person, is read once more just before
    (:func:`reread`), ahead of the deadline and ``dev`` checks, which go by that reading. One no longer blocked the
    way the pass first read it, or that can't be read, is ``left``: no session, attempt, lease or label, and
    ``prs.json`` gets its new state. One still blocked that way is worked at its new head, on its new failures."""
    if progress is None:  # a stand-in fixer works no real PR, so it marks none
        progress = (lambda *_a: nullcontext()) if fixer else pr_progress.working
    del model  # a PR's sessions run as its author, whatever model the run's packs were forced onto
    out = Path(output_dir)
    prs = _load_prs(out)
    only = None if urls is None else set(urls)
    kinds = None if states_only is None else set(states_only)
    live = {u: p for u, p in prs.items() if p.get("state") not in ("merged", "closed") and not p.get("needs_human")
            and (only is None or u in only)}
    states: dict[str, tuple[str, dict[str, Any]]] = {}
    wait_until = time.monotonic() + wait_s

    def late() -> bool:
        return deadline is not None and datetime.now(UTC) >= deadline

    while True:
        for url in live:
            if url in states and states[url][0] != "pending":
                continue
            try:
                v = view(url)
                states[url] = (pr_state(out, url, v), v)
            except (subprocess.SubprocessError, OSError, ValueError) as exc:
                states[url] = ("unknown", {"error": str(exc)[:200]})
        if stopping() or late() or time.monotonic() >= wait_until or not any(st == "pending" for st, _ in states.values()):
            break
        sleep(60)
    results = []
    classes = finding_classes(out)
    paid: dict[str, float] = {}  # provider → this pass's own fix sessions, which budget_left can't see yet
    synced = sync if sync is not None else MirrorSync()
    box_down = ""  # why the agent box refused a session in this pass
    dev_broken: dict[str, frozenset[str]] = {}  # GitHub repo → the checks that fail on its dev, as this pass read them

    def room(*provider: str) -> float:
        return budget_left(*provider) - paid.get(provider[0] if provider else ANTHROPIC, 0.0)

    for url, (state, v) in states.items():
        p = live[url]
        p["state"], p["checked_at"] = state, datetime.now(UTC).isoformat(timespec="seconds")
        pr_pack_ids = _pr_packs(p)
        r = CiResult(url=url, pack_id=str(p.get("pack_id")), repo=str(p.get("repo")), state=state)
        if state != "unknown" and pr_labels.BLOCKED_BY_DEV not in {str((lb or {}).get("name") or "").lower()
                                                                   for lb in v.get("labels") or []}:
            set_dev_red(out, url, p, [])  # whoever took the label off
        if pr_labels.handed_off(str((lb or {}).get("name") or "") for lb in v.get("labels") or []):
            # a person (or an agent, by the house rules) handed it over on the forge: no paid session while the label
            # stays. Read again each pass, not kept: a person who takes the label off hands the PR back. A touches-*
            # hold alone holds only the merge (pr_labels.handed_off).
            r.action = "needs_human"
        elif parked := [(by, name) for by, name in ((waiting_pr, pr_labels.WAITING_FOR_PR), (dev_blocked, pr_labels.BLOCKED_BY_DEV))
                        if name in {str((lb or {}).get("name") or "").lower() for lb in v.get("labels") or []}]:
            by, name = parked[0]
            r.action, r.error = "left", f"{name}: it is parked, so no session runs on it ({by.__name__})"
            if kinds is None and state not in _TERMINAL_PR_STATES and not (read := _read_leases(out))[1]:  # one bot's pass leaves it to the conflict bot
                came = by.release(
                    out, [{"url": url, "head": str(v.get("headRefOid") or ""), "lease": read[0].get(url)}],
                    now=datetime.now(UTC), hand_over=partial(hand_over_parked, Path.home()))
                r.error = f"{name}: {came[url]}"[:500] if url in came else r.error
                if by is dev_blocked and url in came and not came[url].startswith("wait"):
                    set_dev_red(out, url, p, [])
        elif kinds is not None and state in COUNTERS and state not in kinds:
            r.action, r.error = "left", f"it is now {state}: another bot's"
        elif state in COUNTERS and stopping():
            r.action, r.error = "left", "the run was asked to stop"
        elif state in COUNTERS and (read := _read_leases(out))[1]:
            r.error = read[1]  # nobody can say who holds the PR, so no session; the pass keeps what it has paid for
        elif state in COUNTERS and (held := read[0].get(url)):
            # an interactive session (or another run) holds it: no session, and nothing written to the forge under it
            r.action, r.error = "leased", f"lease held: {held.get('agent')} holds it until {held.get('until')}"[:500]
        elif state in COUNTERS:
            # reviews, conflicts and CI/evidence fixes count apart; all run as the PR's author (auditor/unblock.py)
            counter = COUNTERS[state]
            most = {"reviews": MAX_REVIEWS, "conflicts": MAX_CONFLICTS}.get(counter, max_fixes)
            has_bonus = state != "review" and pre_escalation.has_retry_grant(out, url)
            effective_most = most + 1 if has_bonus else most
            recorded = str(p.get("model") or "") or UNRECORDED_MODEL
            author = pr_author(p)
            want, _ = pr_lease.unattended_model({"author": author, "model": recorded, "state": state})
            tried_out = int(p.get(counter) or 0) >= effective_most
            nobodys = not want and author.startswith(f"{OUTSIDE_TOOL}:")
            now = reread(out, url, state, view) if tried_out or nobodys else None
            handled_exhausted = False
            if now and now.why:
                handled_exhausted = True  # told below
            elif tried_out:
                why = (f"the pre-merge review is still missing after {p.get(counter)} review attempts"
                       if state == "review" else
                       f"evidence test is still missing after {p.get(counter)} fix attempts"
                       if state == "test_missing" else
                       f"still {state} after {p.get(counter)} fix attempts")
                pr_view = now.view if now is not None else v
                pr_label_names = [str((lb or {}).get("name") or "") for lb in pr_view.get("labels") or []]
                co_path = Path(str(p.get("checkout")))
                close_fn = close_pr or _close_pr_gh
                comment_fn = post_comment or _comment_pr_gh

                def _do_close(body: str) -> bool:
                    return close_fn(url, co_path, body)

                def _forge_state() -> str:
                    return str(view(url).get("state") or "")

                pr_head = str(pr_view.get("headRefOid") or "")
                pr_branch = str(p.get("branch") or pr_view.get("headRefName") or "")
                diag_parts: list[str] = []
                if state == "red":
                    if any(check_runs.is_red(c) for c in check_runs.current(pr_view.get("statusCheckRollup"))):
                        try:
                            diag_parts.append(failure_detail(pr_view, co_path))
                        except (LogUnreadable, subprocess.SubprocessError, OSError):
                            pass
                    if ae_detail := _awaiting_evidence_detail(out, url):
                        diag_parts.append(f"validate_patch failure: {ae_detail}")
                elif state == "conflict":
                    diag_parts.append(dev_moved.problem(out, url, pr_head) or "Merge conflict with origin/dev.")
                else:
                    if ae_detail := _awaiting_evidence_detail(out, url):
                        diag_parts.append(ae_detail)
                if not diag_parts and str(pr_view.get("body") or "").strip():
                    diag_parts.append(str(pr_view.get("body") or ""))
                diag_detail = "\n\n".join(diag_parts)[:pre_escalation.MAX_DETAIL_CHARS]
                diag_diff = _pr_diff_excerpt(url, co_path, pr_branch)

                decision = pre_escalation.evaluate_pre_escalation(
                    out,
                    pr_url=url,
                    head=pr_head,
                    state=state,
                    reason=why,
                    author=author,
                    model=recorded,
                    pack_ids=pr_pack_ids,
                    labels=pr_label_names,
                    diff_excerpt=diag_diff,
                    failure_detail=diag_detail,
                    close_pr_fn=_do_close,
                    pr_state_fn=_forge_state,
                    routing_cfg=routing_cfg,
                    senior_llm_fn=senior_llm_fn,
                )
                if decision.action == "tier_up":
                    r.action = "tier_up"
                    p["state"] = "closed"
                    if decision.not_requeued:
                        r.error = decision.reason[:500]
                    handled_exhausted = True
                elif decision.action == "none":  # not open any more, or nobody can say: told below, or the next pass's
                    r.action, r.error = "left", decision.reason[:500]
                    now = reread(out, url, state, view)
                    handled_exhausted = True
                elif decision.action == "retry_in_family":
                    comment_fn(url, co_path, decision.comment)
                    effective_most = most + 1
                    tried_out = False
                else:
                    r.action = "needs_human"
                    escalate_why = f"{why}\n\nSenior diagnosis: {decision.diagnosis}" if decision.diagnosis else why
                    needs_human(url, co_path, escalate_why)
                    p["needs_human"] = True
                    handled_exhausted = True
            if handled_exhausted:
                pass
            elif nobodys:
                # no interactive agent is ever a fix-loop agent, so nobody could take it: left, it would wait forever
                why = (f"the pack loop has no unattended {'review' if state == 'review' else 'session'} that runs as "
                       f"{author}, and no interactive agent runs as it either, so a person takes it (or runs the "
                       "review and posts its marker)")
                r.action, r.error = "needs_human", why[:500]
                needs_human(url, Path(str(p.get("checkout"))), why, reason=pr_labels.AGENT_UNAVAILABLE)
                p["needs_human"] = True
            elif (can := session_for(out, p, state, classes=classes, per_pack_usd=per_pack_usd, budget_left=room)).action:
                r.action, r.error = can.action, can.why[:500]
            elif box_down and _boxable(want, r.pack_id):
                r.action, r.error = "left", f"the agent box refused a session earlier in this pass: {box_down}"[:500]
            elif can.why:
                r.error = can.why[:500]
            elif (now := (now if now is not None else reread(out, url, state, view))).why:
                pass  # told below
            elif late():  # last, so it is said only of a PR that would have had its session
                r.action, r.error = "left", PAST_DEADLINE
            elif (state == "red" and (head := str(now.view.get("headRefOid") or "")) and p.get("parked_head") != head
                  and (on_dev := dev_blocked.red_on_dev(url, head, known=dev_broken))
                  and dev_blocked.park(url, Path(str(p.get("checkout"))), f"{', '.join(on_dev)[:500]} fails on dev too",
                                       label=_gh_labels)):
                r.action = "left"
                r.error = f"{pr_labels.BLOCKED_BY_DEV}: {', '.join(on_dev)} fails on dev too, so no session was started"[:500]
                set_dev_red(out, url, p, on_dev)
                p["parked_head"] = head
                _update_pr(out, url, p, fields=("parked_head",))
            else:
                v = now.view
                try:
                    lease = pr_lease.claim(out, url, author)
                except pr_lease.Held as exc:  # an interactive session (or another run) has it: no second session
                    r.action, r.error = "leased", f"lease held: {exc}"[:500]
                except (OSError, ValueError) as exc:  # a lease file that can't be read or written holds this PR only
                    logger.exception("pack-loop: couldn't take the lease on %s", url)
                    r.error = f"lease: {type(exc).__name__}: {exc}"[:500]
                else:
                    try:
                        # the attempt counts before it's paid for (no repeat on a crash), against prs.json as it is
                        # now: another pass (the PR scanner beside a nightly run) may have taken the last one, or
                        # handed the PR to a person, since this pass read it
                        if taken := _update_pr(out, url, p, bump=counter, most=effective_most):
                            # the repo's one fetch of the run comes first, as for a pack, but a failed one holds no
                            # PR: its session works from the PR branch in the working checkout, which
                            # branch_worktree fetches on its own
                            synced(r.repo)
                            r.model = want
                            try:
                                kw = {} if fixer else {"output_dir": out}
                                with progress(url, Path(str(p.get("checkout"))), state, v, view):
                                    r = (fixer or fix_pr)(r, p, v, binary=binary, budget_usd=can.cap, model=r.model,
                                                          max_fixes=max_fixes, **kw)
                                _note_followup(out, r, author)
                            except Exception as exc:  # one PR's crash must not end the pass for the others
                                logger.exception("pack-loop: CI fix session for %s failed", url)
                                r.action, r.error = "fix", f"{type(exc).__name__}: {exc}"[:500]
                    finally:
                        try:
                            pr_lease.release(out, url, author, lease["token"])
                        except (OSError, ValueError):  # the lease expires on its own; the pass goes on
                            logger.exception("pack-loop: couldn't release the lease on %s", url)
                    if not taken:
                        r.error = (f"another pass already saw it {p.get('state')}"
                                   if p.get("state") in _TERMINAL_PR_STATES else
                                   "another pass handed it to a person" if p.get("needs_human") else
                                   f"another pass took its last {counter} attempt ({p.get(counter)} of {most})")
                    elif r.untried:
                        _give_back(out, url, p, counter)
                    if r.box_refused:
                        box_down = r.error or "no reason given"
                    spent_on = provider_of(r.model or MODEL)
                    paid[spent_on] = paid.get(spent_on, 0.0) + float(r.cost_usd or 0)
                    outside = ""  # why the cause is outside the PR, by the session's word or by dev's own checks
                    parked_it = False
                    on_dev = []
                    if r.result_line.startswith("RESULT: cant_fix"):
                        dev_broken.clear()  # dev may have moved while the session ran
                    if r.result_line.startswith("RESULT: blocked_by_dev"):
                        outside = (_review_stopped(r) if state == "review" else
                                   r.result_line.removeprefix("RESULT: blocked_by_dev").strip()[:500])
                    elif (r.result_line.startswith("RESULT: cant_fix") and state == "red"
                          and (on_dev := dev_blocked.red_on_dev(url, str(v.get("headRefOid") or ""), known=dev_broken))):
                        said = r.result_line.removeprefix("RESULT: cant_fix").strip(" ,:") if r.turns else ""
                        outside = (f"{', '.join(on_dev)[:250]} fails on dev too"  # no turns: the loop wrote the line
                                   + (f". The session's own words: {said}" if said else ""))[:800]
                    if outside or r.result_line.startswith("RESULT: blocked_by_dev"):
                        if parked_it := dev_blocked.park(url, Path(str(p.get("checkout"))), outside, label=_gh_labels):
                            # nothing in the PR was tried, so the attempt is given back, once a head: a PR let go and
                            # parked again with nothing pushed would otherwise get paid sessions without end
                            set_dev_red(out, url, p, on_dev)
                            head = str(v.get("headRefOid") or "")
                            if not head or p.get("parked_head") != head:
                                _give_back(out, url, p, counter)
                                p["parked_head"] = head
                                _update_pr(out, url, p, fields=("parked_head",))
                    if r.result_line.startswith("RESULT: pushed") and pr_labels.TEST_FAILING in {
                        str((lb or {}).get("name") or "").lower() for lb in v.get("labels") or []
                    }:
                        (swap_test_failing or _swap_test_failing_to_stale)(url, Path(str(p.get("checkout"))))
                    if r.result_line.startswith("RESULT: cant_fix") and not parked_it:
                        # no agent: no session started, and the loop wrote the line itself (fix_pr)
                        why = (f"cant_fix {_review_stopped(r)}" if state == "review" and r.agent else
                               r.result_line.removeprefix("RESULT: ")[:500])
                        needs_human(url, Path(str(p.get("checkout"))), why, reason=pr_labels.AGENT_CANT_FIX)
                        p["needs_human"] = True
                        r.action = "needs_human"
            if now and now.why:
                r.action, r.error = "left", now.why
                if now.state:
                    r.state = p["state"] = now.state
                    p["checked_at"] = datetime.now(UTC).isoformat(timespec="seconds")
        results.append(r)
        _update_pr(out, url, p)
    if n := past_deadline(results):
        logger.warning("pack-loop: %s", past_deadline_line(n))
    return results


def _review_stopped(r: CiResult) -> str:
    """What a PR is told of review session *r* that stopped. The PR may be public and the bug is still there, so the
    session's own words stay in the run log, as the fix loop's do in its trace (:func:`fix_loop.run_review`)."""
    day = (r.started_at or datetime.now(UTC).isoformat())[:10]  # as _append_ci files it
    return ("the pre-merge review found something it can't fix safely here; what it is is in the session's record on the "
            f"audit host (this PR's review line in {REPORT_DIR}/ci-{day}.jsonl, which names its transcript)")


def _note_followup(out: Path, r: CiResult, author: str) -> None:
    """Note the head session *r* left its PR at, for the merge bot to validate as *author*
    (:mod:`auditor.followup_heads`). Called while the session's lease is held, so no other agent's push is read as its
    own. A person takes no lease, so the heads are the ones the session's own clone was at, never GitHub's: a push beside
    the session is no head it left, and a clone that couldn't be read notes nothing. Only the author's own sessions,
    and only one that says it pushed or reviewed. Never raises."""
    try:
        if (r.error or not r.result_line.startswith(("RESULT: pushed", "RESULT: reviewed"))
                or parse_agent(r.agent or session_agent(r.model)) != parse_agent(author)):
            return
        followup_heads.mark(out, r.url, start=r.start_head, head=r.left_head, agent=parse_agent(author))
    except (OSError, ValueError) as exc:
        logger.warning("pack-loop: couldn't note the head %s was left at: %s", r.url, exc)


def _read_leases(out: Path) -> tuple[dict[str, dict[str, Any]], str]:
    """The live PR leases, and why they can't be read (:func:`pr_lease.read_map` raises on a corrupt file) or ""."""
    try:
        return pr_lease.leases(out), ""
    except (OSError, ValueError) as exc:
        logger.exception("pack-loop: couldn't read the PR leases")
        return {}, f"lease: {type(exc).__name__}: {exc}"[:500]


def pr_author(p: dict[str, Any]) -> str:
    """The agent that opened the PR *p* (an entry of ``prs.json``): a registered PR the scanner took on names its
    author; the loop's own PRs are their recorded model's agent (else :data:`UNRECORDED_MODEL`'s)."""
    return str(p.get("author") or "") or session_agent(str(p.get("model") or "") or UNRECORDED_MODEL)


def recorded_author(p: dict[str, Any]) -> str:
    """:func:`pr_author` for a record of who opened *p*: "" where the entry holds neither an
    author nor a model that names an agent, never the guess a session is launched on."""
    if not (p.get("author") or p.get("model")):
        return ""
    try:
        return pr_author(p)
    except ValueError:
        logger.warning("%s PR on %s records a model that names no agent", p.get("repo"), p.get("branch"))
        return ""


def unfunded(model: str, lane: str) -> str:
    """Why outside *model*'s provider can't pay for a session in *lane* now, whatever its night budget says: its key
    isn't set, or its month cap (or the lane's) has no room for one; "" when it can. Asked before a PR's attempt is
    counted: the session would end at $0 with nothing tried."""
    from auditor.spend_ledger import get_ledger

    provider = provider_of(model)
    if provider == providers.LOCAL:
        return local_models.unavailable()
    if not providers.api_key(provider):
        return f"{key_var(provider)} is not set, so {model} can't run"
    if (left := get_ledger().remaining(lane, model)) < OUTSIDE_MIN_SESSION_USD:
        return f"{provider} has ${max(left, 0):.2f} left of its month cap, under one session's minimum"
    return ""


def _fix_cap(model: str, per_pack_usd: float, budget_left: Callable[..., float]) -> float | None:
    """The dollar cap of a CI fix session on *model*, or None when its budget has no room for one: what its provider
    has left tonight, at most *per_pack_usd*, and at least :data:`CLAUDE_MIN_FIX_USD` for a Claude model or
    :data:`OUTSIDE_MIN_SESSION_USD` for an outside one."""
    if provider_of(model) == providers.LOCAL:
        return per_pack_usd  # it costs nothing, so no provider's budget is asked
    if not is_outside(model):
        left, floor = min(per_pack_usd, budget_left()), CLAUDE_MIN_FIX_USD
    else:
        left, floor = min(per_pack_usd, budget_left(provider_of(model))), OUTSIDE_MIN_SESSION_USD
    return left if left >= floor else None


@dataclass(frozen=True)
class PrSession:
    """What a session on a PR would run as, or ``why`` none may start now. ``action`` is the CI pass's word for that."""
    model: str = ""
    cap: float = 0.0
    action: str = ""
    why: str = ""


def session_for(output_dir: Path, p: dict[str, Any], state: str, *, classes: Mapping[str, str], per_pack_usd: float,
                budget_left: Callable[..., float]) -> PrSession:
    """Whether the loop can start a session on PR *p* (an entry of ``prs.json``) in *state* now: a harness that runs as
    its author, no suspension of that agent, its repo or its packs' *classes*, and money for it. :func:`ci_pass` asks it
    before each session, and ``pr_cap.for_loop`` whether waiting for the PR makes sense."""
    author = pr_author(p)
    want, left = pr_lease.unattended_model({"author": author, "model": str(p.get("model") or "") or UNRECORDED_MODEL,
                                            "state": state})
    if not want:
        return PrSession(action="left", why=left)
    for pid in _pr_packs(p) or [str(p.get("pack_id"))]:
        for agent in dict.fromkeys((author, session_agent(want))):
            # the agent fix_pr would run as, in its repo and its pack's class: a suspension there starts nothing
            if sus := suspension.covering(str(p.get("repo")), classes.get(pid) or UNCLASSIFIED, agent, output_dir=output_dir):
                return PrSession(want, action="suspended", why=f"autonomy suspended ({sus['id']}): {sus['reason']}")
    none = f"budget: no {'review' if state == 'review' else 'fix'} session"
    if (cap := _fix_cap(want, per_pack_usd, budget_left)) is None:
        return PrSession(want, why=none)
    if runs_in_fix_loop(want) and (why := unfunded(want, _LANE.get())):
        # not the PR's fault, and it may pass (a new month, a key set): no attempt, so no person for it either
        return PrSession(want, why=f"{none}: {why}")
    return PrSession(want, cap)


def finding_classes(output_dir: Path) -> dict[str, str]:
    """Each pack's finding class, as :func:`session_for` reads them."""
    return {str(e.get("id")): str(e.get("finding_class") or "") for e in work._index_entries(output_dir)}


def _pr_packs(p: Mapping[str, Any]) -> list[str]:
    return list(dict.fromkeys(str(x).strip() for x in [p.get("pack_id"), *(p.get("pack_ids") or ())] if str(x or "").strip()))


def _boxable(model: str, pack_id: str) -> bool:
    """Whether a session on *model* for *pack_id* can run in the agent box: the fix loop and plan billing can't."""
    return harness_for(model) != OUTSIDE_TOOL and billing_for(pack_id) == "api"


def _worktree_head(wt: Path) -> str:
    """The commit *wt* is at, "" when it can't be read. Never for a box's clone once its session ran: git would obey
    the config the session left there (:func:`boxed_head`)."""
    try:
        return _git(wt, "rev-parse", "HEAD").strip()
    except (subprocess.SubprocessError, OSError):
        return ""


def boxed_head(wt: Path, branch: str) -> str:
    """The commit *branch* is at in a box's clone, read as a file and never by git; "" when that file holds no
    commit id. No symlink is followed at any level of the path (``O_NOFOLLOW`` alone guards only the last: a session
    could point ``.git/refs`` elsewhere), and a pipe doesn't block."""
    *dirs, name = (".git", "refs", "heads", *branch.split("/"))
    fds: list[int] = []
    try:
        fds.append(os.open(wt, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY))
        for part in dirs:
            fds.append(os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=fds[-1]))
        fds.append(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fds[-1]))
        got = os.read(fds[-1], 100).strip()
    except OSError:
        return ""
    finally:
        for fd in fds:
            os.close(fd)
    return got.decode("ascii") if re.fullmatch(rb"[0-9a-f]{40}", got) else ""


def fix_pr(r: CiResult, p: dict[str, Any], v: dict[str, Any], *, binary: str, budget_usd: float, model: str,
           max_fixes: int, output_dir: Path | None = None) -> CiResult:
    """One session on the PR's branch to clear its red CI or conflict, or to review it: Claude Code for a Claude model,
    the fix loop (:func:`fix_loop.run_ci_fix`, :func:`fix_loop.run_review`) for an outside one."""
    r.action = "fix"
    r.harness_commit = session_archive.harness_commit()
    r.started_at = datetime.now(UTC).isoformat(timespec="seconds")
    t0 = time.monotonic()
    box: agent_box.Box | None = None
    detached: Path | None = None  # a registered PR's worktree, removed when the session ends
    ran = False  # a session ran in the box: only then can it hold work worth keeping
    finished = False  # the try block ended, or failed in a way it handles: anything else (Ctrl-C) says nothing of the work
    try:
        branch = plain_branch(str(p.get("branch") or v.get("headRefName") or ""))
        r.model = model
        harness = harness_for(model)
        outside = harness == OUTSIDE_TOOL
        r.billing = "api" if outside else billing_for(r.pack_id)  # the billing of the session that opened the PR
        boxable = _boxable(model, r.pack_id)
        if p.get("box") and not (boxable and agent_box.wanted()):
            # a box opened it: its next session runs in a box too, or not at all (#954). cant_fix sends it to a
            # person (ci_pass labels it needs-human) and costs nothing.
            why = ("the fix loop can't run in the agent box yet" if outside else
                   "plan billing can't run in the agent box" if not boxable else "the agent box is off")
            r.result_line = f"RESULT: cant_fix a box opened this PR and {why}, so no session runs on the host"
            r.duration_s = round(time.monotonic() - t0, 1)
            return r
        if not outside and not boxable and agent_box.wanted():
            # the host's setting is at fault, not the PR: the attempt is given back and the refusal alerted on
            raise agent_box.BoxRefused(PLAN_NEEDS_HOST)
        if boxable and agent_box.wanted():
            box = make_pr_box(r.repo, str(p.get("checkout")), r.pack_id, branch)
            r.box, wt = box.name, box.work
        else:
            wt = branch_worktree(str(p.get("checkout")), branch, **(
                {"detached": True} if p.get("source") == "registered" else {}))
            detached = wt if p.get("source") == "registered" else None
        logs_cwd = Path(str(p.get("checkout"))) if box is not None else wt  # gh on the host, never in the clone
        reviewed_head = ""
        if r.state == "review":
            r.action = "review"
            # the commit the reviewer starts on, read before the session: afterwards a boxed clone is the session's
            reviewed_head = _worktree_head(wt)  # "": no row is recorded without it
            prompt = REVIEW.format(repo=r.repo, branch=branch, pr_url=r.url, pack_id=r.pack_id,
                                   attempt=p["reviews"], max_reviews=MAX_REVIEWS)
            detail = ""
        elif r.state == "test_missing":
            if outside:
                # fix_loop builds its own trusted system/user prompt for its file/diff tools; detail carries only
                # untrusted PR metadata (never shell instructions).
                prompt = ""
                detail = str(v.get("body") or "")[:DETAIL_MAX_CHARS]
            else:
                prompt = test_missing_prompt(
                    repo=r.repo,
                    branch=branch,
                    pr_url=r.url,
                    pack_id=r.pack_id,
                    attempt=int(p.get(COUNTERS[r.state]) or 1),
                    max_fixes=max_fixes,
                )
                detail = ""
        else:
            marked = "" if output_dir is None else dev_moved.problem(output_dir, r.url, str(v.get("headRefOid") or ""))
            has_red_checks = any(check_runs.is_red(c) for c in check_runs.current(v.get("statusCheckRollup")))
            label_names = {str((lb or {}).get("name") or "").lower() for lb in v.get("labels") or []}
            if r.state == "conflict":
                problem = marked or "it conflicts with dev."
                detail = ""
            elif pr_labels.TEST_FAILING in label_names and not has_red_checks:
                problem = "validate_patch failed on this PR (labelled test-failing). Failure details:"
                ae_detail = _awaiting_evidence_detail(output_dir, r.url) or "validate_patch reported failing tests on this PR."
                detail = untrusted.NOTE + "\n\n" + untrusted.block(ae_detail)
            else:
                problem = "CI is red. The failed checks and logs:"
                detail = failure_detail(v, logs_cwd)
                if pr_labels.TEST_FAILING in label_names and (ae_detail := _awaiting_evidence_detail(output_dir, r.url)):
                    detail += "\n\n" + untrusted.block(f"validate_patch failure:\n{ae_detail}")
            counter = COUNTERS.get(r.state, "fixes")
            prompt = CI_FIX.format(repo=r.repo, branch=branch, pr_url=r.url, pack_id=r.pack_id,
                                   attempt=p.get(counter) or 1,
                                   max_fixes=MAX_CONFLICTS if counter == "conflicts" else max_fixes, problem=problem,
                                   detail=_ci_fix_prompt_detail(detail))
        if output_dir is not None and r.state in pre_escalation.IN_FAMILY_RETRYABLE_STATES:
            consult = pre_escalation.get_consult(output_dir, r.url)
            if consult is not None and consult.verdict == "retry_in_family" and (consult.diagnosis or consult.fix_hint):
                from auditor import secret_screen

                counsel_raw = f"Root cause: {consult.diagnosis}"
                if consult.fix_hint:
                    counsel_raw += f"\nFix hint: {consult.fix_hint}"
                counsel_safe = secret_screen.redact(counsel_raw, where=f"senior counsel fix_pr {r.url}")
                if outside:
                    detail = (detail + "\n\n" if detail else "") + (
                        "Senior pre-escalation counsel (final in-family retry):\n" + counsel_safe
                    )
                else:
                    prompt += (
                        "\n\nSenior pre-escalation counsel (final in-family retry):\n"
                        + untrusted.NOTE
                        + "\n\n"
                        + untrusted.block(counsel_safe)
                    )
        if box is not None:
            prompt = BOX_NOTE.format(branch=branch) + prompt
        r.agent = agent_for(model, harness)
        r.start_head = boxed_head(wt, branch) if box is not None else _worktree_head(wt)
        # as the PR's own session was dealt, not dealt again: a PR from before the trial, or a registered one
        # (auditor/pr_scanner.py), was dealt none. With the trial ended, every session is at the default.
        if outside and r.state != "review" and REGISTRY.fix_loop_effort:
            r.effort_arm, r.effort_salt = str(p.get("effort_arm") or ""), str(p.get("effort_salt") or "")
        r.effort = effort_trial.sent(r.effort_arm) if outside else EFFORT
        if outside:
            from auditor import fix_loop

            args: dict[str, Any] = {
                "repo": r.repo, "pack_id": r.pack_id, "worktree": wt, "branch": branch, "pr_url": r.url, "model": model,
                "agent": r.agent, "lane": _LANE.get(), "harness_paths": HARNESS_PATHS, "budget_usd": budget_usd,
                "output_dir": output_dir,
                # three bots may fetch dev in one checkout at once, and a lost ref lock would cost the PR an attempt
                "fetch_lock": repo_git_lock(Path(str(p.get("checkout"))))}
            res = (fix_loop.run_review(**args, author=recorded_author(p)) if r.state == "review"
                   else fix_loop.run_ci_fix(**args, state=r.state, detail=detail, effort=r.effort))
        else:
            # Before the call, as in work_one: a raise after the session starts can leave unpushed commits.
            template = (
                REVIEW if r.state == "review"
                else TEST_MISSING_FIX if r.state == "test_missing"
                else CI_FIX
            )
            r.prompt_sha = session_archive.prompt_sha(BOX_NOTE if box is not None else "", template)
            ran = box is not None
            note_kind = (
                "review" if r.state == "review"
                else "test-missing" if r.state == "test_missing"
                else "ci-fix"
            )
            res = run_session(binary, prompt, wt, budget_usd=budget_usd, model=model,
                              note=f"{note_kind}:{r.pack_id}", billing=r.billing,
                              **({"box": box} if box is not None else {}))
            if res.get("box_refused"):
                ran = False
            r.box_refused = bool(res.get("box_fault"))
        r.limited = r.billing == "plan" and usage_limited(res)
        r.refused = provider_refused(res)
        r.unanswered = bool(res.get("unanswered"))
        r.cost_usd = float(res.get("total_cost_usd") or 0)
        if r.refused and not r.cost_usd:  # no turn was answered, so the box holds no work: don't keep one per retry
            ran = False
        r.turns = int(res.get("num_turns") or 0)
        r.result_line = _result_line(res.get("result") or "")
        r.left_head = boxed_head(wt, branch) if box is not None else _worktree_head(wt)
        r.session_id = str(res.get("session_id") or "")
        if r.state == "review" and not outside and r.result_line.startswith("RESULT: reviewed"):
            # the fix loop records its own (fix_loop.run_review); information only, and it never raises
            review_findings.record(output_dir, repo=r.repo, pr_url=r.url, head=reviewed_head, reviewer=r.agent,
                                   source="pack-loop", findings=review_findings.parse(str(res.get("result") or "")),
                                   session=r.session_id, author=recorded_author(p))
        r.token_sha = str(res.get("token_sha") or "")
        if outside:
            r.tokens, r.tools = dict(res.get("tokens") or {}), dict(res.get("tools") or {})
            r.prompt_sha, r.transcript = str(res.get("prompt_sha") or ""), str(res.get("transcript") or "")
            r.served_models = list(res.get("served_models") or [])
        else:
            r.tokens = session_tokens(res)
            path = _session_transcript(box, r.session_id)
            r.tools, r.breaches = session_metrics(path)
            r.served_models = sorted(_model_usage(res))
            r.transcript = session_archive.save_transcript(output_dir, path)
        if res.get("is_error"):
            r.error = str(res.get("result") or "")[:500]
        finished = True
    except (subprocess.SubprocessError, OSError, ValueError, agent_box.BoxRefused) as exc:
        r.error = f"{type(exc).__name__}: {exc}"[:500]
        r.box_refused = isinstance(exc, agent_box.BoxRefused)
        finished = True
    finally:
        if box is not None and ran and not finished and not r.error:
            r.error = "the session was interrupted"
        if box is not None and ran and r.error:  # what it did may not be pushed: kept for a person, as for a pack
            agent_box.keep(box, r.error[:200])
            r.error += f"; agent box kept at {box.dir} ({agent_box.KEPT_HOW})"
        elif box is not None:  # its work is on the PR branch on GitHub; the clone is never read again
            agent_box.discard(box)
        if detached is not None:
            _drop_detached(Path(str(p.get("checkout"))), detached)
    r.duration_s = round(time.monotonic() - t0, 1)
    return r


# ── the loop ─────────────────────────────────────────────────────────────────

# The run logs' appends: a compare run's lanes (auditor/comparison_sample.py) write them from several threads at once.
_LOG_LOCK = threading.Lock()


def _append(output_dir: Path, o: Outcome) -> None:
    d = output_dir / REPORT_DIR
    d.mkdir(parents=True, exist_ok=True)
    row = {**asdict(o), "hit": o.hit}
    with _LOG_LOCK, (d / f"{o.started_at[:10]}.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")
    _error_signatures(output_dir, row)


def _error_signatures(output_dir: Path, row: dict[str, Any]) -> None:
    """Log the session's error signatures and tell the status webhooks of a new one
    (:mod:`auditor.error_signatures`). Never stops the loop."""
    try:
        error_signatures.observe(output_dir, row)
    except Exception:  # a signature not logged costs a notice, never the run
        logger.exception("pack-loop: couldn't log a session's error signatures")


def _append_ci(output_dir: Path, results: list[CiResult]) -> None:
    """One line per CI fix session to ``ci-<date>.jsonl`` (the action record's CI log). A PR the pass only looked
    at ran no session and isn't written. Its own file, so the session tallies of ``<date>.jsonl`` don't change."""
    ran = [r for r in results if r.action != "none" and (r.session_id or r.started_at)]
    if not ran:
        return
    d = output_dir / REPORT_DIR
    d.mkdir(parents=True, exist_ok=True)
    for r in ran:
        day = (r.started_at or datetime.now(UTC).isoformat())[:10]
        row = asdict(r)
        with _LOG_LOCK, (d / f"ci-{day}.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
        _error_signatures(output_dir, {**row, "started_at": row["started_at"] or day})


SKIPS_PREFIX = "skips-"
MAX_SKIP_IDS = 1000  # pack ids kept per (comparison, arm, reason) and run; "n" counts them all


def _append_skips(output_dir: Path, run_started: str, skips: list[dict[str, Any]],
                  room: list[dict[str, Any]] | None = None) -> None:
    """One line per run to ``skips-<date>.jsonl``: per comparison, arm and reason, the picks a comparison dealt that
    the run passed over (``n``, and up to :data:`MAX_SKIP_IDS` of their ids), with the reason (``no_budget``, ``night_budget``, ``month_budget``, ``severity_cap``, ``provider_failing``,
    ``no_credit``, ``offline``, ``model_failing``, ``model_undecided``, ``raised``, ``plan_limited``, ``suspended``, ``not_reached``). Read by ``auditor/comparison_report.py``. Its own file, so the session
    tallies of ``<date>.jsonl`` don't change. *room*: ``Report.room``, on the same line when a model that is down
    opened some."""
    if not skips and not room:
        return
    d = output_dir / REPORT_DIR
    d.mkdir(parents=True, exist_ok=True)
    with _LOG_LOCK, (d / f"{SKIPS_PREFIX}{run_started[:10]}.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"run_started_at": run_started, "skips": skips, **({"room": room} if room else {})}) + "\n")


def skip_preflight(out: Path, rep: Report, pick: Pick, why: str, *, feedback: bool = True) -> None:
    """Log a pick the pre-flight skipped (the run log, the report) and, with *feedback*, say why on the pack."""
    logger.info("pack-loop: pre-flight skipped %s: %s", pick.id, why)
    now = datetime.now(UTC).isoformat(timespec="seconds")
    o = Outcome(pick=pick, started_at=now, ended_at=now, preflight=why, status_after=pick.status)
    rep.preflight.append(o)
    _append(out, o)
    if not feedback:  # a reason about the run (its mirror sync), not the pack
        return
    try:
        pack_preflight.feed_back(out, pick.id, why)
    except (OSError, ValueError) as exc:  # the run log has the reason; feedback is a courtesy to the next reader
        logger.warning("pack-loop: couldn't record pre-flight feedback on %s: %s", pick.id, exc)


def _hold_rule(out: Path, night: str, o: Outcome) -> None:
    """If *o*'s session judged a scanner rule's finding wrong, hold that rule in that repo tonight and list the
    pack on the rule's fix pack (:mod:`auditor.rule_hold`). Never stops the loop."""
    try:
        rule_hold.after_session(out, night, pack_id=o.pick.id, started_at=o.started_at, status_after=o.status_after,
                                agent=o.agent or session_agent(o.model))
    except Exception:  # a hold not recorded costs a session, never the run
        logger.exception("pack-loop: couldn't record a rule hold after %s", o.pick.id)


def _standby_obs_from_row(row: Mapping[str, Any], *, default_ts: str = "") -> dict[str, Any] | None:
    """Extract a compact standby observation from a pack-loop Outcome dict, or None if not a standby attempt."""
    deal = row.get("deal")
    if not isinstance(deal, Mapping) or deal.get("pool") != "standby":
        return None
    if _no_attempt(dict(row)) or bool(row.get("limited")):
        return None
    pick = row.get("pick") if isinstance(row.get("pick"), Mapping) else {}
    task_type = str(deal.get("task_type") or "").strip() or task_routing.classify_task_type(
        kind=str(pick.get("kind") or ""),
        finding_class=str(pick.get("finding_class") or ""),
    )
    tier = str(deal.get("tier") or "").strip().upper() or risk.tier_of(str(pick.get("severity") or ""))
    model = str(row.get("model") or "").strip()
    agent = str(row.get("agent") or deal.get("agent") or (session_agent(model) if model else "")).strip()
    if not (task_type and tier and agent):
        return None
    status_after = str(row.get("status_after") or "").strip().lower()
    pr_url = str(row.get("pr_url") or "").strip()
    is_error = bool(row.get("is_error"))
    error = str(row.get("error") or "")
    hit = status_after == "resolved" or bool(pr_url)
    resolved = status_after == "resolved"
    failed = is_error or bool(error_signatures.without_box_note(error)) or (
        not hit and status_after not in ("resolved", "wontfix", "obsolete")
    )
    raw_ts = str(row.get("ended_at") or row.get("started_at") or "").strip()
    ts = raw_ts if _parse_iso_utc(raw_ts) is not None else default_ts
    return {
        "ts": ts,
        "started_at": str(row.get("started_at") or "").strip(),
        "pack_id": str(pick.get("id") or "").strip(),
        "session_id": str(row.get("session_id") or "").strip(),
        "task_type": task_type,
        "tier": tier,
        "agent": agent,
        "resolved": resolved,
        "failed": failed,
    }


def _parse_iso_utc(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _standby_dedupe_key(obs: Mapping[str, Any]) -> tuple[str, str, str, str] | None:
    started = str(obs.get("started_at") or obs.get("ts") or "").strip()
    sid = str(obs.get("session_id") or "").strip()
    if not started and not sid:
        return None
    return (started, str(obs.get("pack_id") or ""), str(obs.get("agent") or ""), sid)


_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)


def record_routing_outcome(
    output_dir: str | Path,
    entry: Outcome | Mapping[str, Any],
    *,
    routing_cfg: task_routing.RoutingConfig | Mapping[str, Any] | str | Path | None = None,
    thresholds: task_routing.CircuitThresholds | Mapping[str, Any] | None = None,
    harm: bool = False,
) -> task_routing.CircuitState | None:
    """Update the downward-only routing circuit breaker after a ``pool == "standby"`` pack session finishes.

    Reads prior standby outcomes from ``pack_loop/YYYY-MM-DD.jsonl`` and ``pack_loop/routing_standby_outcomes.jsonl``,
    computes ``(consecutive_failures, n_completed, n_resolved)`` for ``(task_type, tier, agent)`` since the last
    human breaker reset, and invokes :func:`auditor.task_routing.evaluate_and_trip`. Returns the updated
    :class:`task_routing.CircuitState`, or ``None`` when *entry* is not a standby attempt.
    """
    row: Mapping[str, Any] = asdict(entry) if isinstance(entry, Outcome) else entry
    obs = _standby_obs_from_row(row, default_ts=utc_now_iso())
    if obs is None:
        return None

    out = Path(output_dir)
    report_dir = out / REPORT_DIR
    report_dir.mkdir(parents=True, exist_ok=True)
    history_path = report_dir / STANDBY_HISTORY_NAME

    resolved_thresholds = thresholds
    if resolved_thresholds is None:
        if routing_cfg is not None:
            resolved_thresholds = _load_task_routing_config(routing_cfg).circuit_breaker
        else:
            try:
                resolved_thresholds = _load_task_routing_config().circuit_breaker
            except task_routing.RoutingConfigError:
                resolved_thresholds = task_routing.CircuitThresholds()

    task_type, tier, agent = obs["task_type"], obs["tier"], obs["agent"]
    with pr_lease.locked(history_path):
        prev_state = task_routing.get_circuit_state(out, task_type=task_type, tier=tier, agent=agent)
        last_reset = task_routing.last_reset(prev_state)
        reset_at = _parse_iso_utc(last_reset) if last_reset else None
        records: list[dict[str, Any]] = []
        key_index: dict[tuple[str, str, str, str], int] = {}

        def upsert_record(item: dict[str, Any]) -> None:
            key = _standby_dedupe_key(item)
            if key is not None:
                if (idx := key_index.get(key)) is not None:
                    records[idx] = item
                    return
                key_index[key] = len(records)
            records.append(item)

        # 1. Load daily pack-loop logs first (chronological order).
        for log_file in sorted(report_dir.glob("*.jsonl")):
            if _DAILY_LOG_RE.match(log_file.name):
                try:
                    lines = read_text_lenient(log_file).splitlines()
                except OSError:
                    continue
                for line in lines:
                    try:
                        parsed = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(parsed, Mapping) and (daily_obs := _standby_obs_from_row(parsed)):
                        upsert_record(daily_obs)

        # 2. Load persisted standby history (covers direct calls and overrides stale daily-log rows).
        persisted_by_key: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        if history_path.exists():
            try:
                hist_lines = read_text_lenient(history_path).splitlines()
            except OSError:
                hist_lines = []
            for line in hist_lines:
                try:
                    parsed = json.loads(line)
                except ValueError:
                    continue
                if isinstance(parsed, dict) and parsed.get("task_type") and parsed.get("tier") and parsed.get("agent"):
                    if (k := _standby_dedupe_key(parsed)) is not None:
                        persisted_by_key[k] = parsed
                    upsert_record(parsed)

        # 3. Upsert and persist the current observation so it overrides any stale earlier row.
        upsert_record(obs)
        cur_key = _standby_dedupe_key(obs)
        if cur_key is None or persisted_by_key.get(cur_key) != obs:
            with history_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(obs) + "\n")

    matching = [
        r for r in records
        if r.get("task_type") == task_type and str(r.get("tier") or "").upper() == tier and r.get("agent") == agent
    ]
    if reset_at is not None:
        filtered: list[dict[str, Any]] = []
        for r in matching:
            obs_ts = _parse_iso_utc(str(r.get("ts") or r.get("started_at") or ""))
            if obs_ts is not None and obs_ts > reset_at:
                filtered.append(r)
        matching = filtered

    matching = [
        r for _, r in sorted(
            enumerate(matching),
            key=lambda pair: (
                _parse_iso_utc(str(pair[1].get("ts") or pair[1].get("started_at") or "")) or _EPOCH_UTC,
                pair[0],
            ),
        )
    ]

    n_completed = len(matching)
    n_resolved = sum(1 for r in matching if r.get("resolved"))
    consecutive_failures = 0
    for r in reversed(matching):
        if r.get("failed"):
            consecutive_failures += 1
        else:
            break

    return task_routing.evaluate_and_trip(
        out,
        task_type=task_type,
        tier=tier,
        agent=agent,
        consecutive_failures=consecutive_failures,
        n_completed=n_completed,
        n_resolved=n_resolved,
        harm=harm,
        thresholds=resolved_thresholds,
        counted_since=last_reset,
    )


def _record_routing_safe(
    out: Path,
    o: Outcome,
    routing_cfg: task_routing.RoutingConfig | Mapping[str, Any] | str | Path | None = None,
) -> None:
    """Invoke :func:`record_routing_outcome` after a session settles without ever stopping the loop."""
    try:
        record_routing_outcome(out, o, routing_cfg=routing_cfg)
    except Exception:
        logger.exception("pack-loop: couldn't evaluate routing circuit breaker after %s", o.pick.id)


class NotStarted(Exception):
    """Raised by a *worker* of :func:`run` before anything is spent: its provider runs no more sessions in this run,
    for *why* (*code* as in the skips log, e.g. ``month_budget``). The pick is passed over, not worked."""

    def __init__(self, code: str, why: str):
        super().__init__(why)
        self.code, self.why = code, why


def _ledger_hold(usd: float) -> Any:
    from auditor.spend_ledger import get_ledger

    return get_ledger().hold(LANE, usd)


def reserving(worker: Callable[..., Any], hold: Callable[[float], Any] | None = None) -> Callable[..., Any]:
    """*worker*, with a Claude session's dollar cap reserved in the spend ledger's ``pack_loop`` lane while it runs.

    Alone, the loop checks the month's ledger lane (``month_left``), then starts the session, and nothing else spends
    in between. With lanes side by side, the fix-loop lanes spend in the same ledger lane during a Claude session,
    so that check alone could let the month pass its cap by what they spent meanwhile. Each fix-loop turn reserves
    its own worst case (``fix_loop``: ``ledger.hold``), atomically, and sees this reservation; a Claude session whose
    cap doesn't fit ends the Claude lane's night (``month_budget``) before anything is spent. A plan-billed session
    isn't money and reserves nothing."""
    from auditor.spend_ledger import BudgetExceeded

    def work(pick: Any, *, budget_usd: float, model: str | None = None, **kw: Any) -> Any:
        taker = kw["handed"].model if kw.get("handed") else ""
        if model or taker:
            routed_model = model or taker
        elif (
            kw.get("routing_cfg") is not None
            or use_task_routing()
            or (kw.get("output_dir") is not None and _needs_escalated_route(kw["output_dir"], pick))
        ):
            routed_model = route(pick, routing_cfg=kw.get("routing_cfg"), output_dir=kw.get("output_dir")).model
        else:
            routed_model = route(pick).model
        if provider_of(routed_model) != ANTHROPIC or billing_for(pick.id) == "plan":
            return worker(pick, budget_usd=budget_usd, model=model, **kw)
        with ExitStack() as stack:
            try:
                stack.enter_context((hold or _ledger_hold)(budget_usd))
            except BudgetExceeded as exc:
                raise NotStarted("month_budget", f"budget: the next session's ${budget_usd:.2f} cap doesn't fit "
                                                 f"what the month has left ({exc})"[:300]) from None
            return worker(pick, budget_usd=budget_usd, model=model, **kw)

    return work


ANOTHER_RUN = "another pack loop is running"


def lane_of(model: str) -> str:
    """The lane a compare run works *model*'s packs in, one session at a time: its provider's, or its own when the
    provider is a router (``Provider.hosted``), whose models are different makers' and share only the account."""
    provider = provider_of(model)
    return model if _is_router(provider) else provider


def _is_router(provider: str) -> bool:
    return provider in BY_ID and BY_ID[provider].hosted


def premint(agents: list[str]) -> None:
    """Each arm's session token, before the lanes start. ``agent_tokens.session_token`` reads, mints and writes the
    session store without a lock, so two lanes minting at once would lose one's entry (an extra live token, never a
    wrong one). A stored token is reused while it has a day left (30-day tokens), so none is minted during the run."""
    from auditor import agent_tokens

    for agent in agents:
        try:
            agent_tokens.session_token(agent)
        except (ValueError, OSError, yaml.YAMLError) as exc:  # the session says so itself when it can't get one
            # the class only: a YAML error from the session store quotes the line it choked on, a raw token
            logger.warning("pack-loop: no session for %s yet: %s", agent, type(exc).__name__)


@dataclass(frozen=True)
class _Flight:
    """A session :func:`run` starts: its pick and route, its (provider, severity), its agent and its dollar cap."""
    pick: Pick
    route: Route | None
    slot: tuple[str, str]
    agent: str
    usd: float
    room: bool = False  # it is one of the provider's *hand_over_room* packs, not of its per-severity cap's
    below: bool = False  # paid from *below_high_usd*, not from the provider's night budget
    coassigned: tuple[Pick, ...] = ()
    blast_radius: blast_radius.BlastRadius | None = None


_SKIP, _STOP = "skip", "stop"


@dataclass(frozen=True)
class _Wait:
    """Only a running session holds the pick back: ask again when one of *provider*'s has ended."""
    provider: str


@dataclass(frozen=True)
class _No:
    """The model may not have the pick tonight, for *why* (*code*: the skips log's). *down*: ``model_outage``'s word when
    its provider or the model itself is really down, so the others may take the pick; "" when the pick waits (a cap, a
    suspension, a budget of ours, sessions that got no answer or failed for other reasons)."""
    code: str
    why: str
    down: str = ""


@contextmanager
def run_lock(output_dir: str | Path) -> Iterator[bool]:
    """The pack loop's one-run-at-a-time lock (``pack_loop/.lock``), held for the block. Yields True when this
    process got it, False when another run holds it."""
    lock_path = Path(output_dir) / REPORT_DIR / ".lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


@contextmanager
def _already_locked() -> Iterator[bool]:
    yield True


def run(output_dir: str | Path, *, api: Api, binary: str, limit: int | None, budget_usd: float, per_pack_usd: float,
        per_severity: dict[str, int] | None = None, provider_budgets: dict[str, float | None] | None = None,
        deadline: datetime | None = None, stale_days: int = STALE_DAYS, severities: list[str] | None = None,
        repos: list[str] | None = None, ids: list[str] | None = None, dry_run: bool = False, model: str | None = None,
        max_misses: int = MAX_CONSECUTIVE_MISSES, recover_map: dict[str, Path] | None = None,
        ci_wait_s: int = CI_WAIT_S, ci_only: bool = False, ci: Callable[..., list[CiResult]] = ci_pass, worker: Callable[..., Outcome] = work_one,
        month_left: Callable[[], float] = lane_left,
        holds: Callable[[str, str], str] | None = None,
        report: Report | None = None, locked: bool = False,
        order: Callable[[list[Pick]], Iterable[Pick]] | None = None, latest: bool = True,
        sync: Callable[[str], str] | None = None, parallel: int = 1, per_provider: int = 1,
        stopping: Callable[[], bool] | None = None, hand_over_room: int = 0,
        below_high_usd: float = 0.0, below_high_session_usd: float | None = None,
        assign: dict[str, str] | None = None, by_lane: bool = False,
        hold: Callable[[float], Any] | None = None,
        routing_cfg: task_routing.RoutingConfig | Mapping[str, Any] | str | Path | None = None,
        mirror_dirs: Mapping[str, Path] | None = None,
        max_coassigned: int | None = None,
        coassign_extra_usd_pct: int | None = None,
        pr_cap: Callable[..., Any] | None = None) -> Report:
    """*limit* caps the sessions of the whole run. *per_severity* caps those of each severity for each model
    provider (``{"anthropic": 20}``: a provider's sessions are counted apart from every other's, and one not named
    has no such cap; None: no such cap at all). A pick whose provider is at its cap for the pick's severity is passed
    over, so the run goes on to the next severity. The provider is that of the model the pick is routed to.
    *hand_over_room*: the packs of each severity a provider may work past that cap once another provider or model is
    down, handed over from it (0: none; a provider with a cap of 0 gets none).

    Money is per provider too. *budget_usd* is what Claude sessions may spend in this run; *provider_budgets* gives
    each outside provider its own (``{"xai": 1.0}``; one not named, or None, runs no session). An outside session's
    cap is what its provider has left tonight (at most *per_pack_usd*), so the provider works packs until less than
    :data:`OUTSIDE_MIN_SESSION_USD` is left and never passes its budget. A provider that reaches its budget, or has
    *max_misses* sessions in a row end without a decision, runs no more sessions in this run; the others go on,
    and take the packs of one that is down (the module's docstring).

    *below_high_usd* is Claude's too, apart from *budget_usd*: only its own MEDIUM and LOW packs may use it, once
    *budget_usd* has no room for the next session, each capped at *below_high_session_usd* (*per_pack_usd* when None).

    *holds* (pack id, status) says why a pick's finding can't hold on dev any more, or "" to run its session:
    :class:`pack_preflight.Preflight` on the configured mirrors unless given.

    *report*: the caller's own :class:`Report` to fill, so what was spent before a raise is still in its hands.

    *locked* says the caller holds :func:`run_lock` and has recovered (this run does neither), *order* hands the
    picks out, and *latest* False leaves ``LATEST.json`` to the caller. A *worker* may raise :class:`NotStarted`.

    **Models side by side**: *assign* (pack id → model; ``pack-loop --assign``) works those packs only, each on the
    model named, as *model* does for one; *by_lane* (a compare run, ``auditor/comparison_sample.py``) works one session
    at a time in each lane (:func:`lane_of`), each lane's packs strictly in order. Either way *parallel* bounds the
    sessions in all, every count and budget below is one for the whole run, and three things differ from the night's:

    * an outside session's cap is its share of what its provider has left, between the sessions that may run beside it
      (never under :data:`OUTSIDE_MIN_SESSION_USD`): with the whole of it, as alone, the first would leave the others none;
    * on a router, *max_misses* sessions in a row without a decision end that **model**. They end the provider only
      when every model of it that still has packs is among those that missed: what they share is then what is failing.
      Counted per provider alone, a good model's decisions would hide a failing one, whose packs have one session each;
    * a session that raises ends its model's night, and the error is raised once the others are done.

    *pr_cap* answers, for a repo and what this run may still spend, whether its open PRs come before new packs
    (``pr_cap.for_loop``): one over the cap has
    its packs below HIGH passed over for the rest of the run (``rep.held_back``), while the CI pass goes on with its PRs.
    One whose PRs couldn't be counted holds nothing back, and the report says so (``rep.cap_unknown``). Not asked for
    packs named by *ids* or *assign*.

    *hold* reserves a Claude session's cap (:func:`reserving`; the ledger's unless given).

    *sync* (a :class:`MirrorSync`, a new one when None) syncs a repo's mirror once a run, before the first session
    there (a pick's, or a PR's in the CI pass): a repo whose sync fails runs no pack session this run, and each of
    its picks is logged as skipped with why, at no cost (its PRs' CI fixes still run). ``rep.mirror_sync`` sums
    those repos up, and a real run (*latest*) sends it to the status webhooks.

    *parallel* sessions run at once, at most *per_provider* of them one provider's (so Grok and Gemini work side by
    side) and never two on one file of a repo. Only the sessions run in threads: every choice, budget and count is made
    here, between them, and a running session's whole cap counts as spent until it ends. Two sessions may share a
    repo: each has its own worktree, and the loop's own git steps on the shared checkout hold :func:`repo_git_lock`,
    the fix loop's push included (a commit, and a push by a Claude session outside the box, don't). The CI passes run
    alone, before and after.

    *stopping*: whether the run was asked to stop. Once it answers True no session starts, the ones running finish and
    are booked, the last CI pass is left to the next run, and the run ends as any other does, saying so."""
    out = Path(output_dir)
    assign = assign or {}
    if assign and (model or ids):
        raise ValueError("assign names each pack's model: it goes with neither model nor ids")
    if free := next((m for m in (model, *assign.values()) if m and is_free_variant(m)), None):
        raise ValueError(f"{free} is a :free variant whose host may keep prompts: only model-taste "
                         "(public repos, chat only) may run it, never pack-loop")
    ids = list(assign) or ids
    abreast = bool(assign) or by_lane  # models side by side: the three differences above

    def forced(pick: Pick) -> str | None:
        """The model a person named for *pick*, if one did: no route is asked then."""
        return model or assign.get(pick.id)

    def _route_pick(pick: Pick) -> Route:
        if routing_cfg is not None or use_task_routing() or _needs_escalated_route(out, pick):
            return route(pick, routing_cfg=routing_cfg, output_dir=out)
        return route(pick)

    models: dict[str, str] = {}  # model_for()'s answers: *abreast* asks for every pick left at each choice

    def model_for(pick: Pick) -> str:
        if pick.id not in models:
            models[pick.id] = forced(pick) or _route_pick(pick).model
        return models[pick.id]

    rep = report if report is not None else Report(started_at=datetime.now(UTC).isoformat(timespec="seconds"))
    if not work._index_entries(out):
        # a wrong output dir reads as an empty queue: say so, rather than "no packs left"
        raise FileNotFoundError(f"no pack index at {out / 'agent_packs' / 'INDEX.json'}: is the output dir right?")
    rep.picks, rep.skipped = select(out, stale_days=stale_days, severities=severities, repos=repos, ids=ids,
                                    routing_cfg=routing_cfg)
    if assign:
        found = {p.id for p in rep.picks} | {x["id"] for x in rep.skipped}
        rep.skipped += [{"id": pid, "repo": "", "why": "not a pack to work: unknown, closed, or an agent or a PR holds it"}
                        for pid in assign if pid not in found]
    if not (ids or model or order or ci_only):
        try:
            if routing_cfg is not None or use_task_routing():
                rep.picks = exclusive_first(rep.picks, routing_cfg=routing_cfg, output_dir=out)
            elif any(_needs_escalated_route(out, p) for p in rep.picks):
                rep.picks = exclusive_first(rep.picks, output_dir=out)
            else:
                rep.picks = exclusive_first(rep.picks)
        except (ValueError, OSError, yaml.YAMLError):  # a broken config: the clean-up and the CI pass still run
            logger.exception("pack-loop: couldn't put the exclusive packs first; the queue stays in work order")
    if dry_run:
        rep.stopped = "dry run"
        return rep
    with run_lock(out) if not locked else _already_locked() as got:
        if not got:
            rep.stopped = ANOTHER_RUN
            return rep
        if not locked:
            rep.recovered = recover(out, api, recover_map if recover_map is not None else checkouts())
            if agent_box.wanted() and (swept := agent_box.sweep(
                    agent_box.load_config(), before=lambda b: session_archive.save_transcript(
                        out, agent_box.only_transcript(b)))):  # a killed run never got to keep its own
                logger.info("pack-loop: removed %d leftover agent box(es): %s", len(swept), ", ".join(swept))
        # The kill switch (#273): a suspension of every scope starts nothing, CI fixes included. Every write a
        # session made would be refused (423) after its model had already been paid for. The run still goes
        # through to its end, so each pick is passed over as suspended and LATEST.json says why the night stopped.
        if halted := suspension.covering(output_dir=out):
            rep.stopped = f"autonomy suspended ({halted['id']}): {halted['reason']}"
            logger.warning("pack-loop: %s; no sessions", rep.stopped)

        # each provider's own budget for the night: Anthropic's is budget_usd, an outside one's comes from
        # provider_budgets (None or 0: it runs no session)
        budgets: dict[str, float] = {k: float(v) for k, v in (provider_budgets or {}).items() if v}
        budgets[ANTHROPIC] = budget_usd
        if any(m and provider_of(m) == providers.LOCAL for m in (model, *assign.values())):
            budgets[providers.LOCAL] = max(per_pack_usd, OUTSIDE_MIN_SESSION_USD)  # a cap it never spends from

        def spent_by(provider: str) -> float:
            """What *provider* spent of its night budget: not what *below_high_usd* paid for."""
            return round(sum(o.cost_usd for o in rep.outcomes
                             if provider_of(o.model or MODEL) == provider and not o.below_high)
                         + sum(c.cost_usd for c in rep.ci if provider_of(c.model or MODEL) == provider), 4)

        def left(provider: str = ANTHROPIC) -> float:
            """What *provider* may still spend tonight; for Anthropic, the month's pack_loop lane if tighter."""
            room = budgets.get(provider, 0.0) - spent_by(provider)
            return min(room, month_left()) if provider == ANTHROPIC else room

        below_cap = per_pack_usd if below_high_session_usd is None else below_high_session_usd

        def below_left() -> float:
            """What is left of *below_high_usd*, the running sessions' caps not taken off."""
            return round(below_high_usd - sum(o.cost_usd for o in rep.outcomes if o.below_high), 4)

        # last run's PRs first: a red PR is closer to done than a new pack
        synced = sync if sync is not None else MirrorSync()
        ci_stop: dict[str, Any] = {"stopping": stopping} if stopping else {}
        if deadline:
            ci_stop["deadline"] = deadline
        if not halted:
            rep.ci += ci(out, binary=binary, per_pack_usd=per_pack_usd, budget_left=left, model=model, sync=synced,
                         **ci_stop)
            _append_ci(out, rep.ci)
        misses: Counter[str] = Counter()  # sessions in a row without a decision, per provider
        faults: Counter[str] = Counter()  # how many of those ended on a server error of the provider's
        ended: dict[str, _No] = {}        # provider, or one model → why it runs no more sessions tonight
        failing: Counter[str] = Counter()  # sessions in a row of one model that its provider's server failed
        model_misses: Counter[str] = Counter()  # *abreast*, on a router: *misses*, per model
        missed: dict[str, set[str]] = {}   # and the models behind its provider's misses in a row
        raised: list[Exception] = []       # *abreast*: what sessions raised, for the end of the run
        spare: list[Pick] = []            # packs whose model is down, for the others once they have done their own
        handing: dict[str, Route] = {}    # those, with their own route
        secure: list[Pick] | None = None  # the run's own security packs, once a handed-over one could go before them
        early: set[str] = set()           # every pick pull() handed out: a security pack ahead of its place, once
        main_out = ""                     # why Claude's night budget has no room, once *below_high_usd* goes on alone
        plan_limited = False
        night = rep.started_at[:10]  # rule holds (auditor/rule_hold.py) last this night
        check = holds if holds is not None else pack_preflight.Preflight(out, night=night)
        hub_cap = getattr(limits, "blast_radius_hub_importers", lambda: blast_radius.DEFAULT_HUB_IMPORTERS)()
        coassign_cap = (
            max_coassigned
            if max_coassigned is not None
            else getattr(limits, "max_coassigned_packs", lambda: blast_radius.DEFAULT_MAX_COASSIGNED_PACKS)()
        )
        extra_pct = (
            coassign_extra_usd_pct
            if coassign_extra_usd_pct is not None
            else getattr(limits, "coassign_extra_pack_usd_pct", lambda: blast_radius.DEFAULT_COASSIGN_EXTRA_PACK_USD_PCT)()
        )
        br_tracker = blast_radius.BlastRadiusTracker(out, mirror_dirs=mirror_dirs, hub_importers=hub_cap)
        ours: Counter[str] = Counter()    # and how many of the misses were our own budget's
        worked: Counter[tuple[str, str]] = Counter()  # sessions per (provider, severity), under per_severity
        roomed: Counter[tuple[str, str]] = Counter()  # and those under hand_over_room
        capped: set[str] = set()
        skips: dict[tuple[str, str, str], dict[str, Any]] = {}  # picks a comparison dealt that were passed over
        suspended: set[str] = set()  # the suspensions that passed over a pick tonight

        def passed_over(pick: Pick, r: Route | None, code: str, why: str) -> None:
            if r is None or not r.comparison:
                return
            g = skips.setdefault((r.comparison, session_agent(r.model), code), {
                "comparison": r.comparison, "agent": session_agent(r.model), "model": r.model, "reason": code,
                "why": why[:200], "n": 0, "packs": []})
            g["n"] += 1
            if len(g["packs"]) < MAX_SKIP_IDS:
                g["packs"].append(pick.id)

        # A router (OpenRouter) no comparison names has a budget for its PRs' sessions, but no pack of this run is its:
        # it is no reason to go on once the others are done, and no model that is down makes room on it. A stopped arm
        # and a comparison that hasn't started deal nothing, so they name none; a fixed sample names its arm only while
        # one of this run's packs is in it, dealt to that arm (a finished sample deals nothing more).
        picks = [] if ci_only else rep.picks
        no_packs = set() if model or assign or ci_only else {p for p in budgets if p in BY_ID and BY_ID[p].hosted}
        if no_packs:
            try:
                today = datetime.now(UTC).date()
                queued = {p.id for p in picks}
                if routing_cfg is not None or use_task_routing():
                    no_packs -= _task_routing_hosted_providers(routing_cfg, today=today, queued=queued)
                else:
                    no_packs -= {provider_of(a.model) for c in comparisons.load() if c.started(today)
                                 for a in c.arms if not a.stopped(today)
                                 and (not c.sample or any(pid in queued and g == a.agent for pid, g in c.sample_ids))}
            except (ValueError, OSError):  # a broken config fails the run at the first pack to route, never before
                logger.exception("pack-loop: couldn't read which providers the comparisons name")
        rank = {p.id: i for i, p in enumerate(picks)}  # the work order
        dealt = iter(order(picks) if order else picks)
        reached: set[str] = set()  # picks the loop has had in hand, worked or passed over
        flying: dict[Future[Outcome], _Flight] = {}  # the sessions running now (*parallel* > 1)
        waiting: list[tuple[Pick, str]] = []  # picks (and their provider) only a running session holds back, in order
        ahead: Pick | None = None  # the pick pull() has looked at and not handed out
        halt = False  # no new session: the run stopped, the ones running finish

        def in_flight(provider: str) -> list[_Flight]:
            return [f for f in flying.values() if f.slot[0] == provider]

        def over() -> bool:
            """Whether no session may start any more: the run was asked to stop, or its deadline passed."""
            if stopping and stopping():
                if rep.stopped != STOPPED:
                    logger.warning("pack-loop: %s; %d running session(s) finish first", STOPPED, len(flying))
                rep.stopped = STOPPED
            elif deadline and datetime.now(UTC) >= deadline:
                rep.stopped = "deadline"
            else:
                return False
            return True

        def end(key: str, no: _No) -> _No:
            """*key* (a provider, or one model) runs no more sessions tonight. The first reason stands, unless a session
            still running then shows that it is down."""
            if key not in ended or no.down and not ended[key].down:
                ended[key] = no
                if no.down:
                    open_room(key)
            return no

        def open_room(key: str) -> None:
            """Say in the run's report that *key*, which is down, opened the others' extra room."""
            to = sorted(p for p in budgets if p not in ended and p not in no_packs and (per_severity or {}).get(p)
                        and not (p == ANTHROPIC and (API_BILLED in ended or main_out)))
            if not hand_over_room or model or not to:
                return
            rep.room.append({"at": datetime.now(UTC).isoformat(timespec="seconds"), "down": key, "code": ended[key].code,
                             "why": ended[key].why[:200], "packs_per_severity": hand_over_room, "providers": to})
            logger.info("pack-loop: %s", room_line(rep.room[-1]))

        def ended_no(m: str, pick: Pick) -> _No | None:
            """Why *m* runs no more sessions tonight on *pick*: its provider's end or its own, one that is down first."""
            keys = [provider_of(m), m]
            if API_BILLED in ended and keys[0] == ANTHROPIC and billing_for(pick.id) != "plan":
                keys.append(API_BILLED)
            nos = [ended[k] for k in keys if k in ended]
            return next((no for no in nos if no.down), nos[0]) if nos else None

        def secure_waits() -> bool:
            """Whether one of the run's own CRITICAL or security packs (no comparison was asked) waits for a session."""
            return any(p.id not in handing and not _route_pick(p).deal.get("tier") for p, _ in waiting)

        def seat(slot: tuple[str, str], roomy: bool) -> tuple[bool, bool] | None:
            """What *slot* (a provider and a severity) has for one more pack: whether from *hand_over_room* (only for a
            *roomy* pack, one from a model that is down, which uses that first), and whether running sessions hold the
            last of it. None: its cap is reached. One count a provider, so two that are down open it once."""
            cap = (per_severity or {}).get(slot[0])
            if cap is None:
                return False, False
            full: tuple[bool, bool] | None = None
            for room, most, done in ((True, hand_over_room if roomy and cap else 0, roomed), (False, cap, worked)):
                if done[slot] + sum(f.slot == slot and f.room == room for f in flying.values()) < most:
                    return room, False
                if done[slot] < most:
                    full = full or (room, True)
            return full

        def hand_over(pick: Pick, r: Route, no: _No) -> _Flight | _Wait | _No | str:
            """*pick*, whose model is down, offered to the others in turn: :func:`admit`'s answer for the first that
            doesn't refuse it, or *no* when nobody is left."""
            tried = {r.model}

            def usable(m: str) -> bool:
                p = provider_of(m)
                return (m not in tried and p in budgets and ended_no(m, pick) is None
                        and seat((p, pick.severity), True) is not None)

            if routing_cfg is not None or use_task_routing():
                while True:
                    hold_fn = None if routing_cfg is not None else arm_hold_code
                    among = [
                        m for m in _task_routing_cell_models(
                            pick, routing_cfg=routing_cfg, output_dir=out, hold=hold_fn
                        )
                        if usable(m)
                    ]
                    try:
                        fb = route_with_task_policy(
                            pick,
                            routing_cfg=routing_cfg,
                            output_dir=out,
                            provider_usable=usable,
                            hold=hold_fn,
                        )
                    except task_routing.NoEligibleModelError:
                        return no
                    taker = fb.model
                    if taker in tried or not usable(taker):
                        return no
                    tried.add(taker)
                    if provider_of(taker) == ANTHROPIC and secure_waits():
                        return _Wait(ANTHROPIC)  # that pack goes first: this one could take its money
                    answer = admit(pick, Route(
                        taker, "handed", f"{pick.severity}: from {r.model}, which is down ({no.why})"[:300],
                        deal=fb.deal,
                        handed={"from": r.model, "comparison": r.comparison, "code": no.code, "reason": no.down,
                                "why": no.why[:200], "among": among or [taker]}))
                    if isinstance(answer, _Flight) and answer.room and answer.route:
                        answer.route.handed["room"] = True
                    if not isinstance(answer, _No):
                        return answer

            while got := next_model(pick, r.deal["tier"], usable):
                taker, among = got
                tried.add(taker)
                if provider_of(taker) == ANTHROPIC and secure_waits():
                    return _Wait(ANTHROPIC)  # that pack goes first: this one could take its money
                answer = admit(pick, Route(
                    taker, "handed", f"{pick.severity}: from {r.model}, which is down ({no.why})"[:300], deal=r.deal,
                    handed={"from": r.model, "comparison": r.comparison, "code": no.code, "reason": no.down,
                            "why": no.why[:200], "among": among}))
                if isinstance(answer, _Flight) and answer.room and answer.route:
                    answer.route.handed["room"] = True
                if not isinstance(answer, _No):
                    return answer
            return no

        def behind_prs(pick: Pick) -> str:
            """Why *pick* waits for its repo's open PRs, or "". Once over, a repo stays so for the run: the CI pass that
            clears them comes after the packs."""
            if pr_cap is None or ids or assign or pick.severity in ("CRITICAL", "HIGH") or pick.raised:
                return ""
            if pick.repo not in rep.held_back:
                gate = pr_cap(pick.repo, per_pack_usd=per_pack_usd, budget_left=left)
                if gate.code == "unknown":
                    rep.cap_unknown.setdefault(pick.repo, gate.why)
                if not gate.capped:
                    return ""
                logger.info("pack-loop: no new pack in %s: %s", pick.repo, gate.why)
                rep.held_back[pick.repo] = {"why": gate.why, "packs": 0}
            rep.held_back[pick.repo]["packs"] += 1
            return str(rep.held_back[pick.repo]["why"])

        def consider(pick: Pick) -> _Flight | _Wait | str:
            """Whether *pick* gets a session now: the flight to start, on its own model or on another when that one is
            down, or _SKIP (passed over), a _Wait (only a running session holds it back) or _STOP (the run stops here)."""
            if stopping and stopping() and over():
                return _STOP
            r = None if forced(pick) else handing.get(pick.id) or _route_pick(pick)
            reached.add(pick.id)
            if r is not None and r.deal.get("no_model_left"):  # a skip, not a session: no provider's miss
                rep.skipped.append({"id": pick.id, "repo": pick.repo, "why": r.why})
                return _SKIP
            if pick.id not in handing and (why := behind_prs(pick)):
                passed_over(pick, r, "open_pr_cap", why)
                return _SKIP
            got = admit(pick, r)
            if isinstance(got, _No) and got.down and r is not None and may_move(pick, r):
                if pick.id not in handing:
                    handing[pick.id] = r
                    spare.append(pick)
                    return _SKIP
                got = hand_over(pick, r, got)
            if isinstance(got, _No):
                own = provider_of(forced(pick) or (r.model if r else MODEL))
                if got.code == "provider_failing" and not got.down and in_flight(own):
                    return _Wait(own)  # one still running may say outright that the provider is down
                passed_over(pick, r, got.code, got.why)
                if assign:  # a person asked for this one by name
                    rep.skipped.append({"id": pick.id, "repo": pick.repo, "why": got.why})
                return _SKIP
            return got

        def to_do(provider: str) -> list[Pick]:
            """The picks of *provider* no session has had yet, and that aren't passed over: held back, or not reached."""
            held_back = {p.id for p, _ in waiting}
            return [p for p in picks if (p.id in held_back or p.id not in reached) and provider_of(model_for(p)) == provider]

        def beside(pick: Pick, provider: str) -> int:
            """How many sessions of *provider* may run at once from here, *pick*'s and the running ones included."""
            mine = [f.pick for f in in_flight(provider)]
            todo = {p.id: p for p in (*mine, pick, *to_do(provider)) if ended_no(model_for(p), p) is None or p in mine}
            return min(parallel, per_provider, len({lane_of(model_for(p)) for p in todo.values()} if by_lane else todo))

        def admit(pick: Pick, r: Route | None) -> _Flight | _Wait | _No | str:
            """Whether the model of *r* may have *pick* now: every check a session passes before it starts."""
            nonlocal main_out
            if halted:
                suspended.add(str(halted["id"]))
                return _No("suspended", f"autonomy suspended ({halted['id']}): {halted['reason']}")
            on = forced(pick) or (r.model if r else MODEL)
            slot = (provider_of(on), pick.severity)
            provider = slot[0]
            if no := ended_no(on, pick):
                return no
            if provider not in budgets:
                return _No("no_budget", f"no night budget for {provider}")
            agent = session_agent(on)
            if sus := suspension.covering(pick.repo, pick.finding_class or UNCLASSIFIED, agent, output_dir=out):
                # a suspension of this repo, class or agent: autonomy.decide answers report for its scope
                logger.info("pack-loop: %s suspended for %s (%s)", pick.id, agent, sus["id"])
                suspended.add(str(sus["id"]))
                return _No("suspended", f"autonomy suspended ({sus['id']}): {sus['reason']}")
            if (place := seat(slot, bool(r and r.handed))) is None:
                cap = (per_severity or {}).get(provider)
                capped.add(f"{provider} {pick.severity or 'unknown'}")
                # this provider has had its share of this severity tonight: on to the next
                return _No("severity_cap", f"{provider} worked its {cap} {pick.severity} packs tonight")
            mine = in_flight(provider)
            if len(mine) >= (1 if provider == providers.LOCAL else per_provider) or any(
                    pick.file_path and f.pick.repo == pick.repo  # a stored path is absolute or repo-relative
                    and any(
                        fp.file_path and work._rel(f.pick.repo, fp.file_path) == work._rel(pick.repo, pick.file_path)
                        for fp in (f.pick, *f.coassigned)
                    )
                    for f in flying.values()):
                return _Wait(provider)  # two sessions on one file would conflict with each other's PR
            room, held_back = place
            if held_back:
                return _Wait(provider)
            # a running session may still spend its whole cap: that much isn't there for another
            held = sum(f.usd for f in mine if not f.below)
            spent = spent_by(provider)
            session_usd = per_pack_usd if provider == ANTHROPIC else min(per_pack_usd, left(provider) - held)
            if abreast and provider != ANTHROPIC and session_usd >= OUTSIDE_MIN_SESSION_USD:
                share = (left(provider) - held) / max(1, beside(pick, provider) - len(mine))
                # whole cents, down: the shares together never pass what is left
                session_usd = min(session_usd, max(OUTSIDE_MIN_SESSION_USD, int(share * 100) / 100))
            if provider != ANTHROPIC and session_usd < OUTSIDE_MIN_SESSION_USD:
                if held:
                    return _Wait(provider)
                return end(provider, _No("night_budget", f"budget: ${spent:.2f} spent of ${budgets[provider]:.2f}, less "
                                         f"than the ${OUTSIDE_MIN_SESSION_USD:.2f} a session needs is left"))
            below = False
            if spent + held + session_usd > budgets[provider]:
                why = f"budget: ${spent:.2f} spent, the next session's ${session_usd:.2f} cap would pass ${budgets[provider]:.2f}"
                may_below = provider == ANTHROPIC and pick.severity in BELOW_HIGH and not (r and r.handed)
                held_below = sum(f.usd for f in mine if f.below)
                if may_below and below_left() - held_below >= below_cap:
                    below, session_usd = True, below_cap
                elif held or (may_below and held_below):
                    return _Wait(provider)
                elif provider == ANTHROPIC and below_left() >= below_cap:
                    main_out = why
                    return _No("night_budget", why)  # this pack waits; Claude's night goes on below HIGH
                else:
                    if provider == ANTHROPIC and below_high_usd:
                        why += f"; below HIGH: ${below_high_usd - below_left():.2f} spent of ${below_high_usd:.2f}"
                    return end(provider, _No("night_budget", why))
            if provider == ANTHROPIC and (month := month_left()) < session_usd:
                if flying:
                    return _Wait(provider)  # what the running sessions reserve in the month's lane comes back when they end
                return end(provider, _No("month_budget", f"budget: the {LANE} lane has ${month:.2f} left this month, "
                                         f"under the next session's ${session_usd:.2f} cap"))
            if over():
                return _STOP
            if why := synced(pick.repo):  # before the pre-flight, which reads the mirror
                skip_preflight(out, rep, pick, why, feedback=False)
                return _SKIP  # nothing spent: not a session, not a miss
            if over():  # again: a repo's first fetch can take minutes
                return _STOP
            pick_br = br_tracker.for_pack(pick.repo, pick.file_path, pick.line)
            if any(
                f.pick.repo == pick.repo
                and f.blast_radius is not None
                and blast_radius.overlaps_open_pr(pick_br, f.blast_radius)
                for f in flying.values()
            ):
                return _Wait(provider)  # semantic/1-hop blast-radius overlap with a running session
            if not ids and (pr_why := br_tracker.open_pr_overlap(pick.repo, pick.id, pick_br)):
                skip_preflight(out, rep, pick, f"open_pr_blast_radius: {pr_why}", feedback=False)
                return _SKIP  # deferred while an open unmerged dev PR touches this blast radius
            if plan_limited and provider == ANTHROPIC and billing_for(pick.id) == "plan":
                # the rest of the plan's would be refused too (not a miss)
                return _No("plan_limited", "the plan refused a session tonight")
            boxed = harness_for(on) != OUTSIDE_TOOL and agent_box.wanted()
            # as select() picks: an unverified pack is free too, and a stale claim is released only once its session starts
            if (pick.status in FREE or pick.stale_claim) and _attempt_closed(out, pick.id) and (
                    why := clear_closed_attempt(pick.checkout, pick.id, boxed=boxed)):
                skip_preflight(out, rep, pick, why, feedback=False)
                return _SKIP  # nothing spent: not a session, not a miss
            if not boxed and (why := worktree_left(pick.checkout, pick.id)):  # a box has a clone of its own
                skip_preflight(out, rep, pick, why, feedback=False)
                return _SKIP  # nothing spent: not a session, not a miss
            if why := check(pick.id, pick.status):
                skip_preflight(out, rep, pick, why)
                return _SKIP  # nothing spent: not a session, not a miss
            if stopping and stopping() and over():  # asked during the pre-flight
                return _STOP

            passengers, bundle_br, final_usd = _bundle_coassigned(
                pick, r, on=on, agent=agent, provider=provider, pick_br=pick_br,
                base_usd=session_usd, below=below, boxed=boxed, held=held, spent=spent,
            )
            return _Flight(pick, r, slot, agent, final_usd, room, below, passengers, bundle_br)

        def _eligible_for_coassign(p: Pick, r_p: Route | None, *, cfg_sec: Any) -> bool:
            """Guardrails 1 & 2: non-RCT/non-trial/non-standby, non-raised, non-CRITICAL, non-sensitive, standard fix kind."""
            if p.severity == "CRITICAL" or p.kind in _SOLO_COASSIGN_KINDS:
                return False
            if p.raised or _needs_escalated_route(out, p):
                return False
            if r_p is not None and (
                r_p.comparison
                or r_p.handed
                or r_p.deal.get("pool") in ("trial", "standby")
                or r_p.deal.get("stigmergic_pre_escalation")
            ):
                return False
            if security_reason(p, cfg=cfg_sec):
                return False
            return True

        def _bundle_coassigned(
            anchor: Pick,
            r_anchor: Route | None,
            *,
            on: str,
            agent: str,
            provider: str,
            pick_br: blast_radius.BlastRadius,
            base_usd: float,
            below: bool,
            boxed: bool,
            held: float,
            spent: float,
        ) -> tuple[tuple[Pick, ...], blast_radius.BlastRadius, float]:
            """Greedily attach up to ``coassign_cap - 1`` coupled same-tier passengers in *anchor.repo*."""
            nonlocal ahead
            if (
                coassign_cap <= 1
                or abreast
                or ids
                or forced(anchor)
                or not pick_br.direct_files
                or not br_tracker.has_mirror(anchor.repo)
                or provider == providers.LOCAL
            ):
                return (), pick_br, base_usd
            cfg_sec = security_cfg()
            if not _eligible_for_coassign(anchor, r_anchor, cfg_sec=cfg_sec):
                return (), pick_br, base_usd

            waiting_ids = {wp.id for wp, _ in waiting}
            held_below = sum(f.usd for f in in_flight(provider) if f.below) if below else 0.0
            chosen: list[Pick] = []
            bundle_br = pick_br
            cur_usd = base_usd

            for cand in picks:
                if len(chosen) >= coassign_cap - 1:
                    break
                if (
                    cand.repo != anchor.repo
                    or cand.id == anchor.id
                    or cand.id in reached
                    or cand.id in early
                    or cand.id in waiting_ids
                    or cand.id in handing
                    or cand.status != "open"
                    or cand.stale_claim
                    or cand.severity != anchor.severity
                ):
                    continue
                if forced(cand):
                    continue
                r_cand = _route_pick(cand)
                if r_cand.model != on or r_cand.deal.get("no_model_left"):
                    continue
                if not _eligible_for_coassign(cand, r_cand, cfg_sec=cfg_sec):
                    continue
                if ended_no(on, cand) is not None:
                    continue
                if suspension.covering(cand.repo, cand.finding_class or UNCLASSIFIED, agent, output_dir=out):
                    continue
                if provider == ANTHROPIC and billing_for(cand.id) != billing_for(anchor.id):
                    continue

                cand_br = br_tracker.for_pack(cand.repo, cand.file_path, cand.line)
                if not blast_radius.couples_for_coassign(bundle_br, cand_br):
                    continue
                if any(
                    f.pick.repo == cand.repo
                    and f.blast_radius is not None
                    and blast_radius.overlaps_open_pr(cand_br, f.blast_radius)
                    for f in flying.values()
                ):
                    continue
                if br_tracker.open_pr_overlap(cand.repo, cand.id, cand_br):
                    continue
                if _attempt_closed(out, cand.id) and clear_closed_attempt(cand.checkout, cand.id, boxed=boxed):
                    continue
                if not boxed and worktree_left(cand.checkout, cand.id):
                    continue
                if check(cand.id, cand.status):
                    continue

                next_k = len(chosen) + 1
                next_usd = round(base_usd * (1.0 + (extra_pct / 100.0) * next_k), 2)
                if below:
                    if below_left() - held_below < next_usd or month_left() < next_usd:
                        break
                elif provider == ANTHROPIC:
                    if spent + held + next_usd > budgets[provider] or month_left() < next_usd:
                        break
                else:
                    avail = left(provider) - held
                    if avail < next_usd:
                        break

                chosen.append(cand)
                bundle_br = bundle_br.union(cand_br)
                cur_usd = next_usd
                reached.add(cand.id)
                early.add(cand.id)
                if ahead is not None and ahead.id == cand.id:
                    ahead = None

            return tuple(chosen), bundle_br, cur_usd

        def settle(f: _Flight, result: Callable[[], Outcome]) -> None:
            """Book a session that ended: its outcome, its provider's spend and misses."""
            nonlocal plan_limited
            pick, provider = f.pick, f.slot[0]
            try:
                o = result()
            except NotStarted as no:  # refused before anything was spent: the provider's night ends, the pick waits
                if no.code == "month_budget" and flying:
                    # only what the running sessions hold of the month's lane is missing, and that can come back
                    # (consider() may have read the lane before the last session held its cap)
                    for wp in reversed((pick, *f.coassigned)):
                        waiting.insert(0, (wp, provider))
                    return
                end(provider, _No(no.code, no.why))
                for cp in f.coassigned:
                    reached.discard(cp.id)
                    early.discard(cp.id)
                if pick.id in handing:  # a taker that can't start it: on to the next
                    spare.insert(0, pick)
                else:
                    passed_over(pick, f.route, no.code, no.why)
                return
            except Exception as exc:
                if not abreast:
                    raise
                logger.exception("pack-loop: the session on %s raised", pick.id)
                raised.append(exc)
                why = f"raised {type(exc).__name__}: {exc}"[:300]
                end(model_for(pick), _No("raised", why))
                passed_over(pick, f.route, "raised", why)
                return
            o.model = o.model or (f.route.model if f.route else forced(pick)) or MODEL  # as its slot: spent_by charges it there
            o.below_high = f.below
            stop = book(o, provider)
            own = None if forced(pick) else handing.get(pick.id) or f.route
            moves = (o.outage in model_outage.AT_ONCE and untouched(o) and may_move(pick, own))
            if moves:
                o.comparison = ""  # not a session of the arm's: the pack is the next model's, or a skip in its log
                o.route_why += "; not counted: refused before any work, so the pack is offered to the others"
            if stop and (stop[0] not in ended or stop[1].down and not ended[stop[0]].down):
                o.ended_night = stop[1].code
            rep.outcomes.append(o)
            if o.pr_url and f.blast_radius is not None:
                recorded_pids = tuple(o.pr_packs) if o.pr_packs else (o.pick.id, *o.coassigned)
                br_tracker.record_opened_pr(o.pick.repo, o.pr_url, recorded_pids, f.blast_radius)
            if not o.taken:
                (roomed if f.room else worked)[f.slot] += 1
            _append(out, o)
            _hold_rule(out, night, o)
            _record_routing_safe(out, o, routing_cfg=routing_cfg)
            if o.limited:
                plan_limited = True
            if stop:
                end(*stop)
            if moves and own is not None:
                handing[pick.id] = own
                # as the session left it: a stale claim it released is not released again
                insort(spare, replace(pick, status=o.status_after, stale_claim=False), key=lambda p: rank[p.id])
                for cp in f.coassigned:
                    handing[cp.id] = _route_pick(cp)
                    insort(spare, cp, key=lambda p: rank[p.id])

        def book(o: Outcome, provider: str) -> tuple[str, _No] | None:
            """Count what *o* says of its provider and its model: the one whose night it ends, and why, or None."""
            if o.limited:
                return None  # a usage refusal says nothing about the pack: not counted as a miss
            if o.taken:
                return None  # no model was asked: it neither adds to a run of misses nor ends one
            if o.outage in AT_ONCE_WHY:
                code, why = AT_ONCE_WHY[o.outage]
                # in a billing trial the plan's half goes on: its sessions need no API credit or key
                key = API_BILLED if provider == ANTHROPIC and billing_mode() == "trial" else provider
                # a cap its owner set is a limit of ours, not an outage: its packs wait for it
                return key, _No(code, f"{o.model}: {why}", o.outage if o.outage in model_outage.AT_ONCE else "")
            # per provider: one provider's failing sessions (its API down, its key refused) end its night, not
            # every other's
            if o.decided:
                for c in (misses, faults, ours):
                    c[provider] = 0
                model_misses[o.model] = 0
                missed.pop(provider, None)
            else:
                misses[provider] += 1
                model_misses[o.model] += 1
                missed.setdefault(provider, set()).add(o.model)
                faults[provider] += o.outage == model_outage.UNAVAILABLE
                ours[provider] += o.outage == model_outage.OUR_BUDGET
            failing[o.model] = failing[o.model] + 1 if o.outage == model_outage.UNAVAILABLE else 0
            n = misses[provider]
            alone = abreast and _is_router(provider)  # its models fail apart
            if n >= max_misses and not (alone and {
                    m for p in (*to_do(provider), *(f.pick for f in in_flight(provider)))
                    if (m := model_for(p)) not in ended} - missed[provider]):
                why = f"{n} sessions in a row ended without a decision"
                if ours[provider]:
                    return provider, _No("month_budget", f"{why}, {ours[provider]} of them for our own budget")
                # down only if every one of them ended on its server's error; else it may be the packs, the host or our
                # network
                down = faults[provider] >= n
                return provider, _No("provider_failing", why + (", on the provider's errors" if down else ""),
                                     model_outage.UNAVAILABLE if down else "")
            def apart() -> None:
                """Its model ends alone: its misses say nothing of the router's others, which start their count anew."""
                for c in (misses, faults, ours):
                    c[provider] = 0
                missed.pop(provider, None)

            if failing[o.model] >= max_misses:  # while its provider's other models are answered
                if alone:
                    apart()
                return o.model, _No("model_failing", f"{o.model}: {failing[o.model]} sessions in a row ended on the "
                                    "provider's errors", model_outage.UNAVAILABLE)
            if alone and model_misses[o.model] >= max_misses:
                apart()
                return o.model, _No("model_undecided", f"{o.model}: {model_misses[o.model]} sessions in a row ended "
                                    "without a decision")
            return None

        def land(futures: Iterable[Future[Outcome]]) -> None:
            for fut in list(futures):
                settle(flying.pop(fut), fut.result)

        def pull() -> Pick | None:
            """The next pick in order, or one of *spare* when it is due: an urgent one before the first pick below HIGH,
            the rest when every pick has been looked at. The run's own security packs go before any of them, so a model
            that is down never costs one its session."""
            nonlocal ahead, secure
            ahead = ahead or next((p for p in dealt if p.id not in early), None)
            if ahead is None or ahead.severity not in URGENT:
                due = next((p for p in spare if ahead is None or p.severity in URGENT), None)
                if due is not None:
                    if ahead is not None:
                        if secure is None:
                            cfg = security_cfg()
                            secure = [p for p in picks if p.id not in reached and security_reason(p, cfg=cfg)]
                        secure = [p for p in secure if p.id not in early]  # one may have come up in its place since
                        if secure:
                            early.add(secure[0].id)
                            ahead = None if ahead.id == secure[0].id else ahead
                            return secure.pop(0)
                    spare.remove(due)
                    return due
            pick, ahead = ahead, None
            if pick is not None:
                early.add(pick.id)
            return pick

        def start_next(pool: ThreadPoolExecutor | None) -> bool:
            """Start the first pick that can run now, the held-back ones first. False: none can (or *halt*)."""
            nonlocal halt
            i = 0
            busy = {lane_of(model_for(f.pick)) for f in flying.values()} if by_lane else set()
            while True:
                held_back = i < len(waiting)
                if held_back:
                    pick, provider = waiting[i]
                    if len(in_flight(provider)) >= per_provider:
                        i += 1
                        continue
                else:
                    nxt = pull()
                    if nxt is None:
                        return False
                    pick = nxt
                    provider = provider_of(model_for(pick)) if flying else ""
                if by_lane and lane_of(model_for(pick)) in busy:  # its lane has a session, or an earlier pack waiting
                    if not held_back:
                        waiting.append((pick, provider))
                    i += 1
                    continue
                full = limit is not None and sum(not o.taken for o in rep.outcomes) + len(flying) >= limit
                got: _Flight | _Wait | str = _Wait(provider)
                if full and not flying:
                    rep.stopped = f"limit of {limit} packs"
                    got = _STOP
                elif all(p in ended or p in no_packs for p in budgets):
                    got = _STOP  # every provider with a budget is done: no pick left could run
                elif not full:
                    got = consider(pick)
                if isinstance(got, _Wait) or got == _STOP:
                    provider = got.provider if isinstance(got, _Wait) else provider
                    if held_back:
                        waiting[i] = (pick, provider)
                    else:
                        waiting.append((pick, provider))
                    if got == _STOP:
                        halt = True
                    if got == _STOP or full:
                        return False
                    if by_lane:
                        busy.add(lane_of(model_for(pick)))
                    i += 1
                    continue
                if held_back:
                    del waiting[i]
                if not isinstance(got, _Flight):
                    continue
                logger.info(
                    "pack-loop: %s %s %s%s",
                    pick.severity,
                    pick.repo,
                    pick.id,
                    f" (+coassigned: {','.join(p.id for p in got.coassigned)})" if got.coassigned else "",
                )
                start = partial(session, pick, api=api, output_dir=out, binary=binary, budget_usd=got.usd,
                                stale_days=stale_days, model=forced(pick),
                                **({"handed": got.route} if got.route and got.route.handed else {}),
                                **({"routing_cfg": routing_cfg} if routing_cfg is not None else {}),
                                **({"coassigned": got.coassigned} if got.coassigned else {}))
                if pool is None:
                    settle(got, start)
                else:
                    premint([got.agent])  # here, one at a time: the session store has no lock
                    flying[pool.submit(copy_context().run, start)] = got
                return True

        session = worker
        pool = None
        if parallel > 1:
            # a Claude session's cap, held in the month's lane
            session = reserving(worker, hold) if hold else reserving(worker)
            pool = ThreadPoolExecutor(max_workers=parallel, thread_name_prefix="pack-loop")
        try:
            while True:
                while not halt and len(flying) < parallel and start_next(pool):
                    pass
                if not flying:
                    break
                land(wait(flying, return_when=FIRST_COMPLETED).done)
        finally:
            if pool is not None:
                # also when a session raised, or Ctrl-C: the others finish, and what they spent is booked
                pool.shutdown(wait=True)
                for fut in list(flying):
                    f = flying.pop(fut)
                    try:
                        settle(f, fut.result)
                    except Exception:  # the first error is the one raised
                        logger.exception("pack-loop: the session on %s failed as the run stopped", f.pick.id)
            spare += [p for p, _ in waiting if p.id in handing]
            reached.difference_update(p.id for p, _ in waiting if p.id not in handing)
            close = getattr(dealt, "close", None)
            if close is not None:
                close()  # an order holding a pick (a lane's repo) lets it go, also when a session raises
        stop = rep.stopped or "every provider with a budget is done"
        for pick in spare:  # the run stopped before the others had room for them
            own = handing[pick.id]
            if no := ended_no(own.model, pick):
                passed_over(pick, own, no.code, no.why)
        for pick in (p for p in picks if p.id not in reached):
            if assign:
                rep.skipped.append({"id": pick.id, "repo": pick.repo, "why": f"the run stopped first: {stop}"})
            elif not model:
                passed_over(pick, _route_pick(pick), "not_reached", f"the run stopped first: {stop}")
        _append_skips(out, rep.started_at, list(skips.values()), rep.room)
        rep.ended = {k: no.why for k, no in ended.items()}
        for p in sorted({c.split()[0] for c in capped} - set(rep.ended)):
            rep.ended[p] = f"per-severity limit reached ({', '.join(sorted(c for c in capped if c.split()[0] == p))})"
        if not rep.stopped:
            whys = [ended[ANTHROPIC].why] if ANTHROPIC in ended else [main_out] if main_out else []
            whys += [f"{p}: {ended[p].why}" for p in sorted(ended) if p in budgets and p != ANTHROPIC]
            rep.stopped = ("CI pass only" if ci_only else "; ".join(whys) if whys else
                           f"per-severity limit reached ({', '.join(sorted(capped))})" if capped else
                           "no packs left to try")
            aside = [k for k in sorted(ended) if k not in budgets]  # a model, or one billing: not why
            for what, keys in (("down meanwhile", [k for k in aside if ended[k].down]),
                               ("ended early", [k for k in aside if not ended[k].down])):
                if keys:
                    rep.stopped += f"; {what}: {'; '.join(ended[k].why for k in keys)}"
            if suspended:
                rep.stopped += f"; passed over under autonomy suspension ({', '.join(sorted(suspended))})"
        if not halted and not (stopping and stopping()) and any(o.pr_url for o in rep.outcomes):  # this run's PRs, once their checks finish (waiting costs nothing)
            late = ci(out, binary=binary, per_pack_usd=per_pack_usd, budget_left=left, model=model, wait_s=ci_wait_s,
                      sync=synced, **ci_stop)
            rep.ci += late
            _append_ci(out, late)
        rep.mirror_sync = mirror_sync_summary(getattr(synced, "failed", {}),
                                              ((o.pick.repo, o.preflight) for o in rep.preflight))
    if latest:
        write_latest(out, rep)
        publish_mirror_sync(out, rep)
    if raised:
        raise raised[0]
    return rep


def write_latest(output_dir: Path, rep: Report) -> None:
    atomic_write_text(output_dir / REPORT_DIR / "LATEST.json",
                      json.dumps({**asdict(rep), "spent": rep.spent, "ci_left_past_deadline": past_deadline(rep.ci)},
                                 indent=1, default=str))


def _safe_why(why: str) -> str:
    """A skip reason as a page may show it: a ``mirror_sync:`` one from before the cause was recorded held git's
    output, so it is shown as its cause and what to do."""
    return mirror_sync_reason(mirror_sync_cause(why)) if why.startswith(f"{MIRROR_SYNC}:") else why


def status(output_dir: str | Path, *, days: int = 14, now: datetime | None = None) -> dict[str, Any]:
    """The work page's panel (``GET /audit/pack-loop.json``): the last run, and each recent day's sessions.

    ``last`` is ``LATEST.json`` cut to what the panel shows; ``days`` sums the per-pack lines of the last *days* days,
    newest first, so a night that never ran shows as a gap rather than a zero."""
    d = Path(output_dir) / REPORT_DIR
    last = None
    try:
        rep = json.loads((d / "LATEST.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        rep = None
    if isinstance(rep, dict):
        last = {
            "started_at": rep.get("started_at"), "stopped": rep.get("stopped") or "", "spent": rep.get("spent") or 0,
            "eligible": len(rep.get("picks") or []),
            "preflight": [{"id": (o.get("pick") or {}).get("id"), "repo": (o.get("pick") or {}).get("repo"),
                           "why": _safe_why(str(o.get("preflight") or ""))} for o in rep.get("preflight") or []],
            "outcomes": [{
                "id": (o.get("pick") or {}).get("id"), "repo": (o.get("pick") or {}).get("repo"),
                "severity": (o.get("pick") or {}).get("severity"), "title": (o.get("pick") or {}).get("title"),
                "model": o.get("model") or "", "tier": o.get("tier") or "", "billing": o.get("billing") or "api",
                "status_after": o.get("status_after") or "", "cost_usd": o.get("cost_usd") or 0,
                "minutes": round((o.get("duration_s") or 0) / 60, 1), "pr_url": o.get("pr_url") or "",
                "result": _result_line(o.get("result_line") or ""), "breaches": o.get("breaches") or [],
            } for o in rep.get("outcomes") or []],
            "ci": [{"url": c.get("url"), "state": c.get("state"), "action": c.get("action"),
                    "cost_usd": c.get("cost_usd") or 0} for c in rep.get("ci") or [] if c.get("action") != "none"],
            "held_back": [{"repo": repo, "why": str(h.get("why") or ""), "packs": int(h.get("packs") or 0)}
                          for repo, h in sorted((rep.get("held_back") or {}).items())],
            "cap_unknown": [{"repo": repo, "why": str(why)} for repo, why in sorted((rep.get("cap_unknown") or {}).items())],
        }
    today = (now or datetime.now(UTC)).date()
    per_day = []
    for i in range(days):
        day = (today - timedelta(days=i)).isoformat()
        try:
            lines = read_text_lenient(d / f"{day}.jsonl").splitlines()
        except OSError:
            continue
        rows, preflight = [], 0
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("preflight"):
                preflight += 1  # skipped before a session: not an attempt, nothing spent
            else:
                rows.append(row)
        ran = [r for r in rows if r.get("cost_usd")]
        per_day.append({**_tally(ran), "date": day, "preflight_skipped": preflight,
                        "by_model": {m: _tally([r for r in ran if (r.get("model") or UNRECORDED_MODEL) == m])
                                     for m in sorted({r.get("model") or UNRECORDED_MODEL for r in ran})},
                        "by_billing": {b: _billing_tally([r for r in rows if (r.get("billing") or "api") == b])
                                       for b in sorted({r.get("billing") or "api" for r in rows})}})
    return {"last": last, "days": per_day}


def _billing_tally(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The billing trial's view: _tally plus usage refusals, errors and minutes per session (lines with no
    billing ran before the trial: api). A plan line's spend is Claude Code's estimate, not money."""
    ran = [r for r in rows if r.get("cost_usd")]
    mins = [float(r.get("duration_s") or 0) / 60 for r in rows if not r.get("limited")]
    return {**_tally(ran), "attempts": len(rows), "limited": sum(bool(r.get("limited")) for r in rows),
            "errors": sum(bool(r.get("is_error")) for r in rows),
            "mean_min": round(sum(mins) / len(mins), 1) if mins else None}


def _tally(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Sessions, spend, resolves and PRs of some pack-loop lines (a line with no model ran before tiers: Opus)."""
    return {"sessions": len(rows), "spent": round(sum(r["cost_usd"] for r in rows), 2),
            "resolved": sum(r.get("status_after") == "resolved" for r in rows),
            "prs": sum(bool(r.get("pr_url")) for r in rows)}


def room_line(r: dict[str, Any]) -> str:
    """One :attr:`Report.room` entry in words."""
    return (f"room for up to {r['packs_per_severity']} more packs a severity on {', '.join(r['providers'])}, handed over "
            f"from {r['down']}, which is down ({r['why']})")


def render(rep: Report, *, show: int = 15, assign: dict[str, str] | None = None) -> str:
    """*rep* in words. *assign*: the run's, whose packs are listed with the model a person named and, if one had no
    session, why."""
    assign = assign or {}
    lines = [f"Pack loop · {len(rep.picks)} packs eligible, {len(rep.skipped)} skipped · stopped: {rep.stopped}"]
    if rep.preflight:
        lines.append(f"Pre-flight skipped {len(rep.preflight)} (no session: the finding can't hold on dev, its "
                     "rule is held tonight, its repo's mirror couldn't sync, or an earlier session's work is in the way):")
        lines += [f"  {o.pick.severity:8} {o.pick.id}: {o.preflight[:140]}" for o in rep.preflight[:show]]
    if rep.mirror_sync:
        lines.append(mirror_sync_line(rep.mirror_sync) + ":")
        lines += mirror_sync_rows(rep.mirror_sync)
    lines += [f"Opened {room_line(r)}" for r in rep.room]
    lines += [f"No new pack below HIGH in {repo}: {h['why']} ({h['packs']} passed over)"
              for repo, h in sorted(rep.held_back.items())]
    lines += [f"Open PRs not counted in {repo}: {why}" for repo, why in sorted(rep.cap_unknown.items())]
    if rep.outcomes:
        taken = sum(o.taken for o in rep.outcomes)
        if taken:
            lines.append(f"Hand-off refused {taken} (claimed or closed by another session since the picks were read)")
        lines.append(f"Worked {len(rep.outcomes) - taken}, hits {sum(o.hit for o in rep.outcomes)}, spent ${rep.spent:.2f}")
        if below := [o.cost_usd for o in rep.outcomes if o.below_high]:
            lines.append(f"  of these {len(below)} for ${sum(below):.2f} on Claude's budget below HIGH")
        for o in rep.outcomes:
            lines.append(f"  {o.pick.severity:8} {o.pick.id} [{o.model or MODEL}]: ${o.cost_usd:.2f} · {o.turns} turns · "
                         f"{o.duration_s / 60:.0f} min · {o.status_after or '?'} {o.pr_url} {o.error[:80]}")
            if o.handed:
                lines.append(f"      handed over from {o.handed.get('from')}: {o.handed.get('why')}"
                             + (" (extra room)" if o.handed.get("room") else ""))
            lines += [f"      breach: {b}" for b in o.breaches]
    if rep.ci:
        lines.append("CI pass: " + ", ".join(f"{s} {sum(c.state == s for c in rep.ci)}"
                                             for s in dict.fromkeys(c.state for c in rep.ci)))
        if n := past_deadline(rep.ci):
            lines.append(past_deadline_line(n))
        for c in rep.ci:
            if c.action != "none" or c.error:
                lines.append(f"  {c.state:8} {c.url}: {c.action}{f' [{c.model}]' if c.model else ''} ${c.cost_usd:.2f} "
                             f"{c.result_line[:80]} {c.error[:80]}")
                lines += [f"      breach: {b}" for b in c.breaches]
    lines += [f"  no session for {s['id']} [{assign[s['id']]}]: {s['why']}" for s in rep.skipped if s["id"] in assign]
    if not rep.outcomes:
        for p in rep.picks[:show]:
            r = Route(m, "forced", "--assign") if (m := assign.get(p.id)) else route(p)
            lines.append(f"  {p.severity:8} {p.repo:18} {p.id}{' (stale claim)' if p.stale_claim else ''} "
                         f"→ {r.model} ({r.why[:40]}) — {p.title[:70]}")
        if len(rep.picks) > show:
            lines.append(f"  … {len(rep.picks) - show} more")
    return "\n".join(lines)


def preflight(binary: str) -> str:
    """The binary's version line, or an error that names it: a missing or broken binary fails the run at once,
    not one pick at a time. (An editor-bundled binary moves with every extension update.)"""
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, **LENIENT_TEXT, timeout=30, check=True).stdout
    except (subprocess.SubprocessError, OSError) as exc:
        raise RuntimeError(f"pack-loop: Claude Code binary {binary!r} doesn't run ({exc}); "
                           "set AI_AUDIT_PACK_LOOP_CLAUDE or --claude") from exc
    return out.strip()


def default_binary() -> str:
    return os.getenv("AI_AUDIT_PACK_LOOP_CLAUDE", "claude")
