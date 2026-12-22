"""Pre-fill the review cache through the Anthropic Message Batches API (50% price).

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
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from auditor import limits
from auditor.chunker import extract_code_units
from auditor.config import RepoConfig
from auditor.contracts import CodeUnit
from auditor.ecosystem_briefing import build_repo_briefing
from auditor.llm_cache import ReviewCache
from auditor.llm_client import BatchQueue, LLMClient, _parse_findings_json
from auditor.repo_paths import rel_path
from auditor.repo_resolver import resolve_scan_root
from auditor.repo_scanner import scan_repo
from auditor.spend_ledger import PRICES, cost_usd, get_ledger
from auditor.textio import LENIENT_TEXT

logger = logging.getLogger(__name__)

LANE = "audit_batch"
MAX_REQUESTS_PER_BATCH = 5000  # API allows 100k / 256 MB; smaller batches finish sooner
# Output tokens per review (incl. thinking) when the ledger has too few calls to measure them. The Opus figure is
# the nightly scan's mean over 2026-11-13..12-03 (38,650 calls); the 11-13 eval's 700 made every prefetch estimate
# about twice its real cost, so units were deferred "for budget" with money left.
# The 5.6 figures are their predecessors', until the ledger has measured calls of their own.
EST_OUTPUT_TOKENS = {"claude-haiku-5-5": 1100, "claude-sonnet-5-5": 800, "claude-sonnet-5-6": 800,
                     "claude-opus-5-5": 240, "claude-opus-5-6": 240}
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


def output_tokens(model: str, ledger: Any = None, *, lane: str = LANE) -> float:
    """Output tokens to expect per review: measured from *lane*'s recent calls, else the fallback figure."""
    measured = (ledger or get_ledger()).mean_output_tokens(lane, model)
    return measured if measured is not None else EST_OUTPUT_TOKENS.get(model, 1000)


def estimate_usd(model: str, prompt: str, out_tokens: float | None = None) -> float:
    in_tokens = int(len(prompt) / CHARS_PER_TOKEN)
    out = EST_OUTPUT_TOKENS.get(model, 1000) if out_tokens is None else out_tokens
    return cost_usd(model, in_tokens, int(out), batch=True)


