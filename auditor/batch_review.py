"""Pre-fill the review cache, through the providers' batch APIs where they have one (50% price).

Used by `ai-audit repo-run --batch`: every uncached unit across all repos is submitted as one
or more batches; results land in the ReviewCache, so the normal per-unit pass that follows
(run cache-only) is all cache hits. Batch ids are recorded in the cache DB, so if this process
dies mid-wait the next run harvests the finished batch instead of paying again.

Each request carries 1-hour prompt-cache breakpoints after the ecosystem overview and the
repo briefing (LLMClient.build_prompt_blocks), and requests go in grouped by repo.

Spend: requests are priced up front and trimmed to what the `audit_batch` lane has left this
budget month (security-relevant units first); actual usage is recorded in the spend ledger.

Churning files wait: a file changed by at least ``CHURN_MIN_CHANGES`` first-parent commits on the mirror's HEAD in
the last ``CHURN_WINDOW_H`` hours, the latest within ``CHURN_RECENT_H``, is likely to change again, so its uncached
units are left for a later night instead of being reviewed today and again tomorrow. A file changed once is reviewed
the next night as before. A file is deferred for at most ``MAX_DEFER_DAYS`` from its first deferral (state in
``churn_deferred.json`` beside the review cache), so code that never settles is still reviewed. A deferred unit is a
cache miss in the cache-only pass that follows, so its file counts as unreviewed, never as clean.
``AI_AUDIT_BATCH_DEFER_CHURN=0`` turns this off.

The review may be shared between the models of a mix (``jobs.batch_review`` in ``config/models.yaml``, #1636). Each
uncached unit is dealt to one of them (``auditor/job_models.py``) and the deal is recorded with its review key
(``ReviewCache.add_deals``, sent or not; ``add_deal_nights`` says how each night ended for it). Claude models get a Message Batch each, Google's a Gemini batch each, xAI's one call per
unit (``auditor/outside_models.py``). A model that is out of budget, has no key or fails leaves its units for a later
night, and no other model takes them: that would pick the comparison's units by which model was down. Security-relevant
units still go first, then the order is the unit's hash, and each budget is cut at the first unit that doesn't fit, so
no model gets the cheap ones. An outside batch still running after ``scan.outside_batch_max_wait_s`` is read the next
night, and its units are not sent again while it runs.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from auditor import job_models, limits, outside_models, review_arms
from auditor.chunker import extract_code_units
from auditor.config import RepoConfig
from auditor.contracts import CodeUnit
from auditor.ecosystem_briefing import build_repo_briefing
from auditor.job_models import Plan
from auditor.llm_cache import ReviewCache, unit_key
from auditor.llm_client import BatchQueue, LLMClient, _parse_findings_json, claude_params
from auditor.repo_paths import rel_path
from auditor.repo_resolver import resolve_scan_root
from auditor.outside_models import GeminiBatches
from auditor.providers import api_key
from auditor.repo_scanner import scan_repo
from auditor.review_arms import Reviewer
from auditor.spend_ledger import PRICES, BudgetExceeded, cost_usd, get_ledger
from auditor.textio import LENIENT_TEXT

logger = logging.getLogger(__name__)

LANE = "audit_batch"
# Gemini batches are kept apart from Anthropic's in the cache's batch table (their ids mean nothing to the other API)
# but are charged to the same lane: the part before the colon.
GEMINI_LANE = f"{LANE}:gemini"
IN_FLIGHT_S = 48 * 3600  # a Gemini batch expires after 48 h, a Message Batch after 24 h
XAI_WORKERS = 8
XAI_MAX_FAILURES = 5  # in a row: xAI is down, so its other units wait
MAX_REQUESTS_PER_BATCH = 5000  # API allows 100k / 256 MB; smaller batches finish sooner
# Output tokens per review (incl. thinking) when the ledger has too few calls to measure them. The Opus figure is
# the nightly scan's mean over 2026-11-13..12-03 (38,650 calls); the 11-13 eval's 700 made every prefetch estimate
# about twice its real cost, so units were deferred "for budget" with money left.
# The 5.6 figures are their predecessors', until the ledger has measured calls of their own.
EST_OUTPUT_TOKENS = {"claude-haiku-5-5": 1100, "claude-sonnet-5-5": 800, "claude-sonnet-5-6": 800,
                     "claude-opus-5-5": 240, "claude-opus-5-6": 240,
                     # Outside models, from the one review-like trial on record (2026-11-30, at their default effort):
                     # Grok 5,720 and Gemini Flash 3,598. High on purpose until the lane has 200 calls of each.
                     "grok-4.7": 5700, "gemini-4-neon": 3600, "gemini-helium": 3600}
CHARS_PER_TOKEN = 3.5
CHURN_WINDOW_H = 72
CHURN_RECENT_H = 24
CHURN_MIN_CHANGES = 2
MAX_DEFER_DAYS = 3
DEFER_STATE = "churn_deferred.json"
RISKY = re.compile(
    r"auth|token|jwt|session|passw|secret|permission|role|admin|owner|tenant|user_id|"
    r"sql|execute\(|query|subprocess|shell|open\(|upload|path|request\.|@app\.|@router|"
    r"router\.|Depends\(|verify|signature|presign|redirect",
    re.IGNORECASE,
)


UNREADABLE = "its answer couldn't be read"


@dataclass
class BatchStats:
    units: int = 0
    already_cached: int = 0
    skipped_oversize: int = 0
    oversize_units: list[str] = field(default_factory=list)  # which: over scan.max_unit_chars, so never reviewed
    candidates: int = 0
    submitted: int = 0
    deferred_for_budget: int = 0
    deferred_churn: int = 0  # uncached units left for a later night: their file is still changing
    deferred_churn_files: list[str] = field(default_factory=list)
    estimated_usd: float = 0.0
    cached_new: int = 0
    parse_failed: int = 0
    errored: int = 0
    cost_usd: float = 0.0
    batch_ids: list[str] = field(default_factory=list)
    unrecorded: list[str] = field(default_factory=list)  # with a mix: what its comparison record lost, and why
    in_flight: int = 0  # uncached units an earlier batch, still running, already holds
    reviewers: tuple[Reviewer, ...] = ()  # whose cached reviews the pass that follows may read
    arms: dict[str, dict[str, Any]] = field(default_factory=dict)  # with a mix: what each model got (ArmStats)


@dataclass
class ArmStats:
    """One model's night in a mix. ``dealt`` = ``sent`` + ``deferred``; ``sent`` = ``reviewed`` + ``failed`` +
    ``running`` (a batch read the next night)."""
    effort: str = ""
    dealt: int = 0
    repos: int = 0
    closed: int = 0  # of dealt: units of repos that outside models may not see (left out of a comparison)
    redealt: int = 0  # of closed: units an outside model was dealt first
    sent: int = 0
    deferred: int = 0
    reviewed: int = 0
    failed: int = 0
    running: int = 0
    estimated_usd: float = 0.0
    dealt_usd: float = 0.0  # the estimate for every unit dealt, whatever the budget sent
    cost_usd: float = 0.0
    why: str = ""  # why units were deferred, or what failed


def output_tokens(model: str, ledger: Any = None, *, lane: str = LANE) -> float:
    """Output tokens to expect per review: measured from *lane*'s recent calls, else the fallback figure."""
    measured = (ledger or get_ledger()).mean_output_tokens(lane, model)
    return measured if measured is not None else EST_OUTPUT_TOKENS.get(model, 1000)


