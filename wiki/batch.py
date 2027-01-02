"""Run model requests through the Message Batches API (50% price), safely across restarts.

Each request's ``custom_id`` is derived from a hash of its exact parameters, and every finished
result is written to ``reports/wiki/_results/<custom_id>.json`` as soon as it is harvested.
So a rerun never pays twice for the same request: finished results are reused, submitted but
unharvested batches (``_batches.json``) are harvested instead of resubmitted, and a changed input
gets a new id. Spend is priced before submitting, checked against the ``wiki`` lane, and the
real usage is recorded in the spend ledger when results arrive.

``mode="sync"`` sends the same requests one by one through the streaming Messages API (full
price): useful for a quick look at one repo without waiting for a batch.
"""
from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from argus_cortex.fs import safe_join, safe_name

from auditor import secret_screen
from auditor.fsutil import atomic_write_text
from auditor.spend_ledger import BudgetExceeded, cost_usd, get_ledger

logger = logging.getLogger(__name__)

LANE = "wiki"
CHARS_PER_TOKEN = 3.5
MAX_REQUESTS_PER_BATCH = 2000
# A batch is recorded in _batches.json under an intent key before it is submitted, then re-keyed by its id.
# An intent key left behind (a crash, or a failure whose outcome is unknown) is reconciled against the API's
# batch list once it is older than INTENT_GRACE_S, so a runner still between the two writes is never raced.
INTENT_PREFIX = "intent-"
INTENT_GRACE_S = 15 * 60


def request_id(prefix: str, params: dict[str, Any]) -> str:
    """Stable id for these exact params (batch custom_ids allow [a-zA-Z0-9_-]{1,64}).

    A cache_control TTL is left out: it changes the price, not the reply, so retuning it must
    not make stored results look new and get paid for again.
    """
    digest = hashlib.sha1(json.dumps(_without_cache_ttl(params), sort_keys=True,
                                     default=str).encode()).hexdigest()[:20]
    return f"{prefix[:40]}-{digest}"


