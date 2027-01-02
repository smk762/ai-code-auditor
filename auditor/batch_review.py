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
unit, or two (``auditor/outside_models.py``).

A model whose provider is out for the night (credit spent, no key, offline: ``auditor/model_outage.py``) hands the units it
has not sent to the others (``job_models.delegate``), which review them the same night after their own. It hands over
only what its own share would have paid for. Our own limits (a provider's night share, a monthly cap, the ledger's
refusal) hand nothing over: what they don't cover waits for its own model, as does a unit nobody else can take. A budget
goes to security-relevant units first, then by the unit's hash, and is cut at the first unit that doesn't fit, so the
small ones don't jump ahead. The order is the same every night, so while new work alone uses a share up, the harmless
units last by their hash keep waiting. A unit that was sent is never handed over, though its reply failed or its batch
still runs or can't be read: it would be paid for twice. It goes to its own model again another night. A batch that
can't be read never stops the night: it stays pending. An outside batch still running
after ``scan.outside_batch_max_wait_s`` is read the next night, and its units are not sent again while it runs.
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
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from auditor import job_models, limits, model_outage, outside_models, review_arms
from auditor.chunker import extract_code_units
from auditor.config import RepoConfig
from auditor.contracts import CodeUnit
from auditor.ecosystem_briefing import build_repo_briefing
from auditor.job_models import Plan
from auditor.llm_cache import ReviewCache, unit_key
from auditor.llm_client import BatchQueue, LLMClient, _parse_findings_json, anthropic_sdk_client, claude_params, cut_short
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
RESULTS_KEPT_S = 29 * 86400  # how long Anthropic keeps a Message Batch's results
XAI_WORKERS = 8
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
NO_REPLY = "no answer in its batch, which the provider says it answered"
UNSETTLED = "batch-review-"  # a Gemini batch is recorded by the name it is sent under until its id is known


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
    """One model's night in a mix. ``dealt`` + ``taken`` = ``sent`` + ``deferred`` + ``delegated``; ``sent`` =
    ``reviewed`` + ``failed`` + ``running`` (a batch read the next night)."""
    effort: str = ""
    dealt: int = 0
    repos: int = 0
    closed: int = 0  # of dealt: units of repos that outside models may not see (left out of a comparison)
    redealt: int = 0  # of closed: units an outside model was dealt first
    sent: int = 0
    deferred: int = 0  # wait for another night
    delegated: int = 0  # handed to other models, because this one was out
    taken: int = 0  # taken over from other models
    reviewed: int = 0
    failed: int = 0
    running: int = 0
    estimated_usd: float = 0.0
    dealt_usd: float = 0.0  # the estimate for every unit dealt, whatever the budget sent
    cost_usd: float = 0.0
    asked_again: int = 0  # Grok's units whose first reply held no findings array (outside_models.ASK_AGAIN)
    why: str = ""  # why units were deferred or handed over, or what failed


def output_tokens(model: str, ledger: Any = None, *, lane: str = LANE) -> float:
    """Output tokens to expect per review: measured from *lane*'s recent calls, else the fallback figure."""
    measured = (ledger or get_ledger()).mean_output_tokens(lane, model)
    return measured if measured is not None else EST_OUTPUT_TOKENS.get(model, 1000)


def estimate_usd(model: str, prompt: str, out_tokens: float | None = None) -> float:
    in_tokens = int(len(prompt) / CHARS_PER_TOKEN)
    out = EST_OUTPUT_TOKENS.get(model, 1000) if out_tokens is None else out_tokens
    return cost_usd(model, in_tokens, int(out), batch=True)