def estimate_usd(model: str, prompt: str, out_tokens: float | None = None) -> float:
    in_tokens = int(len(prompt) / CHARS_PER_TOKEN)
    out = EST_OUTPUT_TOKENS.get(model, 1000) if out_tokens is None else out_tokens
    return cost_usd(model, in_tokens, int(out), batch=True)


def _harvest(client: Any, cache: ReviewCache, batch_id: str, units_by_id: dict[str, CodeUnit],
             model: str, stats: BatchStats, poll_s: int, max_wait_s: int, *, quiet: bool = False,
             ends: dict[str, tuple[str, str]] | None = None) -> bool:
    """Wait for a batch, write parseable results to the cache. False if it didn't finish in time. Charged to the
    lane the batch was submitted for (the nightly prefetch's, or the merge refresh's ``audit``). *ends* gets how each
    request ended, as ``ReviewCache.add_deal_nights`` takes it."""
    ends = {} if ends is None else ends
    lane = cache.batch_lane(batch_id).partition(":")[0]
    notes = cache.batch_notes(batch_id)  # the repo per request, for a batch harvested without its units
    deadline = time.monotonic() + max_wait_s
    while True:
        batch = client.messages.batches.retrieve(batch_id)
        if batch.processing_status == "ended":
            break
        if time.monotonic() > deadline:
            # quiet: a look that never meant to wait (the merge refresh's), where a running batch is normal
            logger.log(logging.DEBUG if quiet else logging.WARNING, "batch %s still %s after %ss; will harvest next run",
                       batch_id, batch.processing_status, max_wait_s)
            return False
        logger.info("batch %s: %s (%d processing)", batch_id, batch.processing_status,
                    batch.request_counts.processing)
        time.sleep(poll_s)

    ledger = get_ledger()
    # A harvest that raised partway (network error mid-stream, a cache write) is retried next
    # run; results it already billed are skipped so the ledger doesn't count them twice.
    done = cache.harvested_results(batch_id)
    for result in client.messages.batches.results(batch_id):
        if result.custom_id in done:
            ends[result.custom_id] = ("reviewed", "") if cache.has(result.custom_id) else ("failed", UNREADABLE)
            continue
        if result.result.type != "succeeded":
            ends[result.custom_id] = ("failed", f"the provider answered: {result.result.type}")
            stats.errored += 1
            continue
        msg = result.result.message
        unit = units_by_id.get(result.custom_id) or _placeholder_unit()
        answered_by = getattr(msg, "model", None) or model
        text = "".join(b.text for b in msg.content if b.type == "text")
        if _parse_findings_json(text, unit) is None:
            stats.parse_failed += 1
            ends[result.custom_id] = ("failed", UNREADABLE)
        else:
            # custom_id is the cache key, so batches from earlier runs harvest correctly too.
            # The row records the model that answered, not this run's configured one.
            cache.put(result.custom_id, answered_by, text)
            stats.cached_new += 1
            ends[result.custom_id] = ("reviewed", "")
        # Billed only once the result is stored, and marked right after, so a retry after a
        # failure here neither loses the review nor records its usage twice: a crash between the
        # two re-records under the same key, which the ledger ignores.
        stats.cost_usd += ledger.record_usage(lane, answered_by, msg.usage, batch=True,
                                              note=os.getenv("AI_AUDIT_SPEND_NOTE_PREFIX", "") + (
                                                  unit.repo or notes.get(result.custom_id, "")),
                                              key=f"batch:{batch_id}:{result.custom_id}")
        cache.mark_result_harvested(batch_id, result.custom_id)
    cache.mark_harvested(batch_id)
    # the reservations made at submit, if any (an unanswered request's lapse on their own too)
    if keys := cache.batch_request_keys(batch_id):
        for k in keys:
            ends.setdefault(k, ("failed", "no answer in its batch"))
        ledger.release([_hold_key(batch_id, k) for k in keys])
    return True