def _harvest(client: Any, cache: ReviewCache, batch_id: str, units_by_id: dict[str, CodeUnit],
             model: str, stats: BatchStats, poll_s: int, max_wait_s: int, *, quiet: bool = False) -> bool:
    """Wait for a batch, write parseable results to the cache. False if it didn't finish in time. Charged to the
    lane the batch was submitted for (the nightly prefetch's, or the merge refresh's ``audit``)."""
    lane = cache.batch_lane(batch_id)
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
            continue
        if result.result.type != "succeeded":
            stats.errored += 1
            continue
        msg = result.result.message
        unit = units_by_id.get(result.custom_id) or _placeholder_unit()
        answered_by = getattr(msg, "model", None) or model
        text = "".join(b.text for b in msg.content if b.type == "text")
        if _parse_findings_json(text, unit) is None:
            stats.parse_failed += 1
        else:
            # custom_id is the cache key, so batches from earlier runs harvest correctly too.
            # The row records the model that answered, not this run's configured one.
            cache.put(result.custom_id, answered_by, text)
            stats.cached_new += 1
        # Billed only once the result is stored, and marked right after, so a retry after a
        # failure here neither loses the review nor records its usage twice: a crash between the
        # two re-records under the same key, which the ledger ignores.
        stats.cost_usd += ledger.record_usage(lane, answered_by, msg.usage, batch=True,
                                              note=os.getenv("AI_AUDIT_SPEND_NOTE_PREFIX", "") + (
                                                  unit.repo or notes.get(result.custom_id, "")),
                                              key=f"batch:{batch_id}:{result.custom_id}")
        cache.mark_result_harvested(batch_id, result.custom_id)
    cache.mark_harvested(batch_id)
    if lane == AUDIT_LANE:  # the reservations made at submit (an unanswered request's lapse on their own too)
        ledger.release([_hold_key(batch_id, k) for k in cache.batch_request_keys(batch_id)])
    return True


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
                     dry_run: bool = False) -> BatchStats:
    """Review every uncached unit via the Batches API. No-op unless the provider is anthropic."""
    stats = BatchStats()
    probe = LLMClient()
    if probe.provider != "anthropic":
        logger.info("batch prefetch skipped: provider is %s, not anthropic", probe.provider)
        return stats
    cache = probe.cache
    if cache is None:
        logger.info("batch prefetch skipped: review cache disabled")
        return stats
    model = probe.model
    if model not in PRICES:
        raise ValueError(f"no price for {model}; add it to config/models.yaml")
    max_wait_s = max_wait_s or limits.count("scan.batch_max_wait_s")
    max_chars = limits.count("scan.max_unit_chars")

    client = None
    if not dry_run:
        import anthropic

        client = anthropic.Anthropic(max_retries=4)
        # Finish anything an earlier interrupted run left behind.
        for batch_id in cache.pending_batches(lane=LANE):
            logger.info("harvesting batch %s from an earlier run", batch_id)
            _harvest(client, cache, batch_id, {}, model, stats, poll_s, max_wait_s)
        # The merge refresh's batches (lane audit) are harvested by the next background audit; this nightly
        # look collects any that ended with none since (batching switched off, a quiet repo), so their spend is
        # always recorded. It never waits on one still running.
        for batch_id in cache.pending_batches(lane=AUDIT_LANE):
            try:
                _harvest(client, cache, batch_id, {}, model, stats, 0, 0, quiet=True)
            except Exception as exc:  # read again by the next refresh or night
                logger.warning("audit batch %s not harvested now: %s", batch_id, exc, exc_info=True)

    candidates: list[tuple[bool, float, str, list[dict[str, Any]], CodeUnit]] = []
    out_per_review = output_tokens(model)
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
        churn = churning_files(root, now=now) if defer_churn else set()
        scanned.add(repo.name)
        for f in files:
            resolved = Path(f).resolve()
            state_key = f"{repo.name}::{resolved}"
            for unit in extract_code_units(repo.name, f):
                stats.units += 1
                key = llm.cache_key(unit)
                if key in seen or cache.has(key, *llm.legacy_cache_keys(unit)):
                    stats.already_cached += 1
                    continue
                seen.add(key)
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
                    overdue.setdefault(state_key, first)
                    overdue_units.setdefault(state_key, set()).add(key)
                # 1-hour breakpoints: batch requests run in parallel and in no set order, so a
                # 5-minute entry can expire before the rest of the repo reaches it.
                blocks = llm.build_prompt_blocks(unit, repo_path=str(root), ttl="1h")
                prompt = "".join(b["text"] for b in blocks)
                candidates.append((bool(RISKY.search(unit.raw_text)), estimate_usd(model, prompt, out_per_review),
                                   key, blocks, unit))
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

    # Fit to the lane budget: security-relevant units first, then smallest first.
    budget = get_ledger().remaining(LANE)
    candidates.sort(key=lambda c: (not c[0], c[1]))
    chosen, spend = [], 0.0
    for c in candidates:
        if spend + c[1] > budget:
            stats.deferred_for_budget += 1
            continue
        chosen.append(c)
        spend += c[1]
    stats.estimated_usd = spend
    logger.info(
        "batch prefetch (%s, effort=%s): %d units, %d cached, %d oversize skipped, %d to review "
        "(~$%.2f est.), %d deferred for budget ($%.2f left in lane), %d deferred while their %d file(s) churn",
        model, probe.effort, stats.units, stats.already_cached, stats.skipped_oversize,
        len(chosen), spend, stats.deferred_for_budget, budget, stats.deferred_churn,
        len(stats.deferred_churn_files),
    )
    if dry_run or not chosen:
        return stats

    # Submit each repo's units together (then by file), so a batch holds runs of requests that
    # share the cached overview + repo briefing rather than the budget-fit order's mix.
    chosen.sort(key=lambda c: (c[4].repo, c[4].file_path, c[4].start_line))
    units_by_id = {c[2]: c[4] for c in chosen}
    # the sync call's request (same model and effort for every repo), credentials screened: built only now, so a
    # dry run never needs the detector
    requests = [{"custom_id": c[2], "params": probe.request_params(c[3])} for c in chosen]
    stats.submitted = len(requests)
    for i in range(0, len(requests), MAX_REQUESTS_PER_BATCH):
        chunk = requests[i : i + MAX_REQUESTS_PER_BATCH]
        batch = client.messages.batches.create(requests=chunk)
        cache.add_batch(batch.id, model, lane=LANE)
        stats.batch_ids.append(batch.id)
        logger.info("submitted batch %s (%d requests)", batch.id, len(chunk))
        write_state({r["custom_id"] for r in requests[: i + len(chunk)]})
    for batch_id in stats.batch_ids:
        _harvest(client, cache, batch_id, units_by_id, model, stats, poll_s, max_wait_s)

    logger.info("batch prefetch done: %d new reviews cached, %d parse failures, %d errored, $%.2f actual",
                stats.cached_new, stats.parse_failed, stats.errored, stats.cost_usd)
    return stats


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