def _price(arm: Reviewer, prompt: str, out_tokens: float) -> float:
    """The estimate for one unit in a mix. xAI's go as single calls, at the full price."""
    return estimate_usd(arm.model, prompt, out_tokens) * (2 if arm.provider == "xai" else 1)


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
        if time.monotonic() >= deadline:
            # quiet: a look that never meant to wait (the merge refresh's), where a running batch is normal
            logger.log(logging.DEBUG if quiet else logging.WARNING, "batch %s still %s after %ss; will harvest next run",
                       batch_id, batch.processing_status, max_wait_s)
            return False
        logger.info("batch %s: %s (%d processing)", batch_id, batch.processing_status,
                    batch.request_counts.processing)
        time.sleep(poll_s)

    ledger = get_ledger()
    keys = cache.batch_request_keys(batch_id)
    # An outside provider that says it answered is owed for it, whether or not the answer can be read.
    held = ledger.held([_hold_key(batch_id, k) for k in keys]) if getattr(batch, "billed", False) else {}

    def charge_estimate(key: str) -> None:
        usd = held.get(_hold_key(batch_id, key), 0.0)
        out = int(output_tokens(model))  # as many as a review has, so the lane's measured mean stays what it was
        price = cost_usd(model, 1_000_000, 0, batch=True)  # 0 on a free tier
        rest = max(0.0, usd - cost_usd(model, 0, out, batch=True)) / price * 1e6 if price else 0
        stats.cost_usd += ledger.record(lane, model, int(rest), out, batch=True, key=f"batch:{batch_id}:{key}",
                                        note=f"{notes.get(key, '')} (no usage in the reply, estimate)")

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
        if cut_short(getattr(msg, "stop_reason", None)) or _parse_findings_json(text, unit) is None:
            stats.parse_failed += 1
            ends[result.custom_id] = ("failed", UNREADABLE)
        else:
            # custom_id is the cache key, so batches from earlier runs harvest correctly too.
            # The row records the model that answered, not this run's configured one.
            cache.put(result.custom_id, answered_by, text)
            stats.cached_new += 1
            ends[result.custom_id] = ("reviewed", "")
        if held and not any(msg.usage.values()):
            charge_estimate(result.custom_id)
            cache.mark_result_harvested(batch_id, result.custom_id)
            continue
        # Billed only once the result is stored, and marked right after, so a retry after a
        # failure here neither loses the review nor records its usage twice: a crash between the
        # two re-records under the same key, which the ledger ignores.
        stats.cost_usd += ledger.record_usage(lane, answered_by, msg.usage, batch=True,
                                              note=os.getenv("AI_AUDIT_SPEND_NOTE_PREFIX", "") + (
                                                  unit.repo or notes.get(result.custom_id, "")),
                                              key=f"batch:{batch_id}:{result.custom_id}")
        cache.mark_result_harvested(batch_id, result.custom_id)
    if held and (silent := [k for k in keys if k not in ends]):
        logger.error("batch %s: %s says it answered, and %d of %d replies are missing: charged at their estimate",
                     batch_id, model, len(silent), len(keys))
        for k in silent:
            charge_estimate(k)
            ends[k] = ("failed", NO_REPLY)
    cache.mark_harvested(batch_id)
    # the reservations made at submit, if any (an unanswered request's lapse on their own too)
    if keys:
        for k in keys:
            ends.setdefault(k, ("failed", "no answer in its batch"))
        ledger.release([_hold_key(batch_id, k) for k in keys])
    return True


def _nothing_readable(ends: dict[str, tuple[str, str]]) -> str:
    """Why a provider gets nothing more tonight after a batch that ended as *ends*, or "": it was paid and gave nothing
    that can be read, so its next batch would go the same way."""
    whys = [why for _, why in ends.values()]
    if any(state == "reviewed" for state, _ in ends.values()) or not any(w in (UNREADABLE, NO_REPLY) for w in whys):
        return ""
    return f"nothing in its last batch of {len(ends)} could be read" if (
        NO_REPLY in whys or len(whys) >= model_outage.FAILURES_IN_A_ROW) else ""


def _settle(gemini: GeminiBatches, cache: ReviewCache, name: str) -> str:
    """The id of a Gemini batch recorded under *name* before it was sent, its record and holds moved to it; "" when the
    API lists no such batch. Raises when it can't be listed."""
    if batch_id := gemini.find(name):
        _name_sent(cache, name, batch_id)
    return batch_id


def _name_sent(cache: ReviewCache, name: str, batch_id: str) -> None:
    """Move the record and the holds of the batch sent under *name* to its id. The record goes last: until it has, the
    batch is still found by *name*, so a failure at either step is made good by :func:`_settle`."""
    get_ledger().rename_holds({_hold_key(name, k): _hold_key(batch_id, k) for k in cache.batch_request_keys(name)})
    cache.rename_batch(name, batch_id)


def _forget(cache: ReviewCache, name: str) -> None:
    """Drop the record and the holds of a batch that was never made."""
    get_ledger().release([_hold_key(name, k) for k in cache.batch_request_keys(name)])
    cache.drop_batch(name)