def _keep(stats: BatchStats, what: str, write: Callable[[], None]) -> None:
    """Write part of the comparison's record. A failure doesn't stop the reviews, but it is an error in the log and in
    the run's metadata: a night missing from the record makes the comparison wrong, not just smaller."""
    try:
        write()
    except Exception as exc:
        logger.error("batch prefetch: %s not recorded, so the models' comparison lacks them", what, exc_info=True)
        stats.unrecorded.append(f"{what}: {type(exc).__name__}: {str(exc)[:200]}")


def _placeholder_unit() -> CodeUnit:
    return CodeUnit(id="x", repo="", file_path="", symbol="", kind="", language="",
                    start_line=0, end_line=0, raw_text="")


def churning_files(root: str | Path, *, now: float | None = None, window_h: float = CHURN_WINDOW_H,
                   recent_h: float = CHURN_RECENT_H, min_changes: int = CHURN_MIN_CHANGES) -> set[Path]:
    """Resolved paths of files in *root*'s git checkout changed by at least *min_changes* first-parent commits (one
    per merged PR) on HEAD in the last *window_h* hours, the latest within *recent_h*. Empty when git can't say."""
    now = time.time() if now is None else now
    try:
        top = subprocess.run(["git", "-C", str(root), "rev-parse", "--show-toplevel"], capture_output=True,
                             timeout=30, check=True, **LENIENT_TEXT).stdout.strip()
        log = subprocess.run(["git", "-C", top, "log", "--first-parent", "--diff-merges=first-parent",
                              f"--since={int(window_h) + 1}.hours.ago", "--format=%x00%ct", "--name-only", "HEAD"],
                             capture_output=True, timeout=60, check=True, **LENIENT_TEXT).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    times: dict[str, list[float]] = {}
    ts = 0.0
    for line in log.splitlines():
        if line.startswith("\0"):  # a commit's time: NUL can't start a path line (git quotes control characters)
            ts = float(line[1:])
        elif line.strip() and now - ts <= window_h * 3600:
            times.setdefault(line.strip(), []).append(ts)
    return {(Path(top) / f).resolve() for f, t in times.items()
            if len(t) >= min_changes and now - max(t) <= recent_h * 3600}


def _defer_state_path(cache: ReviewCache) -> Path:
    return Path(cache.path).with_name(DEFER_STATE)