def _without_cache_ttl(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: ({"type": v.get("type")} if k == "cache_control" and isinstance(v, dict)
                    else _without_cache_ttl(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [_without_cache_ttl(v) for v in value]
    return value


def estimate_usd(params: dict[str, Any], output_tokens: int, *, batch: bool = True) -> float:
    chars = len(json.dumps(params.get("system", ""), default=str)) + len(json.dumps(params["messages"], default=str))
    return cost_usd(params["model"], int(chars / CHARS_PER_TOKEN), output_tokens, batch=batch)


def _screened(req: Request) -> dict[str, Any]:
    """*req*'s params as sent: committed credentials replaced (``auditor/secret_screen.py``). Its custom_id stays the
    hash of the params as built, so a result stored before the screen is still found."""
    return secret_screen.screen_request(req.params, where=req.note)


def _gone(exc: BaseException) -> bool:
    """The API says this batch (or its results) will never be retrievable: deleted, expired, or
    owned by another key or workspace (404 / 403), as opposed to a transient failure."""
    return getattr(exc, "status_code", None) in (403, 404)


def _usage_limited(exc: BaseException) -> bool:
    """The API refused because the workspace hit its spend limit set in the Anthropic Console: a 400
    that no retry fixes until the limit is raised, so it ends the stage like the local lane budget."""
    return getattr(exc, "status_code", None) == 400 and "usage limit" in str(exc).lower()


def _usage_limit_stop(stage: str, exc: BaseException) -> BudgetExceeded:
    return BudgetExceeded(f"{LANE} {stage}: the Anthropic workspace usage limit was reached ({exc})"[:500])


@dataclass
class Request:
    custom_id: str
    params: dict[str, Any]
    est_usd: float
    note: str  # spend-ledger note, e.g. "wiki:argus-cortex"


@dataclass
class Result:
    custom_id: str
    text: str | None = None
    stop_reason: str | None = None
    error: str | None = None
    cost: float = 0.0
    # The ledger charge still owed for this reply ({model, usage, batch, note, key}), set while the
    # reply is stored before it is charged. A process that dies in between leaves it set, and
    # whoever next reads the result charges it (``Runner._settle``). Absent (None) = charged,
    # which is also how a result stored before this field existed reads. ``key`` is the ledger's
    # idempotency key (batch id + custom_id, or the message id): the ledger write and the store that
    # clears ``unpaid`` aren't one transaction, so a crash between them is charged again on the next
    # read, and the key makes that second write a no-op. Results stored before keys have none.
    unpaid: dict[str, Any] | None = None
    # The reply's token usage (``_usage_dict``), kept after it is charged so a caller can report tokens. Absent on
    # results stored before this field existed and on errors.
    usage: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.text is not None and self.error is None and self.stop_reason == "end_turn"


_RESULT_FIELDS = frozenset(f.name for f in dataclasses.fields(Result))
_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def _usage_dict(usage: Any) -> dict[str, Any]:
    """A JSON-able copy of an API usage object, enough for ``SpendLedger.record_usage``."""
    if isinstance(usage, dict):
        return dict(usage)
    dump = getattr(usage, "model_dump", None)
    if callable(dump):
        try:
            out = dump()
            json.dumps(out)
            return out
        except (TypeError, ValueError):
            pass
    out = {k: int(getattr(usage, k, 0) or 0) for k in _USAGE_KEYS}
    split = getattr(usage, "cache_creation", None)
    if split is not None:
        h1 = split.get("ephemeral_1h_input_tokens") if isinstance(split, dict) else getattr(split, "ephemeral_1h_input_tokens", 0)
        out["cache_creation"] = {"ephemeral_1h_input_tokens": int(h1 or 0)}
    return out


def _write_atomic(path: Path, text: str) -> None:
    """Write via a temp file unique to this writer, then replace: concurrent writers never share
    (or steal) a temp path, and a reader never sees a truncated file."""
    atomic_write_text(path, text)


class StateUnreadable(RuntimeError):
    """``_batches.json`` exists but can't be read or parsed: fix or move it by hand; it is never overwritten."""


class RunInProgress(RuntimeError):
    """Another exclusive runner on this root is mid-run: run again once it has finished."""


@dataclass
class StageStats:
    requested: int = 0
    reused: int = 0
    submitted: int = 0
    est_usd: float = 0.0
    cost_usd: float = 0.0
    failed: int = 0
    batch_ids: list[str] = field(default_factory=list)


class Runner:
    def __init__(self, output_dir: str | Path, *, mode: str = "batch", client: Any = None,
                 poll_s: int = 30, max_wait_s: int = 6 * 3600, concurrency: int = 4,
                 lane: str = LANE, subdir: str = "wiki", exclusive: bool = False):
        """*lane* is the spend-ledger lane checked and charged; *subdir* (under *output_dir*)
        holds this runner's stored results and batch state. Other users (the finding-class
        classifier) pass their own, so they never share a budget or a result cache with the wiki.
        *exclusive* refuses (:class:`RunInProgress`) to run while another exclusive runner on the same root does, in
        this process or another. Two that overlap on the same requests would each submit and pay for them, under one
        reservation (#625). A wiki build doesn't need it: ``wiki.refresh`` already holds its own lock."""
        if mode not in ("batch", "sync"):
            raise ValueError(f"mode must be batch or sync, not {mode!r}")
        self.lane = lane
        self.root = Path(output_dir) / subdir
        self.results_dir = self.root / "_results"
        self.state_path = self.root / "_batches.json"
        self.lock_path = self.root / "_batches.lock"
        self.exclusive, self.run_lock_path = exclusive, self.root / "_run.lock"
        self.mode, self.poll_s, self.max_wait_s, self.concurrency = mode, poll_s, max_wait_s, concurrency
        self._client = client
        self._unrecorded: set[str] = set()  # custom_ids in a batch that was submitted but never made _batches.json

    # ── plumbing ─────────────────────────────────────────────────────────────
    @property
    def client(self) -> Any:
        if self._client is None:
            from auditor.llm_client import anthropic_sdk_client

            self._client = anthropic_sdk_client(max_retries=4)
        return self._client

    def _load_state(self) -> dict[str, Any]:
        """The batch state; empty only when the file doesn't exist yet. An unreadable or corrupt file raises
        :class:`StateUnreadable` and is left as it is: read as empty, ``_update_state`` would write over every
        submitted-but-unharvested batch, and the next run would submit (and pay for) them again."""
        try:
            text = self.state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {"batches": {}}
        except (OSError, UnicodeDecodeError) as exc:  # unreadable, or not text: never "empty"
            raise StateUnreadable(f"{self.state_path}: {exc}") from exc
        try:
            state = json.loads(text)
        except ValueError as exc:
            raise StateUnreadable(f"{self.state_path}: not JSON ({exc})") from exc
        if not isinstance(state, dict) or not isinstance(state.get("batches"), dict):
            raise StateUnreadable(f"{self.state_path}: expected an object with a 'batches' object")
        return state

    def _save_state(self, state: dict[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        _write_atomic(self.state_path, json.dumps(state, indent=1))

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """Exclusive lock shared by every runner on this root (other processes included): each
        read-modify-write of ``_batches.json`` holds it, so one runner never drops a batch another
        just added (it would leave ``in_flight`` and be paid for again)."""
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    @contextlib.contextmanager
    def _only_run(self) -> Iterator[None]:
        """Hold ``_run.lock`` for a whole run when this runner is exclusive. The lock goes with the process, so a
        killed run never leaves it held."""
        if not self.exclusive:
            yield
            return
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.run_lock_path, "a") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RunInProgress(f"another run is using {self.root}: its answers are reused once it finishes, "
                                    "so run this again then") from exc
            yield

    def _update_state(self, change: Any) -> None:
        with self._locked():
            state = self._load_state()
            change(state["batches"])
            self._save_state(state)

    def _result_path(self, custom_id: str) -> Path:
        name = f"{safe_name(custom_id, label='custom id')}.json"
        return safe_join(self.results_dir, name, label="batch result")

    def _stored(self, custom_id: str) -> Result | None:
        try:
            data = json.loads(self._result_path(custom_id).read_text(encoding="utf-8"))
            # fields this version doesn't know (written by a newer one) are dropped, not read as a missing reply
            # that would be paid for again
            return Result(**{k: v for k, v in data.items() if k in _RESULT_FIELDS})
        except (OSError, ValueError, TypeError, AttributeError):
            return None

    def _store(self, r: Result) -> None:
        self.results_dir.mkdir(parents=True, exist_ok=True)
        # tmp + replace, as _save_state: a truncated file reads as missing and would be paid for again
        _write_atomic(self._result_path(r.custom_id), json.dumps(r.__dict__))

    def _charge(self, r: Result) -> bool:
        """Record *r*'s owed charge in the ledger and store it as paid. False if the ledger failed
        (the reply stays stored, still marked unpaid, so a later read charges it)."""
        owed = r.unpaid or {}
        try:
            r.cost = get_ledger().record_usage(self.lane, owed.get("model", ""), owed.get("usage") or {},
                                               batch=bool(owed.get("batch")), note=owed.get("note", ""),
                                               key=owed.get("key"))
        except Exception:  # a ledger failure must not lose the stored reply or abort the stage
            logger.exception("could not record spend for %s in the %s lane; its reply is kept", r.custom_id, self.lane)
            return False
        r.unpaid = None
        self._store(r)
        self._release([r.custom_id])
        return True

    def _release(self, custom_ids: list[str]) -> None:
        try:
            get_ledger().release(custom_ids)
        except Exception:  # an unreleased reservation lapses on its own; never lose a reply over it
            logger.exception("could not release %d reservation(s) in the %s lane", len(custom_ids), self.lane)

    def _release_unsent(self, todo: list[Request]) -> None:
        """Release what *todo* reserved but will not be charged for: never sent, or answered with an error.
        Requests still in an unfinished batch, and replies whose charge failed, stay reserved: they are owed."""
        try:
            pending = self.in_flight() | self._unrecorded
        except StateUnreadable:
            return  # can't tell what is still in a batch: holding too much lapses, releasing it could overspend
        self._release([r.custom_id for r in todo if r.custom_id not in pending
                       and ((st := self._stored(r.custom_id)) is None or st.error is not None)])

    def _record(self, custom_id: str, msg: Any, note: str, *, batch: bool, key: str | None) -> Result:
        """Store and charge a fresh reply under the lock, so another runner's ``_settle`` can't charge it too."""
        with self._locked():
            return self._record_locked(custom_id, msg, note, batch=batch, key=key)

    def _record_locked(self, custom_id: str, msg: Any, note: str, *, batch: bool, key: str | None) -> Result:
        # the response is paid for: store it before anything that can fail, so a rerun reuses it,
        # marked unpaid until the ledger has the charge, so a crash in between is charged later
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
        usage = _usage_dict(msg.usage)
        r = Result(custom_id, text=text, stop_reason=msg.stop_reason, usage=usage,
                   unpaid={"model": getattr(msg, "model", ""), "usage": usage,
                           "batch": batch, "note": note, "key": key})
        self._store(r)
        self._charge(r)
        return r

    def _settle(self, r: Result) -> float:
        """Charge a stored reply whose charge never reached the ledger. Returns what was charged."""
        if not r.unpaid:
            return 0.0
        with self._locked():  # two runners reading the same unpaid result charge it once
            current = self._stored(r.custom_id)
            if current is None or not current.unpaid:
                if current is not None:
                    r.cost, r.unpaid = current.cost, None
                return 0.0
            logger.warning("charging %s: stored before its spend reached the %s lane", r.custom_id, self.lane)
            if self._charge(current):
                r.cost, r.unpaid = current.cost, None
                return r.cost
            return 0.0

    def forget(self, custom_ids: list[str]) -> None:
        """Delete stored results once their output is written (keeps _results small)."""
        for cid in custom_ids:
            self._result_path(cid).unlink(missing_ok=True)

    # ── harvesting ───────────────────────────────────────────────────────────
    def _harvest(self, batch_id: str, notes: dict[str, str], stats: StageStats) -> bool:
        deadline = time.monotonic() + self.max_wait_s
        while True:
            b = self.client.messages.batches.retrieve(batch_id)
            if b.processing_status == "ended":
                break
            if time.monotonic() > deadline:
                logger.warning("batch %s still %s after %ss; a rerun will harvest it",
                               batch_id, b.processing_status, self.max_wait_s)
                return False
            logger.info("batch %s: %s (%d processing)", batch_id, b.processing_status, b.request_counts.processing)
            time.sleep(self.poll_s)
        for entry in self.client.messages.batches.results(batch_id):
            cid, res = entry.custom_id, entry.result
            # Two runners can harvest the same batch (each starts with harvest_pending): the check, the store
            # and the charge share the lock, so the second one finds the reply already stored and paid.
            with self._locked():
                prior = self._stored(cid)
                if prior is not None and prior.error is None:
                    # recorded by a harvest that was interrupted mid-stream (or by another runner); charged
                    # unless it died between storing the reply and the ledger write
                    if prior.unpaid:
                        logger.warning("charging %s: stored before its spend reached the %s lane", cid, self.lane)
                        if self._charge(prior):
                            stats.cost_usd += prior.cost
                    continue
                if res.type == "succeeded":
                    r = self._record_locked(cid, res.message, notes.get(cid, "wiki"), batch=True,
                                            key=f"batch:{batch_id}:{cid}")
                    stats.cost_usd += r.cost
                else:
                    err = getattr(getattr(res, "error", None), "type", None) or res.type
                    self._store(Result(cid, error=f"batch result {res.type}: {err}"))
                    self._release([cid])  # an errored, canceled or expired request is never charged
        self._update_state(lambda batches: batches.pop(batch_id, None))
        return True

    def in_flight(self) -> set[str]:
        """custom_ids of requests in batches submitted but not yet harvested (never resubmitted)."""
        return {cid for info in self._load_state()["batches"].values() for cid in (info.get("notes") or {})}

    def harvest_pending(self) -> int:
        """Harvest batches submitted by an earlier, interrupted run. Returns how many."""
        done = 0
        for batch_id, info in list(self._load_state()["batches"].items()):
            if batch_id.startswith(INTENT_PREFIX):
                batch_id = self._reconcile_intent(batch_id, info)
                if batch_id is None:
                    continue
            try:
                harvested = self._harvest(batch_id, info.get("notes", {}), StageStats())
            except Exception as exc:  # only a batch that is gone for good is dropped
                if not _gone(exc):
                    raise  # transient: keep it, so a rerun harvests it rather than paying again
                logger.warning("batch %s can no longer be fetched (%s); dropping it from %s",
                               batch_id, exc, self.state_path.name)
                self._update_state(lambda batches, batch_id=batch_id: batches.pop(batch_id, None))
                self._release(list(info.get("notes") or {}))
                continue
            if harvested:
                done += 1
        return done

    def _reconcile_intent(self, key: str, info: dict[str, Any]) -> str | None:
        """Find the batch an intent entry was submitted as. Returns its id once it is re-keyed by it; None while
        that can't be told yet (the entry stays in flight) or when no batch holds it (the entry is dropped and
        its requests can be sent again)."""
        submitted_at = float(info.get("submitted_at") or 0)
        if time.time() - submitted_at < INTENT_GRACE_S:
            return None  # its runner may still be between submitting and recording the id
        notes = info.get("notes") or {}
        recorded = set(self._load_state()["batches"])
        for b in self.client.messages.batches.list(limit=100):  # newest first
            created = getattr(b, "created_at", None)
            created = created.timestamp() if hasattr(created, "timestamp") else float(created or 0)
            if created < submitted_at - 60:
                break
            counts = b.request_counts
            total = sum(int(getattr(counts, k, 0) or 0)
                        for k in ("processing", "succeeded", "errored", "canceled", "expired"))
            if b.id in recorded or total != len(notes):
                continue
            if b.processing_status != "ended":
                return None  # its results (and so its custom_ids) can't be read until it ends
            if {e.custom_id for e in self.client.messages.batches.results(b.id)} == set(notes):
                def rekey(batches, bid=b.id):
                    batches.pop(key, None)
                    batches[bid] = dict(info)

                self._update_state(rekey)
                logger.warning("batch %s was submitted but never recorded; harvesting it", b.id)
                return b.id
        logger.warning("no batch holds %s from %s; dropping it", key, self.state_path.name)
        self._update_state(lambda batches: batches.pop(key, None))
        self._release(list(notes))
        return None

    # ── the one entry point ──────────────────────────────────────────────────
    def run(self, stage: str, requests: list[Request]) -> tuple[dict[str, Result], StageStats]:
        with self._only_run():
            return self._run(stage, requests)

    def _run(self, stage: str, requests: list[Request]) -> tuple[dict[str, Result], StageStats]:
        stats = StageStats(requested=len(requests))
        if self.mode == "batch":
            self.harvest_pending()
        results: dict[str, Result] = {}
        todo: list[Request] = []
        # still in a batch that hasn't ended (or another run's): already paid for, so never resubmitted
        pending = self.in_flight()
        for req in requests:
            prior = self._stored(req.custom_id)
            if prior is not None and prior.error is None:
                stats.cost_usd += self._settle(prior)
                results[req.custom_id] = prior
                stats.reused += 1
            elif req.custom_id in pending:
                results[req.custom_id] = Result(req.custom_id, error="pending in an unfinished batch; a rerun harvests it")
            else:
                todo.append(req)
        stats.est_usd = sum(r.est_usd for r in todo) * (1 if self.mode == "batch" else 2)
        if not todo:
            stats.failed = sum(1 for r in results.values() if not r.ok)
            return results, stats
        # reserved, not just checked: a batch is charged only when harvested, and until then another
        # process would see this money as still free (#411)
        mult = 1 if self.mode == "batch" else 2
        try:
            get_ledger().reserve(self.lane, {r.custom_id: r.est_usd * mult for r in todo})
        except BudgetExceeded as exc:
            raise BudgetExceeded(f"{self.lane} {stage}: estimated ${stats.est_usd:.2f} for {len(todo)} requests, "
                                 f"but the {self.lane} lane can't hold it this budget month ({exc})") from exc
        stats.submitted = len(todo)
        logger.info("wiki %s: %d requests (~$%.2f), %d reused", stage, len(todo), stats.est_usd, stats.reused)
        try:
            if self.mode == "sync":
                self._run_sync(stage, todo, stats)
            else:
                self._run_batch(stage, todo, stats)
        finally:
            self._release_unsent(todo)
        for req in requests:
            if req.custom_id not in results:
                r = self._stored(req.custom_id) or Result(req.custom_id, error="no result (batch not finished?)")
                results[req.custom_id] = r
        stats.failed = sum(1 for r in results.values() if not r.ok)
        return results, stats

    def _run_batch(self, stage: str, todo: list[Request], stats: StageStats) -> None:
        notes = {r.custom_id: r.note for r in todo}
        for i in range(0, len(todo), MAX_REQUESTS_PER_BATCH):
            chunk = todo[i:i + MAX_REQUESTS_PER_BATCH]
            # Intent first: a crash after submitting leaves these requests in flight (reconciled by a later
            # harvest_pending) rather than unrecorded, released, and paid for again by the next run.
            # screened before the intent is written: a screen that can't run leaves no intent behind
            sent = [{"custom_id": r.custom_id, "params": _screened(r)} for r in chunk]
            key = f"{INTENT_PREFIX}{uuid.uuid4().hex}"
            entry = {"stage": stage, "submitted_at": time.time(), "notes": {r.custom_id: r.note for r in chunk}}
            self._update_state(lambda batches, key=key, entry=entry: batches.__setitem__(key, entry))
            try:
                batch = self.client.messages.batches.create(requests=sent)
            except Exception as exc:
                if 400 <= (getattr(exc, "status_code", None) or 0) < 500:  # refused: nothing was submitted
                    try:
                        self._update_state(lambda batches, key=key: batches.pop(key, None))
                    except Exception:  # the API error is the one to raise; the intent is dropped later
                        logger.exception("could not drop intent %s from %s", key, self.state_path.name)
                if _usage_limited(exc):  # chunks already submitted are in _batches.json: a rerun harvests them
                    raise _usage_limit_stop(stage, exc) from exc
                raise  # otherwise it may have been submitted: the intent stays, for harvest_pending to settle

            def rekey(batches, bid=batch.id, key=key, entry=entry):
                batches.pop(key, None)
                batches[bid] = entry

            try:
                self._update_state(rekey)
            except BaseException:
                # Submitted but its id is not in _batches.json: only the intent entry holds it, until a later
                # harvest_pending reconciles it. Cancel it so it stops billing, and keep the chunk's
                # reservations held (they lapse on their own) for what it ran before the cancel.
                self._unrecorded.update(r.custom_id for r in chunk)
                logger.error("batch %s was submitted but could not be recorded in %s; cancelling it",
                             batch.id, self.state_path)
                try:
                    self.client.messages.batches.cancel(batch.id)
                except Exception:  # the state error is the one to raise
                    logger.exception("could not cancel unrecorded batch %s: cancel it by hand", batch.id)
                raise
            stats.batch_ids.append(batch.id)
            logger.info("wiki %s: submitted batch %s (%d requests)", stage, batch.id, len(chunk))
        for batch_id in stats.batch_ids:
            self._harvest(batch_id, notes, stats)

    def _run_sync(self, stage: str, todo: list[Request], stats: StageStats) -> None:
        def one(req: Request) -> Result:
            try:
                with self.client.messages.stream(**_screened(req)) as stream:
                    msg = stream.get_final_message()
            except Exception as exc:  # recorded per request, the stage goes on
                if _usage_limited(exc):  # every later request would be refused too
                    raise _usage_limit_stop(stage, exc) from exc
                r = Result(req.custom_id, error=f"{type(exc).__name__}: {exc}"[:500])
                self._store(r)
                return r
            mid = getattr(msg, "id", None)  # the provider's message id; no key without one, never a made-up one
            return self._record(req.custom_id, msg, req.note, batch=False,
                                key=f"msg:{mid}" if isinstance(mid, str) and mid else None)

        with ThreadPoolExecutor(self.concurrency) as pool:
            for r in pool.map(one, todo):
                stats.cost_usd += r.cost