def _keep(stats: BatchStats, what: str, write: Callable[[], None]) -> None:
    """Write part of the comparison's record. A failure doesn't stop the reviews, but it is an error in the log and in
    the run's metadata: a night missing from the record makes the comparison wrong, not just smaller."""
    try:
        write()
    except Exception as exc:
        logger.error("batch prefetch: %s not recorded, so the models' comparison lacks them", what, exc_info=True)
        if (lost := f"{what}: {type(exc).__name__}: {str(exc)[:200]}") not in stats.unrecorded:
            stats.unrecorded.append(lost)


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
        log = subprocess.run(["git", "-C", top, "log", "--first-parent", "--diff-merges=first-parent", "--no-renames",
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
    last_night = time.time() - review_arms.NIGHT_S
    earlier = [_hold_key(b, k) for b in cache.pending_batches(lane=GEMINI_LANE, before=last_night)
               for k in cache.batch_request_keys(b)]
    night_left = {p: review_arms.night_left(p, LANE, earlier=earlier) for p in {Reviewer(m, "").provider for m in mix.models}
                  if p != "anthropic"} if mix else {}  # before the harvest below: last night's batch isn't tonight's spend
    # one deadline for all the batches this run waits for: it has the run's lock, and its service a time limit
    until = time.monotonic() + (limits.count("scan.batch_max_wait_s") if max_wait_s is None else max_wait_s)

    def wait_left() -> int:
        return max(0, int(until - time.monotonic()))

    out: dict[str, tuple[str, str]] = {}  # providers that get nothing tonight, and why
    unread: set[str] = set()  # the units whose reply this run couldn't read: no other model gets them tonight
    held: set[str] = set()  # the units of Anthropic's batches that couldn't be read tonight, however old
    max_chars = limits.count("scan.max_unit_chars")

    client = None
    if not dry_run:
        import anthropic

        client = anthropic_sdk_client(max_retries=4)
        def ended_since(api: Any, batch_id: str, by: str, *waits: int, **kw: Any) -> None:
            """Harvest a batch of an earlier night, and record how it ended for each unit a mix dealt."""
            ends: dict[str, tuple[str, str]] = {}
            if _harvest(api, cache, batch_id, {}, by, stats, *waits, ends=ends, **kw):
                unread.update(k for k, (_, why) in ends.items() if why in (UNREADABLE, NO_REPLY))
                if isinstance(api, GeminiBatches) and (why := _nothing_readable(ends)):
                    logger.error("batch prefetch: %s gets nothing tonight: %s", by, why)
                    out[Reviewer(by, "").provider] = (model_outage.OFFLINE, why)
                _keep(stats, f"the results of batch {batch_id}", lambda: cache.add_deal_nights(ends))

        # Finish anything an earlier interrupted run left behind. A failure here doesn't put Anthropic out for the
        # night: the send that follows finds that out for itself, by the rules of model_outage.
        # Two different batches that couldn't be asked for (no connection or answer, or refused outright) end the
        # reading of Anthropic's: each could cost its full timeout. From the first on, a read gets a short one.
        reader, unasked = client, 0

        def not_read(exc: Exception) -> None:
            nonlocal reader, unasked
            if isinstance(exc, anthropic.APIConnectionError) or model_outage.refused(exc):
                reader, unasked = client.with_options(timeout=60, max_retries=1), unasked + 1

        expired = set(cache.pending_batches(lane=LANE, before=time.time() - RESULTS_KEPT_S))
        for batch_id in cache.pending_batches(lane=LANE):
            if unasked < 2:
                logger.info("harvesting batch %s from an earlier run", batch_id)
                try:
                    ended_since(reader, batch_id, model, poll_s, wait_left())
                    continue
                except Exception as exc:
                    logger.warning("batch %s not harvested now, its units wait: %s", batch_id, exc, exc_info=True)
                    not_read(exc)
                    if isinstance(exc, anthropic.NotFoundError):  # nothing to read: its units wait IN_FLIGHT_S at most
                        continue
            if batch_id not in expired:
                held.update(cache.batch_request_keys(batch_id))
        for batch_id in cache.pending_batches(lane=GEMINI_LANE):  # one look each: a running one is read another night
            gemini, by = GeminiBatches(), cache.batch_model(batch_id)
            try:
                if batch_id.startswith(UNSETTLED):  # its send got no clear answer, or the run died in it
                    if not (made := _settle(gemini, cache, batch_id)):
                        if batch_id in cache.pending_batches(before=last_night):  # else it may still turn up
                            _forget(cache, batch_id)
                        continue
                    batch_id = made
                ended_since(gemini, batch_id, by, 0, 0, quiet=True)
            except Exception as exc:
                logger.warning("gemini batch %s not harvested now: %s", batch_id, exc, exc_info=True)
        # The merge refresh's batches (lane audit) are harvested by the next background audit; this nightly
        # look collects any that ended with none since (batching switched off, a quiet repo), so their spend is
        # always recorded. It never waits on one still running.
        for batch_id in cache.pending_batches(lane=AUDIT_LANE):
            if unasked >= 2:
                break
            try:
                _harvest(reader, cache, batch_id, {}, model, stats, 0, 0, quiet=True)
            except Exception as exc:  # read again by the next refresh or night
                logger.warning("audit batch %s not harvested now: %s", batch_id, exc, exc_info=True)
                not_read(exc)

    in_flight = held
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
                usd = _price(arm, prompt, out_tokens[arm.model])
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
        def by_model(c: _Candidate, m: str) -> _Candidate:
            arm = Reviewer(m, c.arm.effort)
            return replace(c, arm=arm, key=arm.key(c.unit, probe.instructions), usd=_price(arm, c.prompt, out_tokens[m]))

        purse = _Purse(mix.models, night_left)
        purse.out |= out
        _mix_night(mix, candidates, stats, cache, client, write_state, by_model, purse, unread, dry_run=dry_run,
                   poll_s=poll_s, wait_left=wait_left)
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
        batch = create_batch(client, cache, chunk)
        cache.add_batch(batch.id, model, lane=LANE, keys=[r["custom_id"] for r in chunk])
        stats.batch_ids.append(batch.id)
        logger.info("submitted batch %s (%d requests)", batch.id, len(chunk))
        write_state({r["custom_id"] for r in requests[: i + len(chunk)]})
    for batch_id in stats.batch_ids:
        try:
            _harvest(client, cache, batch_id, units_by_id, model, stats, poll_s, wait_left())
        except Exception as exc:
            logger.warning("batch %s could not be read back, its units wait for another night: %s", batch_id, exc,
                           exc_info=True)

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
    own: _Candidate | None = None  # the unit as it was dealt, when this model took it over
    reason: str = ""  # why it was handed over

    def place(self) -> tuple[str, str, int]:
        return self.unit.repo, self.unit.file_path, self.unit.start_line

    def turn(self) -> tuple[bool, str]:
        """Its place in the order a budget is spent in: security-relevant units first, then by their hashes."""
        return not self.risky, self.unit_id

    @property
    def prompt(self) -> str:
        return "".join(b["text"] for b in self.blocks)


def _claude_params(c: _Candidate) -> dict[str, Any]:
    return claude_params(c.arm.model, c.arm.effort, c.blocks, where=c.unit.repo)


class _Purse:
    """What tonight's budgets have left, which providers' are used up, and which models are out and why. Only the last
    moves units to other models."""

    def __init__(self, models: Sequence[str], night_left: dict[str, float]) -> None:
        ledger = get_ledger()
        self.lane = self._lane_left()
        self.left: dict[str, float] = {}  # by provider, the lane's budget aside: that cut is place()'s, risky units last
        self.full: dict[str, str] = {}  # provider: which of our limits is used up
        self.out: dict[str, tuple[str, str]] = {}  # model or provider: (why it is out, "" if only unsure; the detail)
        self._names: dict[str, str] = {}
        for model in models:
            if (p := Reviewer(model, "").provider) in self.left:
                continue
            self.left[p], self._names[p] = ledger.remaining(None, model), f"{p}'s monthly budget"
            if p == "anthropic":
                continue
            if night_left[p] < self.left[p]:
                self.left[p], self._names[p] = night_left[p], f"{p}'s share of the night (spend.finder_night_usd.{p})"
            if not api_key(p):
                self.out[p] = (model_outage.OFFLINE, f"no API key for {p}")

    @staticmethod
    def _lane_left() -> float:
        ledger = get_ledger()
        cap, scope = ledger.caps().get(LANE), ledger.scope()
        return float("inf") if cap is None else (
            cap - ledger.spent(LANE, profile=scope) - ledger.reserved(LANE, profile=scope))

    def look_again(self) -> None:
        """Before units change hands: never more than the ledger has left by now."""
        self.lane = min(self.lane, self._lane_left())

    def why_out(self, arm: Reviewer) -> tuple[str, str] | None:
        return self.out.get(arm.provider) or self.out.get(arm.model)

    def usable(self, arm: Reviewer) -> bool:
        return not self.why_out(arm) and arm.provider not in self.full

    def hands_over(self, arm: Reviewer) -> bool:
        """Whether *arm*'s provider is out, for certain: not over a limit of ours, nor only unsure."""
        return bool((self.why_out(arm) or ("",))[0])

    def why_not(self, arm: Reviewer) -> str:
        """Why *arm* gets nothing more: our own limit, else its outage."""
        return self.full.get(arm.provider) or (self.why_out(arm) or ("", ""))[1]

    def take(self, c: _Candidate) -> bool:
        """Pay for *c*, unless its model is out or its provider's budget is used up."""
        return not self.why_out(c.arm) and self.covers(c)

    def covers(self, c: _Candidate) -> bool:
        """Take *c*'s estimate from its provider's budget. The first unit that doesn't fit ends that provider's night:
        letting later, smaller ones through would give the model the easy ones."""
        p = c.arm.provider
        if p in self.full:
            return False
        if c.usd > self.left[p]:
            self.full[p] = f"{self._names[p]} is used up"
            return False
        self.left[p] -= c.usd
        return True

    def give_back(self, c: _Candidate) -> None:
        self.left[c.arm.provider] += c.usd
        self.lane += c.usd


@dataclass
class _Night:
    """One night of a mix: which model does each unit, and how it ended."""
    mix: Any
    arms: dict[str, ArmStats]
    stats: BatchStats
    cache: ReviewCache
    purse: _Purse
    by_model: Callable[[_Candidate, str], _Candidate]
    unread: set[str]  # review keys whose last reply couldn't be read: paid for, so nobody else gets them
    ends: dict[str, tuple[str, str]]  # by review key: a state of llm_cache.DEAL_STATES, and why
    doing: dict[str, _Candidate] = field(default_factory=dict)  # by review key: the units a model has tonight
    sent: set[str] = field(default_factory=set)  # the review keys, under the models the units were dealt to

    def _hand_over(self, c: _Candidate) -> _Candidate | None:
        """*c*, whose own model is out, with a model that can pay for it, by the unit's hash between those that are not
        out and may see its repo, both looked up now."""
        own = c.own or c
        if own.key in self.unread:
            return None
        blocked = job_models.repo_block(c.unit.repo)
        while m := job_models.delegate(self.mix, c.unit_id, lambda m: (
                self.purse.usable(Reviewer(m, "")) and not blocked(m))):
            taker = replace(self.by_model(own, m), own=own, reason=(self.purse.why_out(own.arm) or ("", ""))[0])
            if self.purse.take(taker):
                return taker
        return None

    def place(self, units: list[_Candidate], *, back: bool = False) -> list[_Candidate]:
        """Give each of *units* to its model, and to the others what a model that is out can't do, security-relevant
        units first and then by the units' hashes. What our own limits don't cover waits. Then cut what the lane can't
        pay for, in the same order. *back*: they had a place, and their model then couldn't do them. Returns the units to
        send."""
        placed: list[tuple[_Candidate, _Candidate]] = []  # as it came in, as it goes out
        over = []
        for c in sorted(units, key=_Candidate.turn):
            if self.purse.take(c):
                placed.append((c, c))
            # a unit its own model's budget wouldn't have paid for tonight doesn't move because that model is out too
            elif self.purse.hands_over((c.own or c).arm) and (back or self.purse.covers(c)):
                over.append(c)
            else:
                self.wait(c, self.purse.why_not(c.arm))
        for c in over:
            if taker := self._hand_over(c):
                placed.append((c, taker))
            else:
                self.wait(c, (self.purse.why_out((c.own or c).arm) or ("", ""))[1])
        out: list[_Candidate] = []
        full = False
        for was, c in sorted(placed, key=lambda p: p[1].turn()):
            if full := full or c.usd > self.purse.lane:
                self.purse.left[c.arm.provider] += c.usd
                self.wait(was, "the batch review's monthly budget is used up")
                continue
            self.purse.lane -= c.usd
            if c is not was:
                reason, why = self.purse.why_out(was.arm) or ("", self.purse.why_not(was.arm))
                self.ends[was.key] = ("delegated", f"{reason}: {why}" if reason else why)
                self.arms[was.arm.model].why = why
            self.ends[c.key] = ("deferred", "")  # until it is sent
            self.doing[c.key] = c
            out.append(c)
        return out

    def wait(self, c: _Candidate, why: str) -> None:
        own = c.own or c
        if c.own:
            self.ends.pop(c.key, None)
        self.ends[own.key] = ("deferred", why)
        self.arms[own.arm.model].why = why

    def record_deals(self, units: Iterable[_Candidate]) -> None:
        rows = [{"key": c.key, "unit": c.unit_id, "repo": c.unit.repo, "mix": self.mix.name, "model": c.arm.model,
                 "effort": c.arm.effort, "first": c.dealt.first, "reason": c.reason or c.dealt.reason,
                 "opted_in": int(not c.closed), "risky": int(c.risky), "chars": len(c.unit.raw_text)}
                for c in units if c.dealt]
        _keep(self.stats, "tonight's deals", lambda: self.cache.add_deals(rows))

    def was_sent(self, units: Iterable[_Candidate], *, back: bool = False) -> None:
        """Count *units* as sent, or with *back* as not sent after all."""
        n = 0
        for c in units:
            n += 1
            self.ends[c.key] = ("deferred" if back else "sent", "")
            (self.sent.discard if back else self.sent.add)((c.own or c).key)
            self.arms[c.arm.model].sent += -1 if back else 1
        self.stats.submitted += -n if back else n

    def count(self, units: list[_Candidate], *, dry_run: bool) -> None:
        for a in self.arms.values():
            a.deferred = a.delegated = a.taken = 0
        for c in {c.key: c for c in (*units, *self.doing.values())}.values():
            if end := self.ends.get(c.key):
                a = self.arms[c.arm.model]
                a.taken += c.own is not None
                a.delegated += end[0] == "delegated"
                a.deferred += end[0] == "deferred" and not (dry_run and c.key in self.doing)
                a.estimated_usd += c.usd * (c.key in self.doing and end[0] != "delegated")
        self.stats.deferred_for_budget = sum(a.deferred for a in self.arms.values())
        self.stats.estimated_usd = sum(a.estimated_usd for a in self.arms.values())


def _mix_night(mix: Any, candidates: list[_Candidate], stats: BatchStats, cache: ReviewCache, client: Any,
               write_state: Any, by_model: Callable[[_Candidate, str], _Candidate], purse: _Purse, unread: set[str], *,
               dry_run: bool, poll_s: int, wait_left: Callable[[], int]) -> None:
    """Send each candidate to its own model, what a model that is out has left to the others, and read back what
    answers. *by_model* gives a candidate as another model would get it; *wait_left* is the time the run still has."""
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
    night = _Night(mix, arms, stats, cache, purse, by_model, unread,
                   {c.key: ("deferred", "") for c in candidates})
    chosen = night.place(candidates)
    logger.info("batch prefetch (mix %s): %d units, %d cached, %d in flight, %d oversize skipped, %d to review (~$%.2f "
                "est.), %d deferred for budget, %d deferred while their %d file(s) churn", mix.name, stats.units,
                stats.already_cached, stats.in_flight, stats.skipped_oversize, len(chosen), sum(c.usd for c in chosen),
                len(candidates) - len(chosen), stats.deferred_churn, len(stats.deferred_churn_files))
    if not dry_run:
        night.record_deals(candidates)
        batches: list[tuple[Any, str, str, bool]] = []  # client, batch id, model, outside
        try:
            while chosen:  # each round again puts one more model out or budget at its end, so it ends
                night.record_deals(c for c in chosen if c.own)
                back = _send_mix(chosen, night, client, batches)
                write_state(night.sent)
                for c in back:
                    night.purse.give_back(c)
                if back and not wait_left():
                    for c in back:
                        night.wait(c, "the run's time is up")
                    break
                night.purse.look_again()
                chosen = night.place(back, back=True)
            _read_mix(batches, night, poll_s=poll_s, wait_left=wait_left)
        finally:
            _keep(stats, "tonight's results", lambda: cache.add_deal_nights(night.ends))
    night.count(candidates, dry_run=dry_run)
    stats.arms = {m: {k: round(v, 4) if isinstance(v, float) else v for k, v in vars(a).items()}
                  for m, a in arms.items()}
    for m, row in stats.arms.items():
        logger.info("batch prefetch arm %s: %s", m, row)


def _send_mix(chosen: list[_Candidate], night: _Night, client: Any,
              batches: list[tuple[Any, str, str, bool]]) -> list[_Candidate]:
    """Send *chosen*, adding to *batches*. Returns the units, not sent, of the models that turned out to be out or over a
    limit of ours: ``_Night.place`` says which others take."""
    by_model: dict[str, list[_Candidate]] = {}
    for c in chosen:
        by_model.setdefault(c.arm.model, []).append(c)
    gemini = GeminiBatches()
    back: list[_Candidate] = []

    def submitted(api: Any, batch_id: str, part: list[_Candidate], lane: str) -> None:
        model = part[0].arm.model
        night.was_sent(part)  # first: whatever fails from here on, the batch exists
        night.stats.batch_ids.append(batch_id)
        batches.append((api, batch_id, model, api is gemini))
        if lane:  # a Gemini batch is recorded before it is sent
            night.cache.add_batch(batch_id, model, lane=lane, keys=[c.key for c in part],
                                  notes={c.key: c.unit.repo for c in part})
        logger.info("submitted %s batch %s (%d requests)", model, batch_id, len(part))

    xai: list[_Candidate] = []
    for model, mine in by_model.items():
        mine.sort(key=_Candidate.place)  # a repo's units together, to share the cached prompt prefix
        if mine[0].arm.provider == "xai":
            xai += mine
            continue
        try:
            if mine[0].arm.provider == "gemini":
                for requests in _gemini_parts(mine):
                    keys = {r["metadata"]["key"] for r in requests}
                    part = [c for c in mine if c.key in keys]
                    submitted(gemini, _send_gemini(gemini, night, model, part, requests), part, "")
            else:
                for i in range(0, len(mine), MAX_REQUESTS_PER_BATCH):
                    part = mine[i : i + MAX_REQUESTS_PER_BATCH]
                    batch = create_batch(client, night.cache,
                                         [{"custom_id": c.key, "params": _claude_params(c)} for c in part])
                    submitted(client, batch.id, part, LANE)
        except Exception as exc:
            why = f"could not be sent its units: {model_outage.key_refused(exc) or f'{type(exc).__name__}: {str(exc)[:200]}'}"
            rest = [c for c in mine if night.ends[c.key][0] != "sent"]
            if isinstance(exc, BudgetExceeded):  # our own limit, which another process may have used up since
                night.purse.full[mine[0].arm.provider] = f"our own budget refused it: {exc}"[:200]
                back += rest
                logger.warning("batch prefetch: %s has %d units our budget doesn't cover: %s", model, len(rest), exc)
                continue
            reason = model_outage.out(exc)  # "" for BatchMaybeSent
            night.purse.out[mine[0].arm.provider if model_outage.refused(exc) else model] = (reason, why)
            night.arms[model].why = why
            if reason:
                back += rest
            else:  # the batch may exist, so nobody else gets its units
                night.ends.update(dict.fromkeys((c.key for c in rest), ("deferred", why)))
            logger.warning("batch prefetch: %s could not be sent %d units, which %s", model, len(rest),
                           f"others take over: it is {reason}" if reason else "wait for another night", exc_info=True)
    return back + (_review_xai(xai, night) if xai else [])


def _send_gemini(gemini: GeminiBatches, night: _Night, model: str, part: list[_Candidate],
                 requests: list[dict[str, Any]]) -> str:
    """Send one batch and return its id. Its name, units and money are recorded before it goes, so one that Google took
    is known whatever happens next: without a clear answer, or when its id can't be recorded, it is looked up by name,
    now or the next night (then the name is returned). Raises when it certainly wasn't taken, with nothing left recorded."""
    name = f"{UNSETTLED}{uuid.uuid4().hex}"
    # BudgetExceeded: another process spent it since, and nothing is sent
    get_ledger().reserve(LANE, {_hold_key(name, c.key): c.usd for c in part}, model=model, ttl_s=IN_FLIGHT_S)
    night.cache.add_batch(name, model, lane=GEMINI_LANE, keys=[c.key for c in part],
                          notes={c.key: c.unit.repo for c in part})
    try:
        batch_id = gemini.create(model, requests, name)
    except Exception as exc:
        if not model_outage.unclear(exc):
            _forget(night.cache, name)
            raise
        logger.warning("gemini batch %s: its send got no clear answer (%s), looking for it", name, exc)
        try:
            return _settle(gemini, night.cache, name) or name
        except Exception as missing:
            logger.warning("gemini batch %s can't be looked up now: %s", name, missing, exc_info=True)
            return name
    try:
        _name_sent(night.cache, name, batch_id)
    except Exception:  # Google has it: never a failed send
        logger.warning("gemini batch %s was sent as %s, which couldn't be recorded: it is looked up by name", batch_id,
                       name, exc_info=True)
        return name
    return batch_id


def _read_mix(batches: list[tuple[Any, str, str, bool]], night: _Night, *, poll_s: int,
              wait_left: Callable[[], int]) -> None:
    """Read the night's batches back, all of them inside the time the run has left."""
    units = {k: c.unit for k, c in night.doing.items()}
    outside_until = time.monotonic() + min(wait_left(), limits.count("scan.outside_batch_max_wait_s"))
    for api, batch_id, model, outside in sorted(batches, key=lambda b: b[3]):  # Claude's first: they end sooner
        got, ends = BatchStats(), {}
        arm, keys = night.arms[model], night.cache.batch_request_keys(batch_id)
        wait = max(0, int(outside_until - time.monotonic())) if outside else wait_left()
        try:
            if batch_id.startswith(UNSETTLED):
                if not (made := _settle(api, night.cache, batch_id)):
                    raise RuntimeError("its send got no clear answer, and the provider lists no such batch yet")
                batch_id = made
            ended = _harvest(api, night.cache, batch_id, units, model, got, poll_s, wait, ends=ends)
        except Exception as exc:
            ended = False
            arm.why = f"could not be read back: {type(exc).__name__}: {str(exc)[:200]}"
            logger.warning("batch prefetch: %s could not be read back, its units wait for another night", model, exc_info=True)
            for k in keys:  # sent, and not read back: nobody knows yet
                night.ends[k] = ends.get(k, ("sent", arm.why))
        else:
            night.ends.update(ends if ended else dict.fromkeys(keys, ("running", "")))
        arm.cost_usd += got.cost_usd
        arm.reviewed += got.cached_new
        if ended:
            arm.failed += len(keys) - got.cached_new
        else:
            arm.running += len(keys) - got.cached_new
        for name in ("cached_new", "parse_failed", "errored", "cost_usd"):
            setattr(night.stats, name, getattr(night.stats, name) + getattr(got, name))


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


_FENCED = re.compile(r"\A```\w*\s(.*)```\Z", re.DOTALL)


def _grok_answered(text: str, unit: CodeUnit) -> bool:
    """Whether a Grok reply is a review: it holds a finding, or it is an empty array and nothing else. The parser also
    takes the brackets in "I'll open items[0] first" for an array, and an early stop would pass for a clean unit."""
    if _parse_findings_json(text, unit):
        return True
    whole = text.strip()
    if fenced := _FENCED.match(whole):
        whole = fenced[1]
    return "".join(whole.split()) == "[]"


def _review_xai(mine: list[_Candidate], night: _Night) -> list[_Candidate]:
    """Review *mine* with single calls, :data:`XAI_WORKERS` at a time, until they are done, a limit of ours is used up, or
    the model is out: it is refused, or ``FAILURES_IN_A_ROW`` calls in a row failed. Returns the units it then has left,
    the ones it turned away in that row included. Its own units go before those it took over, and
    security-relevant ones first in each: what a limit leaves waits."""
    lock = threading.Condition()
    active = ended = failures = 0
    turned_away: list[_Candidate] = []  # since the last answer: failed, and certainly not taken
    left: list[_Candidate] = []
    stop = False
    stats = night.stats

    def end(arm: Reviewer, reason: str, why: str) -> None:
        """No more calls tonight. *reason*: why the model is out, "" when it is only a limit of ours."""
        nonlocal stop
        stop = True
        if reason:
            night.purse.out[arm.provider] = (reason, why)
        else:
            night.purse.full[arm.provider] = why
        night.arms[arm.model].why = why
        logger.warning("batch prefetch: %s is %s: %s", arm.model,
                       f"{reason}, others take over its units" if reason else "over a limit of ours, its units wait", why)
        lock.notify_all()

    def call(c: _Candidate) -> outside_models.XaiReview | None:
        """The answer, or None when the night ended before *c* was sent. Each call holds a high estimate while it runs, many
        times what most cost, so a budget is spent only once it refuses a call with no other under way."""
        nonlocal active, ended
        while True:
            with lock:
                while not stop and review_arms.night_left("xai", LANE) <= 0:  # what the calls cost, not their estimates
                    if active:
                        lock.wait()
                    else:
                        end(c.arm, "",
                            "xai's share of the night (spend.finder_night_usd.xai) is used up")
                if stop:
                    return None
                active += 1
                before = ended
                night.was_sent([c])
            refusal: BudgetExceeded | None = None
            try:
                return outside_models.xai_review(c.arm.model, c.arm.effort, c.unit.repo, c.prompt, lane=LANE,
                                                 note=c.unit.repo, review_key=c.key,
                                                 readable=lambda text: _grok_answered(text, c.unit))
            except BudgetExceeded as exc:  # refused here, before it was sent
                refusal = exc
            finally:
                with lock:
                    active -= 1
                    ended += refusal is None
                    lock.notify_all()
            with lock:
                night.was_sent([c], back=True)
                if not active and ended == before and not stop:
                    end(c.arm, "", f"our own budget refused it: {refusal}"[:200])
                lock.wait_for(lambda: stop or not active or ended != before)

    def one(c: _Candidate) -> None:
        nonlocal failures
        arm = night.arms[c.arm.model]
        try:
            got = call(c)
            if got is None:
                with lock:
                    left.append(c)
                return
        except Exception as exc:
            logger.warning("batch prefetch: %s failed on one unit", c.arm.model, exc_info=True)
            why = model_outage.key_refused(exc) or f"{type(exc).__name__}: {str(exc)[:200]}"
            with lock:
                arm.failed += 1
                stats.errored += 1
                failures += 1
                night.sent.discard((c.own or c).key)
                night.ends[c.key] = ("failed", why)
                arm.why = arm.why or why
                if model_outage.never_sent(exc):
                    turned_away.append(c)
                reason = model_outage.refused(exc) or (
                    model_outage.OFFLINE if failures >= model_outage.FAILURES_IN_A_ROW else "")
                if reason and not stop:
                    end(c.arm, reason, why)
            return
        ok = _grok_answered(got.text, c.unit)
        why = "" if ok else UNREADABLE
        if ok:
            try:
                night.cache.put(c.key, c.arm.model, got.text)
            except Exception as exc:  # this review is lost, not the night's others
                logger.error("batch prefetch: a review by %s could not be stored", c.arm.model, exc_info=True)
                ok, why = False, f"its answer couldn't be stored: {type(exc).__name__}: {str(exc)[:200]}"
        with lock:
            if not stop:
                failures = 0
                turned_away.clear()
            arm.cost_usd += got.usd
            stats.cost_usd += got.usd
            arm.asked_again += got.asked_again
            again = "asked again" if got.asked_again else ""
            no_second = f"no second answer: {got.no_second}" if got.no_second else ""
            arm.why = arm.why or no_second
            night.ends[c.key] = ("reviewed" if ok else "failed", ", ".join(w for w in (why, again, no_second) if w))
            if ok:
                arm.reviewed += 1
                stats.cached_new += 1
            else:
                arm.failed += 1
                stats.parse_failed += why == UNREADABLE
                stats.errored += why != UNREADABLE

    with ThreadPoolExecutor(max_workers=XAI_WORKERS) as pool:
        list(pool.map(one, sorted(mine, key=lambda c: (c.own is not None, *c.turn()))))
    if not stop:
        return []
    night.was_sent(turned_away, back=True)
    stats.errored -= len(turned_away)
    for c in turned_away:
        night.arms[c.arm.model].failed -= 1
    return left + turned_away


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
RESEND_AFTER_S = (30, 60)  # waits before a batch that got a server error, and isn't listed, is sent again
_FIND_SENT_MAX_PAGES = 20  # pages of 100 read to find an unanswered send before calling it unknown


class BatchNotSent(RuntimeError):
    """The API refused to create the batch: nothing was sent."""


class BatchMaybeSent(RuntimeError):
    """The send failed without an answer, and the API's batch list doesn't settle it: the batch may exist."""


def _unanswered(exc: BaseException) -> bool:
    """Whether *exc* leaves open that the API took the batch: no answer after connecting, a request timeout
    (408) or a server error. Any other refusal (4xx), an overloaded answer (529) or a connection never made sent nothing."""
    import anthropic

    if isinstance(exc, anthropic.APIConnectionError):  # APITimeoutError included
        return not model_outage.not_connected(exc)
    return isinstance(exc, anthropic.APIStatusError) and (
        exc.status_code == 408 or exc.status_code >= 500 and exc.status_code != 529)


def create_batch(client: Any, cache: ReviewCache, requests: list[dict[str, Any]]) -> Any:
    """Create a Message Batch. A send that was certainly not taken is repeated by ``model_outage.send_safely``.

    After a server error the API may have made the batch: it is looked for in the API's list, and only when the list
    was read and doesn't have it is it sent again, at most ``len(RESEND_AFTER_S)`` times, after a wait and a second
    look. A batch the API lists later than that can still be paid for twice. After no answer at all it is looked for
    and not sent again. BatchMaybeSent: it may exist, so its units are for nobody else."""
    once, since = client.with_options(max_retries=0), time.time()
    maybe = False  # one of the sends may have been taken
    for wait in (*RESEND_AFTER_S, None):
        try:
            return model_outage.send_safely(lambda: once.messages.batches.create(requests=requests), "a message batch",
                                     lambda exc: model_outage.may_resend(exc) and not _unanswered(exc))
        except Exception as exc:
            if not maybe and not _unanswered(exc):
                raise
            maybe = True
            batch = _find_sent(client, cache, len(requests), since)
            if batch is None and (wait is None or model_outage.told_not_to_retry(exc)
                                  or getattr(exc, "status_code", None) not in (500, 502, 503, 504)):
                # it may still land after the listing
                raise BatchMaybeSent(f"no clear answer and no batch listed yet: {type(exc).__name__}: {exc}") from exc
            logger.warning("a message batch's send failed (%s): %s", exc,
                           f"it was sent, as {batch.id}" if batch else f"not listed, looking again in {wait}s")
        if batch is None and wait:
            model_outage.pause(wait)
            batch = _find_sent(client, cache, len(requests), since)
        if batch is not None:
            return batch
    raise AssertionError("unreachable")


def _find_sent(client: Any, cache: ReviewCache, n: int, since: float) -> Any:
    """The batch a send with no answer made: the one of *n* requests the API created from *since* on that the cache
    doesn't hold. None when the API lists none (which doesn't prove none was made); BatchMaybeSent when it can't be
    listed or there are several.
    The listing (newest first) is read page by page until it passes *since*, so a busy account can't hide it."""
    try:
        batches = client.messages.batches
        listed: list[Any] = []
        page = batches.list(limit=100)
        for _ in range(_FIND_SENT_MAX_PAGES):
            data = list(page.data)
            listed += data
            if getattr(page, "has_more", False) and not data:  # an empty page with more behind it: not a listing that ended
                raise BatchMaybeSent("the API's batch listing came back empty before its end")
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
    try:
        batch = create_batch(llm.anthropic_client(), cache,
                             [{"custom_id": k, "params": p} for k, p in queue.items.items()])
    except BatchMaybeSent:  # unsettled, so the hold stays
        raise
    except Exception as exc:
        ledger.release(list(held))
        raise BatchNotSent(str(exc)) from exc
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