def _load_defer_state(path: Path) -> dict[str, float]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): float(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def prefetch_reviews(repos: list[RepoConfig], *, poll_s: int = 60, max_wait_s: int | None = None,
                     dry_run: bool = False, plan: Plan | None = None) -> BatchStats:
    """Review every uncached unit via the Batches API. No-op unless the provider is anthropic. *plan*: the model or
    mix that reviews (``job_models.plan("batch_review")``); without one, the configured scan model alone."""
    stats = BatchStats()
    probe = LLMClient()
    if probe.provider != "anthropic":
        logger.info("batch prefetch skipped: provider is %s, not anthropic", probe.provider)
        return stats
    cache = probe.cache
    if cache is None:
        logger.info("batch prefetch skipped: review cache disabled")
        return stats
    mix = plan.mix if plan else None
    model = plan.model if plan and not mix else probe.model
    if plan:
        stats.reviewers = review_arms.accepted(plan)
    reviewers = stats.reviewers or (Reviewer(model, probe.effort),)
    for m in mix.models if mix else (model,):
        if m not in PRICES:
            raise ValueError(f"no price for {m}; add it to config/models.yaml")
    night_left = {p: review_arms.night_left(p, LANE) for p in {Reviewer(m, "").provider for m in mix.models}
                  if p != "anthropic"} if mix else {}  # before the harvest below: last night's batch isn't tonight's spend
    max_wait_s = max_wait_s or limits.count("scan.batch_max_wait_s")
    max_chars = limits.count("scan.max_unit_chars")

    client = None
    if not dry_run:
        import anthropic

        client = anthropic.Anthropic(max_retries=4)
        def ended_since(api: Any, batch_id: str, by: str, *waits: int, **kw: Any) -> None:
            """Harvest a batch of an earlier night, and record how it ended for each unit a mix dealt."""
            ends: dict[str, tuple[str, str]] = {}
            if _harvest(api, cache, batch_id, {}, by, stats, *waits, ends=ends, **kw):
                _keep(stats, f"the results of batch {batch_id}", lambda: cache.add_deal_nights(ends))

        # Finish anything an earlier interrupted run left behind.
        for batch_id in cache.pending_batches(lane=LANE):
            logger.info("harvesting batch %s from an earlier run", batch_id)
            ended_since(client, batch_id, model, poll_s, max_wait_s)
        for batch_id in cache.pending_batches(lane=GEMINI_LANE):  # one look each: a running one is read another night
            try:
                ended_since(GeminiBatches(), batch_id, cache.batch_model(batch_id), 0, 0, quiet=True)
            except Exception as exc:
                logger.warning("gemini batch %s not harvested now: %s", batch_id, exc, exc_info=True)
        # The merge refresh's batches (lane audit) are harvested by the next background audit; this nightly
        # look collects any that ended with none since (batching switched off, a quiet repo), so their spend is
        # always recorded. It never waits on one still running.
        for batch_id in cache.pending_batches(lane=AUDIT_LANE):
            try:
                _harvest(client, cache, batch_id, {}, model, stats, 0, 0, quiet=True)
            except Exception as exc:  # read again by the next refresh or night
                logger.warning("audit batch %s not harvested now: %s", batch_id, exc, exc_info=True)

    in_flight: set[str] = set()
    for lane in (LANE, GEMINI_LANE):
        in_flight |= set(cache.batch_keys(lane, stale_after_s=IN_FLIGHT_S)[0])
    candidates: list[_Candidate] = []
    out_tokens = {m: output_tokens(m) for m in (mix.models if mix else (model,))}
    seen: set[str] = set()
    defer_churn = os.getenv("AI_AUDIT_BATCH_DEFER_CHURN", "1").strip().lower() not in {"0", "false", "no", "off"}
    state_path = _defer_state_path(cache)
    prior = _load_defer_state(state_path) if defer_churn else {}
    still_deferred: dict[str, float] = {}
    # Churning files past MAX_DEFER_DAYS: reviewed tonight, so they leave the state, but only once every one of
    # their units is submitted. One cut by the budget, skipped or never sent keeps its first date, or its clock
    # would restart and the file could wait another MAX_DEFER_DAYS each time it misses a night.
    overdue: dict[str, float] = {}
    overdue_units: dict[str, set[str]] = {}
    scanned: set[str] = set()  # repos whose files were all looked at tonight
    now = time.time()
    for repo in repos:
        if not repo.enabled:
            continue
        try:
            root = resolve_scan_root(repo)
            files = scan_repo(repo)
        except Exception as exc:  # one unreadable repo must not stop the prefetch
            logger.warning("batch prefetch: skip %s (%s)", repo.name, exc, exc_info=True)
            continue
        llm = LLMClient(provider_config=probe.provider_config,
                        repo_briefing=build_repo_briefing(repo.name, root))
        blocked = job_models.repo_block(repo.name)
        churn = churning_files(root, now=now) if defer_churn else set()
        scanned.add(repo.name)
        for f in files:
            resolved = Path(f).resolve()
            state_key = f"{repo.name}::{resolved}"
            for unit in extract_code_units(repo.name, f):
                stats.units += 1
                unit_id = unit_key(unit, root)
                if unit_id in seen or review_arms.find(cache, unit, reviewers, llm.instructions):
                    stats.already_cached += 1
                    continue
                seen.add(unit_id)
                if in_flight and any(r.key(unit, llm.instructions) in in_flight for r in reviewers):
                    stats.in_flight += 1
                    continue
                if len(unit.raw_text) > max_chars:
                    stats.skipped_oversize += 1
                    stats.oversize_units.append(f"{repo.name}:{rel_path(repo.name, unit.file_path)}::{unit.symbol}")
                    continue
                if resolved in churn:
                    first = prior.get(state_key, now)
                    if now - first < MAX_DEFER_DAYS * 86400:
                        if state_key not in still_deferred:
                            still_deferred[state_key] = first
                            stats.deferred_churn_files.append(f"{repo.name}:{resolved}")
                        stats.deferred_churn += 1
                        continue
                dealt = job_models.deal(mix, unit_id, blocked) if mix else None
                arm = Reviewer(dealt.model if dealt else model, reviewers[0].effort)
                key = arm.key(unit, llm.instructions)
                if resolved in churn:
                    overdue.setdefault(state_key, first)
                    overdue_units.setdefault(state_key, set()).add(key)
                # 1-hour breakpoints: batch requests run in parallel and in no set order, so a
                # 5-minute entry can expire before the rest of the repo reaches it.
                blocks = llm.build_prompt_blocks(unit, repo_path=str(root), ttl="1h")
                prompt = "".join(b["text"] for b in blocks)
                usd = estimate_usd(arm.model, prompt, out_tokens[arm.model])
                if arm.provider == "xai":  # sent as single calls, at the full price
                    usd *= 2
                candidates.append(_Candidate(bool(RISKY.search(unit.raw_text)), usd, key, blocks, unit, arm, unit_id,
                                             dealt, any(blocked(m) for m in mix.models) if mix else False))
    stats.candidates = len(candidates)
    # A scanned repo's files reviewed (or settled, or gone) tonight drop out; the rest keep their first date.
    # Repos not scanned tonight (not in *repos*, disabled, unreadable) keep their entries as they were.
    kept = {k: v for k, v in prior.items() if k.partition("::")[0] not in scanned}

    def write_state(submitted: set[str]) -> None:
        if not defer_churn or dry_run:
            return
        unsent = {k: v for k, v in overdue.items() if not overdue_units[k] <= submitted}
        try:
            state_path.write_text(json.dumps(kept | still_deferred | unsent, indent=1, sort_keys=True),
                                  encoding="utf-8")
        except OSError as exc:
            logger.warning("could not write %s: %s", state_path, exc)

    write_state(set())  # nothing is sent yet: a crash from here on keeps every overdue file's date

    budget = get_ledger().remaining(LANE)
    if mix:
        _mix_night(mix, candidates, stats, cache, client, write_state, night_left=night_left, dry_run=dry_run,
                   poll_s=poll_s, max_wait_s=max_wait_s)
        return stats

    # Fit to the lane budget: security-relevant units first, then smallest first.
    candidates.sort(key=lambda c: (not c.risky, c.usd))
    chosen, spend = [], 0.0
    for c in candidates:
        if spend + c.usd > budget:
            stats.deferred_for_budget += 1
            continue
        chosen.append(c)
        spend += c.usd
    stats.estimated_usd = spend
    logger.info(
        "batch prefetch (%s, effort=%s): %d units, %d cached, %d oversize skipped, %d to review "
        "(~$%.2f est.), %d deferred for budget ($%.2f left in lane), %d deferred while their %d file(s) churn",
        model, reviewers[0].effort, stats.units, stats.already_cached, stats.skipped_oversize,
        len(chosen), spend, stats.deferred_for_budget, budget, stats.deferred_churn,
        len(stats.deferred_churn_files),
    )
    if dry_run or not chosen:
        return stats

    # Submit each repo's units together (then by file), so a batch holds runs of requests that
    # share the cached overview + repo briefing rather than the budget-fit order's mix.
    chosen.sort(key=_Candidate.place)
    units_by_id = {c.key: c.unit for c in chosen}
    # the sync call's request (same model and effort for every repo), credentials screened: built only now, so a
    # dry run never needs the detector
    requests = [{"custom_id": c.key, "params": _claude_params(c)} for c in chosen]
    stats.submitted = len(requests)
    for i in range(0, len(requests), MAX_REQUESTS_PER_BATCH):
        chunk = requests[i : i + MAX_REQUESTS_PER_BATCH]
        batch = client.messages.batches.create(requests=chunk)
        cache.add_batch(batch.id, model, lane=LANE, keys=[r["custom_id"] for r in chunk])
        stats.batch_ids.append(batch.id)
        logger.info("submitted batch %s (%d requests)", batch.id, len(chunk))
        write_state({r["custom_id"] for r in requests[: i + len(chunk)]})
    for batch_id in stats.batch_ids:
        _harvest(client, cache, batch_id, units_by_id, model, stats, poll_s, max_wait_s)

    logger.info("batch prefetch done: %d new reviews cached, %d parse failures, %d errored, $%.2f actual",
                stats.cached_new, stats.parse_failed, stats.errored, stats.cost_usd)
    return stats


# ── The review shared between the models of a mix ────────────────────────────

@dataclass
class _Candidate:
    """An uncached unit with the model that reviews it. *dealt* and *closed* (an outside model of the mix may not see
    its repo) only with a mix."""
    risky: bool
    usd: float
    key: str
    blocks: list[dict[str, Any]]
    unit: CodeUnit
    arm: Reviewer
    unit_id: str
    dealt: job_models.Dealt | None = None
    closed: bool = False

    def place(self) -> tuple[str, str, int]:
        return self.unit.repo, self.unit.file_path, self.unit.start_line

    @property
    def prompt(self) -> str:
        return "".join(b["text"] for b in self.blocks)


def _claude_params(c: _Candidate) -> dict[str, Any]:
    return claude_params(c.arm.model, c.arm.effort, c.blocks, where=c.unit.repo)


def _fit(candidates: list[_Candidate], night_left: dict[str, float], arms: dict[str, ArmStats],
         night: dict[str, tuple[str, str]]) -> list[_Candidate]:
    """The candidates tonight's budgets cover, in the order to send them. A budget that a unit doesn't fit is closed
    for the night: letting later, smaller units through would give the model it belongs to the easy ones."""
    ledger = get_ledger()
    lane_cap = ledger.caps().get(LANE)
    scope = ledger.scope()
    left = {"lane": float("inf") if lane_cap is None
            else lane_cap - ledger.spent(LANE, profile=scope) - ledger.reserved(LANE, profile=scope)}
    names = {"lane": "the batch review's monthly budget", "anthropic": "Anthropic's monthly budget"}
    closed: dict[str, str] = {}
    for provider in {c.arm.provider for c in candidates}:
        model = next(c.arm.model for c in candidates if c.arm.provider == provider)
        left[provider] = ledger.remaining(LANE, model)
        if provider == "anthropic":
            continue
        names[provider] = f"{provider}'s monthly budget"
        if night_left[provider] < left[provider]:
            left[provider] = night_left[provider]
            names[provider] = f"{provider}'s share of the night (spend.finder_night_usd.{provider})"
        if not api_key(provider):
            closed[provider] = f"no API key for {provider}"
    chosen = []
    for c in sorted(candidates, key=lambda c: (not c.risky, c.unit_id)):
        arm = arms[c.arm.model]
        for pool in ("lane", c.arm.provider):
            if pool not in closed and c.usd > left[pool]:
                closed[pool] = f"{names[pool]} is used up"
        if why := closed.get("lane") or closed.get(c.arm.provider):
            arm.deferred += 1
            arm.why = why
            night[c.key] = ("deferred", why)
            continue
        left["lane"] -= c.usd
        left[c.arm.provider] -= c.usd
        arm.estimated_usd += c.usd
        chosen.append(c)
    return chosen


def _mix_night(mix: Any, candidates: list[_Candidate], stats: BatchStats, cache: ReviewCache, client: Any,
               write_state: Any, *, night_left: dict[str, float], dry_run: bool, poll_s: int, max_wait_s: int) -> None:
    """Send each candidate to its own model and read back what answers. One model's failure defers its units only."""
    arms = {m: ArmStats() for m in mix.models}
    repos: dict[str, set[str]] = {m: set() for m in arms}
    for c in candidates:
        a = arms[c.arm.model]
        a.effort = c.arm.effort
        a.dealt += 1
        a.dealt_usd += c.usd
        a.closed += c.closed
        a.redealt += bool(c.dealt and c.dealt.reason)
        repos[c.arm.model].add(c.unit.repo)
    for m, a in arms.items():
        a.repos = len(repos[m])
    night = {c.key: ("deferred", "") for c in candidates}  # how it ended for each: one row each, written once it has
    chosen = _fit(candidates, night_left, arms, night)
    stats.deferred_for_budget = len(candidates) - len(chosen)
    stats.estimated_usd = sum(c.usd for c in chosen)
    logger.info("batch prefetch (mix %s): %d units, %d cached, %d in flight, %d oversize skipped, %d to review (~$%.2f "
                "est.), %d deferred for budget, %d deferred while their %d file(s) churn", mix.name, stats.units,
                stats.already_cached, stats.in_flight, stats.skipped_oversize, len(chosen), stats.estimated_usd,
                stats.deferred_for_budget, stats.deferred_churn, len(stats.deferred_churn_files))
    if not dry_run:
        _keep(stats, "tonight's deals", lambda: cache.add_deals(
            {"key": c.key, "unit": c.unit_id, "repo": c.unit.repo, "mix": mix.name, "model": c.arm.model,
             "effort": c.arm.effort, "first": c.dealt.first, "reason": c.dealt.reason, "opted_in": int(not c.closed),
             "risky": int(c.risky), "chars": len(c.unit.raw_text)} for c in candidates if c.dealt))
        try:
            _send_mix(chosen, arms, stats, cache, client, write_state, night, poll_s=poll_s, max_wait_s=max_wait_s)
        finally:
            _keep(stats, "tonight's results", lambda: cache.add_deal_nights(night))
    stats.arms = {m: {k: round(v, 4) if isinstance(v, float) else v for k, v in vars(a).items()}
                  for m, a in arms.items()}
    for m, row in stats.arms.items():
        logger.info("batch prefetch arm %s: %s", m, row)


def _send_mix(chosen: list[_Candidate], arms: dict[str, ArmStats], stats: BatchStats, cache: ReviewCache, client: Any,
              write_state: Any, night: dict[str, tuple[str, str]], *, poll_s: int, max_wait_s: int) -> None:
    """*night* gets how it ended for each unit."""
    by_model: dict[str, list[_Candidate]] = {}
    for c in chosen:
        by_model.setdefault(c.arm.model, []).append(c)
    units = {c.key: c.unit for c in chosen}
    gemini = GeminiBatches()
    sent: set[str] = set()
    batches: list[tuple[Any, str, str, bool]] = []  # client, batch id, model, outside

    def failed(model: str, what: str, exc: Exception) -> None:
        arms[model].why = why = f"{what}: {type(exc).__name__}: {str(exc)[:200]}"
        for c in by_model[model]:
            if night[c.key] == ("deferred", ""):
                night[c.key] = ("deferred", why)

    def submitted(model: str, batch_id: str, keys: list[str], lane: str) -> None:
        cache.add_batch(batch_id, model, lane=lane, keys=keys, notes={k: units[k].repo for k in keys})
        stats.batch_ids.append(batch_id)
        stats.submitted += len(keys)
        arms[model].sent += len(keys)
        sent.update(keys)
        night.update(dict.fromkeys(keys, ("sent", "")))
        write_state(sent)
        logger.info("submitted %s batch %s (%d requests)", model, batch_id, len(keys))

    xai: list[_Candidate] = []
    for model, mine in by_model.items():
        mine.sort(key=_Candidate.place)  # a repo's units together, to share the cached prompt prefix
        provider = mine[0].arm.provider
        if provider == "xai":
            xai += mine
            continue
        try:
            if provider == "gemini":
                for part in _gemini_parts(mine):
                    keys = [r["metadata"]["key"] for r in part]
                    batch_id = gemini.create(model, part, f"batch-review-{uuid.uuid4().hex[:8]}")
                    submitted(model, batch_id, keys, GEMINI_LANE)
                    batches.append((gemini, batch_id, model, True))
                    held = {_hold_key(batch_id, c.key): c.usd for c in mine if c.key in set(keys)}
                    try:  # the money is owed from here on, whichever night the batch is read
                        get_ledger().reserve(LANE, held, model=model, ttl_s=IN_FLIGHT_S)
                    except BudgetExceeded as exc:  # another process spent it since; the batch is sent all the same
                        logger.warning("gemini batch %s: its cost is not reserved: %s", batch_id, exc)
            else:
                for i in range(0, len(mine), MAX_REQUESTS_PER_BATCH):
                    chunk = mine[i : i + MAX_REQUESTS_PER_BATCH]
                    batch = client.messages.batches.create(
                        requests=[{"custom_id": c.key, "params": _claude_params(c)} for c in chunk])
                    submitted(model, batch.id, [c.key for c in chunk], LANE)
                    batches.append((client, batch.id, model, False))
        except Exception as exc:
            failed(model, "could not be sent its units", exc)
            logger.warning("batch prefetch: %s could not be sent its units, which wait for another night", model, exc_info=True)
    if xai:
        _review_xai(xai, arms, stats, cache, sent, night)
        write_state(sent)

    outside_until = time.monotonic() + limits.count("scan.outside_batch_max_wait_s")
    for api, batch_id, model, outside in sorted(batches, key=lambda b: b[3]):  # Claude's first: they end sooner
        got, ends = BatchStats(), {}
        wait = max(0, int(outside_until - time.monotonic())) if outside else max_wait_s
        try:
            ended = _harvest(api, cache, batch_id, units, model, got, poll_s, wait, ends=ends)
        except Exception as exc:
            ended = False
            failed(model, "could not be read back", exc)
            logger.warning("batch prefetch: %s could not be read back, its units wait for another night", model, exc_info=True)
            for k in cache.batch_request_keys(batch_id):  # sent, and not read back: nobody knows yet
                night[k] = ends.get(k, ("sent", arms[model].why))
        else:
            night.update(ends if ended else dict.fromkeys(cache.batch_request_keys(batch_id), ("running", "")))
        arm = arms[model]
        arm.cost_usd += got.cost_usd
        arm.reviewed += got.cached_new
        n = len(cache.batch_request_keys(batch_id))
        if ended:
            arm.failed += n - got.cached_new
        else:
            arm.running += n - got.cached_new
        for name in ("cached_new", "parse_failed", "errored", "cost_usd"):
            setattr(stats, name, getattr(stats, name) + getattr(got, name))
    for arm in arms.values():
        arm.deferred = arm.dealt - arm.sent


def _gemini_parts(mine: list[_Candidate]) -> list[list[dict[str, Any]]]:
    """The requests of one model, split so each batch stays under the API's size limit."""
    parts: list[list[dict[str, Any]]] = [[]]
    size = 0
    for c in mine:
        r = GeminiBatches.request(c.unit.repo, c.arm.model, c.key, c.prompt, c.arm.effort)
        n = len(json.dumps(r).encode())
        if parts[-1] and size + n > outside_models.GEMINI_MAX_BYTES:
            parts.append([])
            size = 0
        parts[-1].append(r)
        size += n
    return [p for p in parts if p]


def _review_xai(mine: list[_Candidate], arms: dict[str, ArmStats], stats: BatchStats, cache: ReviewCache,
                sent: set[str], night: dict[str, tuple[str, str]]) -> None:
    """Review *mine* with single calls, :data:`XAI_WORKERS` at a time, until they are done, the night's share is spent
    or xAI keeps failing. What is not sent stays uncached, for a later night."""
    lock = threading.Lock()
    failures = 0
    stop = ""

    def one(c: _Candidate) -> None:
        nonlocal failures, stop
        arm = arms[c.arm.model]
        with lock:
            if stop:
                night[c.key] = ("deferred", stop)
                return
            if review_arms.night_left("xai", LANE) <= 0:  # what the calls cost, not what they were estimated at
                stop = arm.why = "xai's share of the night (spend.finder_night_usd.xai) is used up"
                night[c.key] = ("deferred", stop)
                return
            arm.sent += 1
            stats.submitted += 1
            sent.add(c.key)
            night[c.key] = ("sent", "")
        try:
            text, usd = outside_models.xai_review(c.arm.model, c.arm.effort, c.unit.repo, c.prompt, lane=LANE, note=c.unit.repo)
        except Exception as exc:
            logger.warning("batch prefetch: %s failed on one unit, which waits", c.arm.model, exc_info=True)
            with lock:
                arm.failed += 1
                stats.errored += 1
                failures += 1
                sent.discard(c.key)
                arm.why = f"{type(exc).__name__}: {str(exc)[:200]}"
                night[c.key] = ("failed", arm.why)
                if (failures >= XAI_MAX_FAILURES or isinstance(exc, BudgetExceeded)) and not stop:
                    stop = arm.why
                    logger.warning("batch prefetch: %s stopped, its other units wait: %s", c.arm.model, arm.why)
            return
        ok = _parse_findings_json(text, c.unit) is not None
        if ok:
            cache.put(c.key, c.arm.model, text)
        with lock:
            failures = 0
            arm.cost_usd += usd
            stats.cost_usd += usd
            night[c.key] = ("reviewed", "") if ok else ("failed", UNREADABLE)
            if ok:
                arm.reviewed += 1
                stats.cached_new += 1
            else:
                arm.failed += 1
                stats.parse_failed += 1

    with ThreadPoolExecutor(max_workers=XAI_WORKERS) as pool:
        list(pool.map(one, mine))


# ── The merge refresh's audit on Message Batches (lane ``audit``) ─────────────────────────────────────────────
#
# Nobody waits on a merge refresh, so its reviews go at the batch rate. A merge refresh (merge-poll, the webhook) no longer calls
# the model per cache miss: :func:`audit_queue` first harvests whatever of the lane's batches has ended into the
# review cache, the misses that are left join one batch (:func:`submit_queue`), and the refresh reports the merge
# ``pending batch`` (merge_state keeps it pending without counting an attempt). The next poll's retry finds the
# reviews cached. A unit a batch already tried (ended without a review, or past BATCH_STALE_S) gets one sync call
# in that retry, which counts as a normal attempt. The requests are the sync call's (LLMClient.request_params),
# under the same review key, so the cache sees no difference.

AUDIT_LANE = "audit"
BATCH_STALE_S = 24 * 3600  # Message Batches expire at 24 h: a batch still unharvested then is treated as tried
_FIND_SENT_MAX_PAGES = 20  # pages of 100 read to find an unanswered send before calling it unknown


class BatchNotSent(RuntimeError):
    """The API refused to create the batch: nothing was sent."""


class BatchMaybeSent(RuntimeError):
    """The send failed without an answer, and the API's batch list doesn't settle it: the batch may exist."""


def _unanswered(exc: Exception) -> bool:
    """Whether *exc* leaves open that the API took the batch: no answer after connecting, or a server error.
    A refusal (4xx), an overloaded answer (529) or a connection never made sent nothing."""
    import anthropic
    import httpx

    if isinstance(exc, anthropic.APIConnectionError):  # APITimeoutError included
        return not isinstance(exc.__cause__, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
    return isinstance(exc, anthropic.APIStatusError) and exc.status_code >= 500 and exc.status_code != 529


def _find_sent(llm: LLMClient, cache: ReviewCache, n: int, since: float) -> Any:
    """The batch a send with no answer made: the one of *n* requests the API created from *since* on that the cache
    doesn't hold. None when the API lists none (which doesn't prove none was made); BatchMaybeSent when it can't be
    listed or there are several.
    The listing (newest first) is read page by page until it passes *since*, so a busy account can't hide it."""
    try:
        batches = llm.anthropic_client().messages.batches
        listed: list[Any] = []
        page = batches.list(limit=100)
        for _ in range(_FIND_SENT_MAX_PAGES):
            data = list(page.data)
            listed += data
            if not getattr(page, "has_more", False) or not data or data[-1].created_at.timestamp() < since - 60:
                break
            page = batches.list(limit=100, after_id=str(getattr(page, "last_id", None) or data[-1].id))
        else:
            raise BatchMaybeSent(f"more than {_FIND_SENT_MAX_PAGES} pages of batches since the send")
        seen = set(cache.pending_batches())
        counts = ("processing", "succeeded", "errored", "canceled", "expired")
        found = [b for b in listed if str(b.id) not in seen and b.created_at.timestamp() >= since - 60
                 and sum(int(getattr(b.request_counts, c, 0) or 0) for c in counts) == n]
    except BatchMaybeSent:
        raise  # a page cap is a busy account, not a failure to list
    except Exception as exc:
        raise BatchMaybeSent(f"the API's batches can't be listed: {exc}") from exc
    if len(found) > 1:
        raise BatchMaybeSent(f"several batches could be it: {', '.join(str(b.id) for b in found)}")
    return found[0] if found else None


def _hold_key(batch_id: str, custom_id: str) -> str:
    """The budget hold for one request of one batch (two batches holding the same review keep two holds)."""
    return f"auditq:{batch_id}:{custom_id}"


def audit_queue(llm: LLMClient) -> BatchQueue:
    """Harvest the ``audit`` lane's ended batches into the cache, then a queue for *llm*'s misses (set it as
    ``llm.batch_queue``). Never raises over a harvest: a batch that can't be read now is read next time."""
    cache = llm.cache
    assert cache is not None
    stats = BatchStats()
    for batch_id in cache.pending_batches(lane=AUDIT_LANE):
        try:
            _harvest(llm.anthropic_client(), cache, batch_id, {}, llm.model, stats, poll_s=0, max_wait_s=0,
                     quiet=True)
        except Exception as exc:  # a batch that can't be read now is retried by the next refresh
            logger.warning("audit batch %s not harvested now: %s", batch_id, exc, exc_info=True)
    if stats.cached_new or stats.errored or stats.parse_failed:
        logger.info("audit batches harvested: %d reviews cached, %d errored, %d unparseable, $%.4f",
                    stats.cached_new, stats.errored, stats.parse_failed, stats.cost_usd)
    inflight, tried = cache.batch_keys(AUDIT_LANE, stale_after_s=BATCH_STALE_S)
    return BatchQueue(inflight, tried)


def submit_queue(llm: LLMClient, queue: BatchQueue) -> str | None:
    """Send *queue*'s misses as one batch in the ``audit`` lane and return its id (None when there were none).
    Its estimate is reserved in the lane first (BudgetExceeded: nothing is sent); each reply is recorded at the
    batch rate when a later refresh harvests it. BatchNotSent: the API refused it, nothing was sent.
    BatchMaybeSent: no answer, so the hold stays until it expires."""
    if not queue.items:
        return None
    cache = llm.cache
    assert cache is not None
    ledger = get_ledger()
    out_tokens = output_tokens(llm.model, ledger, lane=AUDIT_LANE)
    usd = {k: cost_usd(llm.model, int(len(json.dumps(p["messages"])) / CHARS_PER_TOKEN), int(out_tokens), batch=True)
           for k, p in queue.items.items()}
    token = f"send-{uuid.uuid4().hex[:12]}"  # held under this until the batch has its id
    held = {_hold_key(token, k): v for k, v in usd.items()}
    ledger.reserve(AUDIT_LANE, held, model=llm.model, ttl_s=BATCH_STALE_S + 3600)
    started = time.time()
    try:
        batch = llm.anthropic_client().messages.batches.create(
            requests=[{"custom_id": k, "params": p} for k, p in queue.items.items()])
    except Exception as exc:
        if not _unanswered(exc):
            ledger.release(list(held))
            raise BatchNotSent(str(exc)) from exc
        batch = _find_sent(llm, cache, len(queue.items), started)
        if batch is None:  # the create may still land after the listing: unsettled, so the hold stays
            raise BatchMaybeSent(f"no answer and no batch listed yet: {exc}") from exc
        logger.warning("audit batch %s was sent, though its send failed: %s", batch.id, exc)
    except BaseException:
        ledger.release(list(held))
        raise
    bid = str(batch.id)
    # Sent: from here the batch exists and is paid for, so failing to record it must never read as "not sent".
    for attempt in range(3):
        try:
            cache.add_batch(bid, llm.model, lane=AUDIT_LANE, keys=list(queue.items), notes=dict(queue.notes))
            break
        except sqlite3.Error as exc:
            if attempt == 2:
                logger.error("audit batch %s was sent but could not be recorded (%s): harvest it by hand "
                             "(batch_review._harvest) or its spend goes unrecorded", bid, exc)
            else:
                time.sleep(1)
        except Exception as exc:  # the batch is sent; a non-sqlite failure must not escape as "not sent"
            logger.error("audit batch %s was sent but could not be recorded (%s): harvest it by hand "
                         "(batch_review._harvest) or its spend goes unrecorded", bid, exc, exc_info=True)
            break
    try:  # the holds move atomically to the batch's own keys, which its harvest releases
        ledger.reserve(AUDIT_LANE, {_hold_key(bid, k): v for k, v in usd.items()}, model=llm.model,
                       ttl_s=BATCH_STALE_S + 3600, replace=list(held))
    except Exception as exc:  # the batch is sent; the original send-token holds stay until harvest or expiry
        logger.warning("audit batch %s: hold not moved to its id: %s", bid, exc, exc_info=True)
    for k in queue.items:
        queue.wait_on(k, bid)
    logger.info("audit batch %s: %d review(s) sent (~$%.4f reserved)", bid, len(queue.items), sum(usd.values()))
    return bid


def mark_tried(llm: LLMClient, keys: list[str]) -> None:
    """Record *keys* as tried by a batch that was never sent (the API refused it), so the next attempt reviews
    them with one sync call each instead of batching them again."""
    cache = llm.cache
    if cache is None or not keys:
        return
    batch_id = f"unsent-{uuid.uuid4().hex[:12]}"
    cache.add_batch(batch_id, llm.model, lane=AUDIT_LANE, keys=keys)
    cache.mark_harvested(batch_id)
