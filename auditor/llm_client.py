"""The scan's model calls: one review per code unit, parsed into findings.

The prompt is ``AUDIT_INSTRUCTIONS_V2`` unless ``AI_AUDIT_LLM_PROMPT`` names another. A candidate prompt
replaces the default only through the prompt gate (``auditor/prompt_gate.py``), and the switch is a human commit.

A provider other than Anthropic or a local model is refused for a repo that hasn't opted in with
``allow_outside_models`` (``auditor/model_scope.py``, checked in ``generate``).

Spend: every Anthropic call and every outside call (OpenAI, xAI, an OpenAI-compatible server off the local network)
is recorded in the spend ledger in the client's lane; an outside one under ``ledger_model``, so the row counts toward
its provider even when the bare model name doesn't say which. Before an outside call the ledger is checked against the lane and the provider's own
cap, and the call's worst case (the whole ``max_tokens``) is held while it runs, as ``auditor/outside_models.py`` does;
over the cap the call is refused before the request is sent. A reply's ``id`` keys its row, so a replay of the same
reply is not charged twice. A provider in ``AI_AUDIT_FREE_TIER_PROVIDERS`` is recorded at $0 and not capped. Local
models are free and not recorded here.

Every request is screened for committed credentials before it is sent (``auditor/secret_screen.py``): in
``request_params`` (the sync Anthropic call and every batch) and in ``_generate`` for the other providers.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

import requests

from auditor import dropped_findings, http_credential, model_scope, secret_screen
from auditor.chunker import source_line
from auditor.config import (
    ModelProviderConfig,
    get_secret_from_env,
    load_model_provider_config,
)
from auditor.contracts import CodeUnit, Finding
from auditor.ecosystem_briefing import build_ecosystem_overview, build_file_briefing
from auditor.gpu_lease import KIND_CALL, KIND_REPO, GpuLeaseUnavailable, LeaseGrant, ollama_lease
from auditor.llm_cache import ReviewCache, legacy_review_key, review_key
from auditor.providers import BY_ID, billed_tokens, free_tier, provider_of
from auditor.retry import breaker_for, with_retries
from auditor.spend_ledger import BudgetExceeded, cost_usd, get_ledger

if TYPE_CHECKING:
    from auditor.review_arms import Reviewer

logger = logging.getLogger(__name__)

# Providers whose endpoint speaks POST /v1/chat/completions (OpenAI, DeepSeek, Qwen, vLLM, …).
OPENAI_CHAT_PROVIDERS = {"openai", "openai-compatible", "xai"}
CHAT_MAX_TOKENS = 4096
# How each API says a reply stopped at a length limit, not at its end: Anthropic, OpenAI-compatible and Ollama, Gemini.
_CUT_SHORT = frozenset({"max_tokens", "model_context_window_exceeded", "length", "MAX_TOKENS"})
# An array of findings: its first object has a key.
_FINDINGS_OPEN_RE = re.compile(r'\[\s*\{\s*"')
_BRACKET_OR_QUOTE_RE = re.compile(r'\\.|["\[\]]', re.DOTALL)  # an escaped character is taken whole
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)
_FENCE_RE = re.compile(r"```[A-Za-z0-9_-]*[ \t]*\n(.*?)```", re.DOTALL)


def cut_short(stop_reason: Any) -> bool:
    """Whether a reply that ended for *stop_reason* was cut off by a length limit. Such a reply is no review, whatever
    it parses as: the findings it was cut off before are missing from it."""
    return stop_reason in _CUT_SHORT


def _transient(exc: Exception) -> bool:
    """Worth retrying: the backend didn't answer, or answered 5xx/429. A 4xx (a missing model,
    a bad payload) gives the same answer every time, so it is not retried."""
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return True
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return exc.response.status_code >= 500 or exc.response.status_code == 429
    return False

AUDIT_INSTRUCTIONS = (
    "Review the code below for security vulnerabilities (auth bypass, injection, path traversal, "
    "hardcoded secrets, IDOR), bugs, cross-service contract violations, and maintainability issues.\n"
    "Return a JSON array. Each element: type, severity (CRITICAL/HIGH/MEDIUM/LOW/INFO), "
    "title, description, line, recommendation.\n"
    "Return [] if no issues. Return only the JSON array."
)

# v2: drops style/maintainability noise, adds a severity rubric and a confidence bar.
# Default since the 2026-11-13 eval (precision 29%→76%, MEDIUM+ recall 11→10 of 13). AI_AUDIT_LLM_PROMPT=v1
# selects the old prompt. Part of the cache key, so switching re-reviews.
AUDIT_INSTRUCTIONS_V2 = """Review the code below as a senior engineer on this codebase. Report only defects that matter:
- security vulnerabilities (auth bypass, injection, path traversal, hardcoded secrets, IDOR, SSRF, unsafe deserialization)
- correctness bugs that will cause wrong results, crashes, data loss, or resource leaks in realistic use
- violations of the cross-service contracts described in the context above

Do NOT report: style, naming, missing docstrings/comments/type hints, refactoring ideas, or generic \
"add validation/logging/error handling" advice. Do not report issues that depend entirely on code you \
cannot see (callers, middleware, config) unless the code shown makes the problem evident. Test code, \
fakes, stubs and fixtures are deliberately simplified: only report a problem there if it makes the \
tests themselves wrong.

Report a finding only if you can point to the line(s) that cause it and you are confident it is real. \
If nothing qualifies, return [] — that is a normal, good outcome.

Severity:
- CRITICAL: exploitable without authentication, or loses/corrupts data in normal operation.
- HIGH: exploitable security flaw, or a bug that breaks a main code path.
- MEDIUM: real bug on an edge path, or a security weakness that needs unusual conditions.
- LOW: minor real defect with limited impact.

Return a JSON array of at most 5 findings, most important first. Each element: type (security|bug|contract), \
severity (CRITICAL/HIGH/MEDIUM/LOW), title, description, line, recommendation. Return only the JSON array."""

# v3: v2 plus state/ordering lenses (shared mutable state, ordering, records that drift, dead work),
# taken from a whole-program "semantic model" prompt that found real bugs here that v2 missed
# (an os.environ write leaking a spend lane; a sent-docs record updated only after all batches).
# Opt-in (AI_AUDIT_LLM_PROMPT=v3) until measured against v2 on the eval set.
_V3_LENSES = """
Also look for these, but only where the code shown makes them evident:
- state that leaks beyond its scope: writes to os.environ, module globals, class attributes or \
caches that outlive the call and change what later, unrelated calls do
- order-dependence: read-modify-write without a lock, check-then-act on files or shared state, \
results that depend on await/thread/event completion order
- retries or re-runs that are not idempotent: a retried step that duplicates, double-charges or \
re-sends; side effects that happen before the step that can fail
- one fact stored in two places that can drift: a record/ledger/cache updated in a different step \
(or only on full success) than the thing it records, so a partial failure leaves them disagreeing
- work whose result is computed and then discarded or never returned

For any finding of this kind, the description MUST give the concrete input, interleaving or failure \
point that breaks it (e.g. "batch 2 of 3 fails → batch 1's ids are in the collection but not the \
ledger"). If you cannot name one, do not report it."""

AUDIT_INSTRUCTIONS_V3 = AUDIT_INSTRUCTIONS_V2.replace(
    "\n\nDo NOT report:", _V3_LENSES + "\n\nDo NOT report:", 1
).replace("type (security|bug|contract)", "type (security|bug|contract|state)", 1)

PROMPTS = {"v1": AUDIT_INSTRUCTIONS, "v2": AUDIT_INSTRUCTIONS_V2, "v3": AUDIT_INSTRUCTIONS_V3}


# "12", "L12", "lines 12-14", "21-22, 12-13": the first number. Code holding a digit is not a line number.
_LINE_NUMBER_RE = re.compile(r"(?:L|lines?)?\s*(\d{1,9})(?:\s*[-\u2013,]\s*L?\d+)*", re.IGNORECASE)
_MIN_QUOTE = 8  # shorter quoted code ("return", "pass") names no line


def finding_line(value: Any, unit: CodeUnit) -> int:
    """The file line a model's ``line`` means.

    The prompt shows the unit's code without its place in the file, so a number counts from the top of that
    code. Some replies quote the code instead; a quote found on one line only gives that line. A number outside
    the unit, or a quote not found or found twice, gives the unit's first line. Counting from the unit also
    keeps a cached reply right after the unit moves in its file.
    """
    lines = (unit.raw_text or "").split("\n")
    number: int | None = None
    if isinstance(value, str):
        m = _LINE_NUMBER_RE.fullmatch(value.strip())
        if m is None:
            at = _quoted_line(value, lines)
            return unit.start_line if at is None else source_line(unit, at)
        number = int(m.group(1))
    elif value is not None:
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):  # OverflowError: inf from "1e999"
            pass
    if number is None or not 1 <= number <= len(lines):
        return unit.start_line
    return source_line(unit, number - 1)


def _quoted_line(quote: str, lines: list[str]) -> int | None:
    """The 0-based index of the one line of *lines* holding *quote*'s first line, whitespace aside.

    A quote may be abridged ("a ... b") or join several lines ("a; b"). Its opening part then places it only when
    every other part follows in the code, in order: an opening alone can sit on a line the quote isn't about."""
    wanted = " ".join(next((q for q in quote.splitlines() if q.strip()), "").strip().strip("`").split())
    code = [" ".join(line.split()) for line in lines]
    for sep in ("", "...", "; "):
        head, _, tail = wanted.partition(sep) if sep else (wanted, "", "")
        head = head.strip()
        if len(head) < _MIN_QUOTE:
            continue
        at = [i for i, line in enumerate(code) if head in line]
        if len(at) > 1:
            return None
        if at and _follows(re.split(r"\.\.\.|; ", tail), " ".join([code[at[0]].split(head, 1)[1], *code[at[0] + 1:]])):
            return at[0]
    return None


def _follows(parts: list[str], text: str) -> bool:
    """Whether each of *parts* is in *text*, each one after the last. The punctuation or backtick a quote closes a
    part with isn't the code's."""
    pos = 0
    for part in (p.strip().rstrip("`;,. ") for p in parts):
        found = text.find(part, pos)
        if found < 0:
            return False
        pos = found + len(part)
    return True


def prompt_blocks(segments: list[tuple[str, bool]], *, ttl: str | None = None) -> list[dict[str, Any]]:
    """Text blocks from ``(text, cache)`` segments; ``cache`` puts a cache breakpoint at the end
    of that segment. The API rejects whitespace-only blocks, so one is folded into the block
    before it, keeping its breakpoint (or, first in line, the block after, where a breakpoint
    would cache only whitespace and is dropped); the joined text never changes. All-whitespace
    input has no block the API would accept, so it gives [].
    """
    control: dict[str, Any] = {"type": "ephemeral", **({"ttl": ttl} if ttl else {})}
    blocks: list[dict[str, Any]] = []
    carry = ""
    for text, cache in segments:
        if not text.strip():
            if blocks:
                blocks[-1]["text"] += text
                if cache:
                    blocks[-1]["cache_control"] = dict(control)
            else:
                carry += text
            continue
        block: dict[str, Any] = {"type": "text", "text": carry + text}
        carry = ""
        if cache:
            block["cache_control"] = dict(control)
        blocks.append(block)
    return blocks


class BatchQueue:
    """A background audit's cache misses, sent as one Message Batch instead of one call each (half
    price; nobody waits on a merge refresh). Built by ``batch_review.audit_queue``.

    *inflight* maps a review key to the batch already holding it; *tried* are keys a batch was sent for that ended
    (or went stale) without leaving a review in the cache: those get one sync call, never a second batch."""

    def __init__(self, inflight: dict[str, str] | None = None, tried: set[str] | None = None) -> None:
        self.inflight = dict(inflight or {})
        self.tried = set(tried or ())
        self.items: dict[str, dict[str, Any]] = {}  # review key -> the Messages params, as the sync call sends
        self.notes: dict[str, str] = {}  # review key -> repo (the ledger note)
        self.files: dict[str, str] = {}  # review key -> the unit's file
        self.waiting: set[str] = set()  # batch ids this audit's units are in
        self.pending_files: set[str] = set()
        self.failed_files: set[str] = set()  # files a sync call (a unit a batch already tried) failed on

    def wait_on(self, key: str, batch_id: str) -> None:
        self.waiting.add(batch_id)
        if key in self.files:
            self.pending_files.add(self.files[key])


def claude_params(model: str, effort: str, prompt: str | list[dict[str, Any]], *, where: str = "") -> dict[str, Any]:
    """The Messages request for one review by *model*, its prompt screened (:meth:`LLMClient.request_params`)."""
    params: dict[str, Any] = {
        "model": model,
        "max_tokens": 8192,
        "messages": [{"role": "user", "content": secret_screen.screen_request(prompt, where=where)}],
    }
    if effort:
        params["output_config"] = {"effort": effort}
    return params


class LLMClient:
    def __init__(
        self,
        provider_config: ModelProviderConfig | None = None,
        num_gpu_layers: int = -1,
        repo_briefing: str = "",
        lane: str | None = None,
    ):
        # Spend-ledger lane; None means AI_AUDIT_SPEND_LANE (read per call), else "audit".
        self.lane = lane
        self.provider_config = provider_config or load_model_provider_config()
        self.model = self.provider_config.model
        self.endpoint = self.provider_config.endpoint
        self.timeout_s = self.provider_config.timeout_s
        self.provider = self.provider_config.provider
        self.api_key = get_secret_from_env(self.provider_config.api_key_env)
        # -1 = let Ollama decide (all layers on GPU); ≥0 = explicit layer count for CPU offload
        self.num_gpu_layers = num_gpu_layers
        self._failures = 0
        self._parse_failures = 0
        # Shared per endpoint across clients (one is built per repo), so a dead or hung local
        # model is given up on once per run, not once per repo. Anthropic is left to its SDK's
        # retries: its failures include refusals, which say nothing about the backend.
        self.breaker = self._breaker_for(self.endpoint)
        self.breaker_skips = 0
        # argus-iris GPU leases (auditor/gpu_lease.py): local Ollama only, never a cloud provider. The lease's
        # node may move the endpoint (and with it the breaker) for its scope; _configured_endpoint is home.
        self._local_ollama = self.provider.startswith("ollama")
        self._configured_endpoint = self.endpoint
        self._lease_scope: tuple[str, str, contextlib.ExitStack] | None = None  # caller, kind, stack
        self._lease_taken = False
        self._grant: LeaseGrant | None = None
        self._lease_blocked = ""  # why the scope's lease was refused: no model calls in it
        # Every lease that wasn't "off" (a cloud provider or no coordinator records nothing). Capped.
        self.lease_events: list[dict[str, Any]] = []
        # Effort only applies to Claude; it is part of the cache key so changing it re-reviews.
        self.effort = os.getenv("AI_AUDIT_LLM_EFFORT", "low") if self.provider == "anthropic" else ""
        self.instructions = PROMPTS.get(os.getenv("AI_AUDIT_LLM_PROMPT", "v2"), AUDIT_INSTRUCTIONS_V2)
        self.cache = ReviewCache.from_env()
        self.cache_hits = 0
        # Cache-only: never call the model (used after a batch prefetch so misses
        # can't turn into full-price synchronous calls).
        self.cache_only = os.getenv("AI_AUDIT_LLM_CACHE_ONLY", "").strip().lower() in {"1", "true", "yes", "on"}
        self.cache_misses = 0
        # The models whose cached reviews this client may read (auditor/review_arms.py): several after a batch review
        # by a mix. Empty: its own model's only.
        self.reviewers: tuple[Reviewer, ...] = ()
        # Files with a unit this client returned no model review for (a cache-only miss, or no
        # usable response). A scan's silence about these proves nothing (pack GC, trust metrics).
        self.unreviewed_files: set[str] = set()
        self._note = ""  # spend-ledger label for the call in flight (repo name)
        # Pre-built ecosystem context injected into every audit prompt
        self._ecosystem_overview = build_ecosystem_overview()
        self._repo_briefing = repo_briefing
        self._anthropic: Any = None  # SDK client, built on first Anthropic call
        # Set by a background audit (batch_review.audit_queue): cache misses join it instead of calling now.
        self.batch_queue: BatchQueue | None = None

    def _breaker_for(self, endpoint: str):
        return breaker_for(
            f"{self.provider}:{endpoint}",
            threshold=int(os.getenv("AI_AUDIT_LLM_BREAKER_FAILURES", "5")),
            cooldown_s=float(os.getenv("AI_AUDIT_LLM_BREAKER_COOLDOWN_S", "600")),
        )

    @contextlib.contextmanager
    def gpu_lease(self, caller: str, *, kind: str = KIND_REPO) -> Iterator[None]:
        """Hold one GPU lease for the scope's model calls, taken at its first one, so a scope served from the
        cache never waits for the GPU. Released on exit, exceptions included. A no-op for a cloud provider, and
        nested scopes share the outer lease. Model calls outside any scope take a lease each."""
        if not self._local_ollama or self._lease_scope is not None:
            yield
            return
        stack = contextlib.ExitStack()
        self._lease_scope = (caller, kind, stack)
        try:
            with stack:
                yield
        finally:
            self._lease_scope = None
            self._lease_taken = False
            self._end_lease()

    def report_gpu_progress(self, done: float, total: float | None = None, *, stage: str | None = None) -> None:
        """Progress of the held lease's work for iris's dashboard; no-op without a lease."""
        if self._grant is not None:
            self._grant.report_progress(done, total, stage=stage)

    def _take_lease(self, stack: contextlib.ExitStack, caller: str, kind: str) -> None:
        """Enter a lease into *stack* and point this client at the grant's endpoint. A refusal is recorded and
        blocks model calls until the lease's scope ends; it is not an LLM-backend failure."""
        try:
            grant = stack.enter_context(ollama_lease(self.model, kind=kind, caller=caller,
                                                     endpoint=self._configured_endpoint))
        except GpuLeaseUnavailable as exc:
            logger.warning("%s: no model calls for %s (its files stay unreviewed)", exc.detail, caller)
            self._lease_blocked = exc.detail
            self._note_lease(caller, kind, "unavailable", exc.detail)
            return
        except Exception as exc:  # noqa: BLE001 - ollama_lease fails open on what it foresaw; so does anything else
            # Not a refusal: as in ollama_lease, an error taking the lease never fails the run. The call goes to
            # the configured endpoint unleased, and the run's lease record says so.
            detail = f"GPU lease error for {kind} ({type(exc).__name__}: {exc})"
            logger.error("%s; calling Ollama unleased for %s", detail, caller)
            self._note_lease(caller, kind, "unleased", detail)
            return
        self._grant = grant
        if grant.state != "off":
            self._note_lease(caller, kind, grant.state, grant.detail, grant.node)
        if grant.endpoint != self.endpoint:
            self.endpoint = grant.endpoint
            self.breaker = self._breaker_for(grant.endpoint)

    def _end_lease(self) -> None:
        self._grant = None
        self._lease_blocked = ""
        if self.endpoint != self._configured_endpoint:
            self.endpoint = self._configured_endpoint
            self.breaker = self._breaker_for(self.endpoint)

    def _note_lease(self, caller: str, kind: str, state: str, detail: str = "", node: str | None = None) -> None:
        if len(self.lease_events) < 200:
            event: dict[str, Any] = {"caller": caller, "kind": kind, "state": state}
            if node:
                event["node"] = node
            if detail:
                event["detail"] = detail[:500]
            self.lease_events.append(event)

    def generate(self, prompt: str | list[dict[str, Any]], *, repo: str | None = None) -> str:
        """Return the model's text, or "" on failure (logged — callers fall back to heuristics).

        *prompt* may be Anthropic text blocks (build_prompt_blocks); other providers get the
        blocks joined into one string. Local Ollama calls run under a GPU lease (gpu_lease).
        *repo* is whose code the prompt carries. An outside provider raises OutsideModelRefused unless
        it opted in, and with no repo, unless every repo did (``auditor/model_scope.py``).
        """
        model_scope.check(repo, self.provider, endpoint=self.endpoint)
        if not self._local_ollama:
            return self._generate(prompt)
        if self._lease_scope is not None:
            caller, kind, stack = self._lease_scope
            if not self._lease_taken:
                self._lease_taken = True
                self._take_lease(stack, caller, kind)
            return self._generate(prompt)
        with contextlib.ExitStack() as stack:
            try:
                self._take_lease(stack, self._note or "llm-call", KIND_CALL)
                return self._generate(prompt)
            finally:
                self._end_lease()

    def _generate(self, prompt: str | list[dict[str, Any]]) -> str:
        if self._lease_blocked:
            return ""  # the GPU lease was refused: no call, and no breaker failure
        try:
            if self.provider == "anthropic":
                return self._anthropic_generate(prompt)
            if not isinstance(prompt, str):
                prompt = "".join(b["text"] for b in prompt)
            prompt = secret_screen.screen_request(prompt, where=self._note or self.provider)
            if self.provider in OPENAI_CHAT_PROVIDERS:
                payload: dict[str, Any] = {
                    "model": self.model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": self.provider_config.temperature,
                    "max_tokens": CHAT_MAX_TOKENS,
                }
            else:  # ollama
                payload = {
                    "model": self.model,
                    "prompt": prompt,
                    "stream": False,
                    # Ollama reads sampling parameters only from "options"; top level is ignored.
                    "options": {"temperature": self.provider_config.temperature},
                }
                # Pass num_gpu only when we want explicit CPU offload control.
                if self.num_gpu_layers >= 0:
                    payload["options"]["num_gpu"] = self.num_gpu_layers
            headers = http_credential.with_bearer(self.endpoint, self.api_key or "", what="the LLM API key")
            if not self.breaker.allow():
                self.breaker_skips += 1
                return ""
            with self._outside_hold(prompt):
                text = with_retries(
                    lambda: self._do_generate(payload=payload, headers=headers),
                    retries=3,
                    base_delay_s=1.0,
                    retry_if=_transient,
                    what=f"{self.provider} generate",
                )
            self.breaker.success()
            return text
        except Exception as exc:  # noqa: BLE001 — never let one unit kill the audit run
            self._failures += 1
            # a refused budget, an unscreened request or a key that isn't sent says nothing about the backend: none
            # counts toward the breaker
            unsent = (BudgetExceeded, secret_screen.ScreenUnavailable, http_credential.CredentialRefused)
            if self.provider != "anthropic" and not isinstance(exc, unsent) and self.breaker.failure():
                logger.warning(
                    "LLM backend %s failed %d times in a row: skipping it (heuristics only) for %.0fs",
                    self.endpoint, self.breaker.consecutive, self.breaker.cooldown_s,
                )
            if self._failures <= 3 or self._failures % 100 == 0:
                logger.warning(
                    "LLM generate failed (%s/%s, failure #%d) — falling back to heuristics: %s",
                    self.provider, self.model, self._failures, exc,
                )
            return ""

    def _anthropic_generate(self, prompt: str | list[dict[str, Any]]) -> str:
        # Called directly rather than through conductor/llm.py so the cache_control blocks reach
        # the API as they are and the cache usage lands in the ledger. Claude 5.x models reject
        # `temperature`, so it is not sent; effort=low keeps thinking spend small for this
        # per-unit classification-style task.
        lane = self._lane()
        ledger = get_ledger()
        ledger.check(lane, self.model)
        params = self.request_params(prompt)
        # Its worst case is held while it runs, as an outside call's is, so a parallel process can't spend the same money
        guess = int(len(json.dumps(params["messages"], ensure_ascii=False)) / 3.5)
        with ledger.hold(lane, cost_usd(self.model, 0, params["max_tokens"], cache_write=guess), model=self.model):
            msg = self.anthropic_client().messages.create(**params)
            ledger.record_usage_or_refuse(lane, self.model, msg.usage, note=self._note)
        if msg.stop_reason == "refusal":
            raise RuntimeError(f"Anthropic refusal: {getattr(msg, 'stop_details', None)}")
        if self._cut(msg.stop_reason):
            return ""
        return "".join(b.text for b in msg.content if b.type == "text")

    def _cut(self, stop_reason: Any) -> bool:
        """:func:`cut_short`, logged: the caller answers "", so nothing is cached and the file stays unreviewed."""
        if not cut_short(stop_reason):
            return False
        logger.warning("LLM reply for %s cut off at its length limit (%s/%s): not used", self._note or "a call",
                       self.provider, self.model)
        return True

    def anthropic_client(self) -> Any:
        """The SDK client for this scan's calls and batches: the key and endpoint health_check vouched for, not
        the SDK's own env defaults."""
        if self._anthropic is None:
            self._anthropic = anthropic_sdk_client(
                api_key=self.api_key or None, base_url=_anthropic_base_url(self.endpoint),
                max_retries=4, timeout=float(self.timeout_s or 600),
            )
        return self._anthropic

    def request_params(self, prompt: str | list[dict[str, Any]]) -> dict[str, Any]:
        """The Messages request for one review: the same params sent now or in a batch. The prompt is screened
        for committed credentials (``auditor/secret_screen.py``; ScreenUnavailable when the detector can't run)."""
        return claude_params(self.model, self.effort, prompt, where=self._note)

    def _lane(self) -> str:
        return self.lane or os.getenv("AI_AUDIT_SPEND_LANE", "audit")

    @property
    def metered(self) -> bool:
        """Whether this client's non-Anthropic calls cost money: an outside provider, not a local model."""
        return model_scope.provider_class(self.provider, self.endpoint) == "outside"

    @property
    def ledger_model(self) -> str:
        """The model as the ledger and the caps should see it: ``<provider>/<model>`` for a named outside provider
        (xai, openai), so its spend counts toward that provider even when the bare name doesn't say so. The price is
        looked up on the bare name (``spend_ledger.PRICES``); an unpriced one is charged as the ledger charges it."""
        if self.provider in BY_ID and provider_of(self.model) != self.provider:
            return f"{self.provider}/{self.model.split('/', 1)[-1]}"
        return self.model

    @contextlib.contextmanager
    def _outside_hold(self, prompt: str) -> Iterator[None]:
        """Check an outside call against its lane and provider caps (BudgetExceeded, before anything is sent), and
        hold its worst case while it runs so a parallel process can't spend the same money. No-op otherwise."""
        if not self.metered or free_tier(provider_of(self.ledger_model)):
            yield
            return
        ledger = get_ledger()
        lane, model = self._lane(), self.ledger_model
        ledger.check(lane, model)
        worst = cost_usd(model, int(len(prompt) / 3.5), CHAT_MAX_TOKENS)
        with ledger.hold(lane, worst, model=model):
            yield

    def _record_outside(self, body: dict[str, Any]) -> None:
        """Record an outside reply's tokens and cost; its ``id`` keys the row (a replay charges nothing)."""
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        tin, tout = billed_tokens(usage)
        rid = body.get("id")
        get_ledger().record_usage_or_refuse(self._lane(), self.ledger_model, {"input_tokens": tin, "output_tokens": tout},
                                            note=self._note,
                                            key=f"{self.provider}:{rid}" if isinstance(rid, str) and rid else None)

    def _do_generate(self, payload: dict[str, Any], headers: dict[str, str]) -> str:
        resp = requests.post(self.endpoint, json=payload, headers=headers, timeout=self.timeout_s)
        resp.raise_for_status()
        body: dict[str, Any] = resp.json()
        if self.metered and isinstance(body, dict):
            self._record_outside(body)
        if self.provider in OPENAI_CHAT_PROVIDERS and "choices" in body:
            choices = body.get("choices", [])
            if choices and isinstance(choices[0], dict):
                if self._cut(choices[0].get("finish_reason")):
                    return ""
                message = choices[0].get("message", {})
                # A null content (reasoning-only or empty completion) is no answer, not "None".
                return str(message.get("content") or "")
        if self._cut(body.get("done_reason")):  # Ollama
            return ""
        answer = body.get("response")
        # A null "response"/"text" is no answer, not "None".
        return str((body.get("text") or "") if answer is None else answer)

    def health_check(self) -> tuple[bool, str]:
        # Use the short healthcheck timeout — we just want to know if the server responds,
        # not wait for a full model load/generate cycle.
        timeout = self.provider_config.healthcheck_timeout_s
        # A key this client won't send (plain http to another host, auditor/http_credential.py) fails every generate
        # call before it leaves: say so here, where a run can stop on it, instead of once per unit in the log.
        if self.provider != "anthropic" and self.api_key:
            try:
                http_credential.check(self.endpoint, what="the LLM API key")
            except http_credential.CredentialRefused as exc:
                return False, str(exc)
        # For Ollama, hit the lightweight /api/tags endpoint instead of /api/generate
        # so we don't accidentally trigger a model download.
        if self.provider.startswith("ollama"):
            tags_url = self.endpoint.rsplit("/api/", 1)[0] + "/api/tags"
            try:
                resp = requests.get(tags_url, timeout=timeout)
                resp.raise_for_status()
            except requests.RequestException as exc:
                return False, str(exc)
            # Server up is not enough: a missing model 404s every generate call.
            try:
                models = resp.json().get("models") or []
                names = {str(m.get("name", "")) for m in models}
            except (ValueError, AttributeError, TypeError) as exc:
                return False, f"unreadable {tags_url} response: {exc}"
            if self.model not in names and f"{self.model}:latest" not in names:
                return False, f"model {self.model!r} not on {tags_url} (have: {sorted(names)})"
            return True, "ok"
        # Cloud providers: verify a key is configured.
        key_env = self.provider_config.api_key_env or (
            "ANTHROPIC_API_KEY" if self.provider == "anthropic" else ""
        )
        if key_env and not get_secret_from_env(key_env):
            from auditor.providers import BY_ID

            own = next((p.own_env for p in BY_ID.values() if p.own_env and p.key_env == key_env), "")
            return False, f"{own or key_env} is not set" + (f" (nor the shared {key_env})" if own else "")
        if self.provider == "anthropic":
            # Token counting is free, and goes through the same base URL and key as a generate call: a wrong
            # endpoint or a dead key fails here instead of on every unit (every merge refresh 404'd 2026-12-03..05).
            err = probe_anthropic_model(
                self.model, api_key=self.api_key or None,
                base_url=_anthropic_base_url(self.endpoint), timeout=float(timeout or 10),
            )
            if err:
                return False, f"Anthropic probe failed at {_anthropic_base_url(self.endpoint) or 'the default URL'}: {err}"
            return True, "ok (endpoint and key probed)"
        return True, "ok (key present; endpoint not probed)"

    def build_prompt(self, unit: CodeUnit, repo_path: str = "", instructions: str | None = None) -> str:
        """The per-unit audit prompt (shared by sync, batch, and model-eval paths)."""
        return "".join(b["text"] for b in self.build_prompt_blocks(unit, repo_path, instructions))

    def build_prompt_blocks(self, unit: CodeUnit, repo_path: str = "", instructions: str | None = None,
                            *, ttl: str | None = None) -> list[dict[str, Any]]:
        """build_prompt() as Anthropic text blocks, with prompt-cache breakpoints after the
        ecosystem overview plus the scan instructions (same for every unit) and the repo briefing
        (same for every unit of a repo). The instructions sit in the shared prefix, ahead of
        anything that names the unit, so they are read from the cache instead of paid for on
        every call (#414); the review key hashes their text, not their place, so moving them
        re-keys nothing. Joined, the blocks are exactly build_prompt(). *ttl* "1h" for batches,
        whose requests run in no particular order; None is the 5-minute default.
        """
        instructions = self.instructions if instructions is None else instructions
        file_ctx = build_file_briefing(
            repo_name=unit.repo,
            file_path=__import__("pathlib").Path(unit.file_path),
            repo_path=(__import__("pathlib").Path(repo_path) if repo_path
                       else __import__("pathlib").Path(unit.file_path).parent),
        )
        return prompt_blocks(
            [
                (f"{self._ecosystem_overview}\n\n" + (f"{instructions}\n\n" if instructions else ""), True),
                (f"{self._repo_briefing}\n\n", True),
                (
                    (
                        f"---\n{file_ctx}\n"
                        f"File: {unit.file_path}\n"
                        f"Symbol: {unit.symbol}\n\n"
                        f"```\n{unit.raw_text}\n```"
                    ),
                    False,
                ),
            ],
            ttl=ttl,
        )

    def cache_key(self, unit: CodeUnit) -> str:
        return review_key(
            provider=self.provider, model=self.model, effort=self.effort,
            instructions=self.instructions, unit=unit,
        )

    def legacy_cache_keys(self, unit: CodeUnit) -> tuple[str, ...]:
        """Keys this unit's review may still be cached under from before key normalisation."""
        return (legacy_review_key(
            provider=self.provider, model=self.model, effort=self.effort,
            instructions=self.instructions, unit=unit,
        ),)

    def analyze_code(self, unit: CodeUnit, repo_path: str = "") -> list[Finding]:
        key = self.cache_key(unit) if self.cache else ""
        if self.cache:
            found_by: dict[str, Any] = {"model": self.model, "effort": self.effort}
            if self.reviewers:
                from auditor.review_arms import find

                hit = find(self.cache, unit, self.reviewers, self.instructions)
                cached = hit.response if hit else None
                if hit:
                    found_by = {"model": hit.reviewer.model, "effort": hit.reviewer.effort, "key": hit.key,
                                **(self.cache.deal(hit.key) or {})}
            else:
                cached = self.cache.get(key, *self.legacy_cache_keys(unit))
            if cached is not None:
                parsed = _parse_findings_json(cached, unit)
                if parsed is not None:
                    self.cache_hits += 1
                    dropped_findings.model_reply(unit, cached, _extract_json_array(cached))
                    return _stamp(parsed, found_by)
        q = self.batch_queue
        if q is not None and key and self.provider == "anthropic":
            # A background audit: the miss waits for a batch (the review lands in the cache when it is
            # harvested), so the file is unreviewed for now. A key a batch already tried gets one call now.
            if key in q.inflight:
                q.files[key] = unit.file_path
                q.wait_on(key, q.inflight[key])
                self.unreviewed_files.add(unit.file_path)
                return []
            if key not in q.tried:
                model_scope.check(unit.repo, self.provider, endpoint=self.endpoint)
                q.items[key] = self.request_params(self.build_prompt_blocks(unit, repo_path))
                q.notes[key], q.files[key] = unit.repo, unit.file_path
                self.unreviewed_files.add(unit.file_path)
                return []
        if self.cache_only:
            self.cache_misses += 1
            self.unreviewed_files.add(unit.file_path)
            return []
        self._note = unit.repo
        response = self.generate(self.build_prompt_blocks(unit, repo_path), repo=unit.repo)
        parsed_ok = bool(response) and _parse_findings_json(response, unit) is not None
        if self.cache and parsed_ok:
            self.cache.put(key, self.model, response)
        if not parsed_ok:  # over budget, backend down or unparseable: heuristics at most
            self.unreviewed_files.add(unit.file_path)
            if q is not None:
                q.failed_files.add(unit.file_path)
        dropped_findings.model_reply(unit, response or "", _extract_json_array(response) if response else None)
        return _stamp(self.findings_from_response(response, unit), {"model": self.model, "effort": self.effort})

    def findings_from_response(self, response: str, unit: CodeUnit) -> list[Finding]:
        """Parse model output into findings; heuristics only when there is no usable output."""
        if response:
            parsed = _parse_findings_json(response, unit)
            # [] is a valid "no issues" answer — only fall back when parsing failed.
            if parsed is not None:
                return parsed
            self._parse_failures += 1
            if self._parse_failures <= 3:
                logger.warning(
                    "Unparseable LLM output for %s (%s/%s): %.200r",
                    unit.id, self.provider, self.model, response,
                )
        return _heuristic_findings(unit)


def anthropic_sdk_client(*, api_key: str | None = None, base_url: str | None = None,
                         max_retries: int | None = None, timeout: float | None = None) -> Any:
    """Build an Anthropic SDK client inside the gateway (#760). ``CredentialRefused`` when its base URL is plain http
    to a host that may not get the key (#1148): the SDK writes the key's header itself, so it is judged here."""
    import anthropic

    kwargs: dict[str, Any] = {}
    if max_retries is not None:
        kwargs["max_retries"] = max_retries
    if api_key is not None:
        kwargs["api_key"] = api_key
    if base_url is not None:
        kwargs["base_url"] = base_url
    if timeout is not None:
        kwargs["timeout"] = timeout
    client = anthropic.Anthropic(**kwargs)
    # Read back from the client, which sends nothing until it is called: with no *base_url* the SDK takes its own from
    # ANTHROPIC_BASE_URL or a profile. A test's fake has none.
    if url := str(getattr(client, "base_url", None) or ""):
        http_credential.check(url, what="the Anthropic API key")
    return client


def probe_provider_key(provider: str, *, timeout: float = 10.0) -> str:
    """'' when xAI or Gemini answers its free model list on the configured key, else why not (never the key)."""
    from auditor.providers import api_key

    key = api_key(provider)
    url, headers = {
        "xai": ("https://api.x.ai/v1/models", {"Authorization": f"Bearer {key}"}),
        "gemini": ("https://generativelanguage.googleapis.com/v1beta/models?pageSize=1", {"x-goog-api-key": key}),
    }[provider]
    try:
        status = requests.get(url, headers=headers, timeout=timeout).status_code
    except requests.RequestException as exc:
        return f"{provider}: {type(exc).__name__}"
    return "" if status == 200 else f"{provider} answered HTTP {status}"


def probe_anthropic_model(model: str, *, api_key: str | None = None, base_url: str | None = None,
                          timeout: float = 15.0) -> str:
    """'' when ``count_tokens`` for *model* succeeds, else why not. Free (Anthropic doesn't bill it)."""
    try:
        anthropic_sdk_client(api_key=api_key, base_url=base_url, max_retries=1, timeout=timeout).messages.count_tokens(
            model=model, messages=[{"role": "user", "content": "ping"}])
    except Exception as exc:  # noqa: BLE001 — any failure here means every call on this model fails too
        return f"{type(exc).__name__}: {str(exc)[:300]}"
    return ""


def _screen_anthropic_params(params: dict[str, Any], *, where: str) -> dict[str, Any]:
    screened = dict(params)
    if "messages" in screened:
        screened["messages"] = secret_screen.screen_request(screened["messages"], where=where)
    if "system" in screened and screened["system"] is not None:
        screened["system"] = secret_screen.screen_request(screened["system"], where=where)
    return screened


def _record_anthropic_usage(led: Any, lane: str, model: str, msg: Any, *, note: str) -> float:
    billed_model = getattr(msg, "model", None) or model
    record = getattr(led, "record_usage_or_refuse", led.record_usage)
    return float(record(lane, billed_model, msg.usage, note=note))


def anthropic_create(lane: str, model: str, *, note: str = "", client: Any = None,
                     max_retries: int = 4, ledger: Any = None, **params: Any) -> tuple[Any, float]:
    """Check *lane* and *model* caps, screen request text, send an Anthropic Messages call, and record spend.

    Raises :class:`BudgetExceeded` before building a client or sending a request when over cap (#760).
    Returns ``(message, cost_usd)``.
    """
    led = ledger or get_ledger()
    led.check(lane, model)
    screened = _screen_anthropic_params(params, where=note or lane)
    cl = client if client is not None else anthropic_sdk_client(max_retries=max_retries)
    msg = cl.messages.create(model=model, **screened)
    usd = _record_anthropic_usage(led, lane, model, msg, note=note)
    return msg, usd


def _record_cut_stream(led: Any, lane: str, model: str, stream: Any, *, note: str) -> None:
    """Record what a stream that failed part-way had reported by then: its input is billed whatever came of it. The
    API reports output tokens at the end, so a cut stream's output is undercounted. Never raises: the caller's own
    error is the one to see."""
    try:
        msg = stream.current_message_snapshot
    except (AssertionError, AttributeError):  # the SDK asserts one is there: nothing arrived, so nothing known is billed
        logger.info("a %s/%s stream failed before it reported any usage", lane, model)
        return
    try:
        _record_anthropic_usage(led, lane, model, msg, note=note)
    except Exception:
        logger.exception("spend of a cut stream not recorded (%s/%s)", lane, model)


def anthropic_stream(lane: str, model: str, *, note: str = "", client: Any = None,
                     max_retries: int = 4, ledger: Any = None, **params: Any) -> tuple[Any, float]:
    """Check *lane* and *model* caps, screen request text, stream an Anthropic Messages call, and record spend,
    also when the stream fails part-way (:func:`_record_cut_stream`).

    Raises :class:`BudgetExceeded` before building a client or sending a request when over cap (#760).
    Returns ``(final_message, cost_usd)``.
    """
    led = ledger or get_ledger()
    led.check(lane, model)
    screened = _screen_anthropic_params(params, where=note or lane)
    cl = client if client is not None else anthropic_sdk_client(max_retries=max_retries)
    with cl.messages.stream(model=model, **screened) as stream:
        try:
            msg = stream.get_final_message()
        except BaseException:  # an interrupt too: the tokens are billed all the same
            _record_cut_stream(led, lane, model, stream, note=note)
            raise
    usd = _record_anthropic_usage(led, lane, model, msg, note=note)
    return msg, usd


def _anthropic_base_url(endpoint: str) -> str | None:
    """The SDK's base URL from the configured endpoint, which names the messages URL itself
    (``https://api.anthropic.com/v1/messages``); the SDK appends ``/v1/messages``. None: its default."""
    return (endpoint or "").strip().rstrip("/").removesuffix("/v1/messages") or None


def _array_in(value: Any) -> list[Any] | None:
    """``value`` if it is a list; for a wrapper object, its ``findings`` list, else its first list value."""
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        if isinstance(value.get("findings"), list):
            return value["findings"]
        return next((v for v in value.values() if isinstance(v, list)), None)
    return None


def _array_end(text: str, start: int) -> int:
    """Where the array opened at *start* closes, by its square brackets outside strings, or -1. For one that doesn't
    decode, so its braces and commas aren't trusted."""
    depth, quoted = 0, False
    for m in _BRACKET_OR_QUOTE_RE.finditer(text, start):
        if m[0] == '"':
            quoted = not quoted
        elif not quoted and m[0] in "[]":
            depth += 1 if m[0] == "[" else -1
            if not depth:
                return m.start()
    return -1


def _extract_json_array(raw: str) -> Any:
    """Parse a JSON array from model output, tolerating <think> blocks, ``` fences, prose and a
    wrapper object such as ``{"findings": [...], "notes": []}``.

    None when an array of objects was begun but can't be read (cut off, or malformed) and no whole one follows: a
    bracket in a finding's text ("returns [] on error") is not the answer."""
    text = _THINK_RE.sub("", raw).strip()
    for candidate in [text, *_FENCE_RE.findall(text)]:
        try:
            found = _array_in(json.loads(candidate.strip()))
        except json.JSONDecodeError:
            continue
        if found is not None:
            return found
    # Prose around the array: decode a JSON value at each "[" rather than slicing from the first
    # "[" to the last "]", which spans other brackets ("items[0]", a second array, trailing text).
    # Prefer an array of objects (findings), then an empty one, then any array.
    decoder = json.JSONDecoder()
    arrays: list[list[Any]] = []
    unread = False  # an array of objects was begun and doesn't decode
    pos = text.find("[")
    while pos != -1:
        try:
            value, _ = decoder.raw_decode(text, pos)
        except json.JSONDecodeError as exc:
            value = None
            if _FINDINGS_OPEN_RE.match(text, pos):
                unread = True
                if exc.msg.startswith("Unterminated string") or (end := _array_end(text, pos)) < 0:
                    break  # the rest of the text is inside that string, or that array
                pos = end  # a list inside the array ("refs": [{...}]) is part of a finding, not the findings
        if isinstance(value, list):
            if value and all(isinstance(v, dict) for v in value):
                return value
            arrays.append(value)
        pos = text.find("[", pos + 1)
    if unread:
        return None
    return next((a for a in arrays if not a), arrays[0] if arrays else None)


def _stamp(findings: list[Finding], found_by: dict[str, Any]) -> list[Finding]:
    """Name the review each model finding came from. A heuristic's finding has no model."""
    for f in findings:
        if f.source == "llm":
            f.found_by = dict(found_by)
    return findings


def _parse_findings_json(raw: str, unit: CodeUnit) -> list[Finding] | None:
    """Findings from model output; [] for a clean unit, None if the output isn't a JSON array."""
    payload = _extract_json_array(raw)
    if not isinstance(payload, list):
        return None
    findings: list[Finding] = []
    for idx, item in enumerate(payload):
        if not isinstance(item, dict):
            continue
        severity = str(item.get("severity", "LOW")).upper()
        # model prose, stored and briefed: a credential that slipped past the request screen goes no further (#759)
        where = f"finding {unit.id}:{idx}"
        findings.append(
            Finding(
                id=f"llm:{unit.id}:{idx}",
                type=str(item.get("type", "code_quality")),
                severity=severity if severity in {"CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"} else "LOW",
                repo=unit.repo,
                file_path=unit.file_path,
                line=finding_line(item.get("line"), unit),
                title=secret_screen.redact(str(item.get("title", "LLM finding")), where=where),
                description=secret_screen.redact(str(item.get("description", "")), where=where),
                evidence=unit.symbol,
                recommendation=secret_screen.redact(str(item.get("recommendation", "Review and remediate.")),
                                                    where=where),
                source="llm",
            )
        )
    return findings


# Fallback rules, used only when the model gave no usable output. Each must point at a
# concrete line: a string literal assigned to a secret-like name (not a mention of the
# word, an env/config lookup or a hash_password()), a TODO/FIXME comment marker (not
# `todos`), and a bare print( call (not pprint/fingerprint/blueprint/obj.print).
_HEURISTIC_RULES: list[tuple[str, str, str, re.Pattern[str]]] = [
    ("hardcoded_secret", "HIGH", "Potential hardcoded secret", re.compile(
        r"""\b\w*(?:password|passwd|secret|api_?key|token)\w*['"]?\s*(?::\s*[\w\[\], .]+?\s*=|[:=])\s*[rbuf]?(['"])(?P<secret>[^'"\s]{4,})\1""",
        re.IGNORECASE)),
    ("todo_tech_debt", "LOW", "TODO marker found", re.compile(
        r"(?:#|//|/\*|^\s*\*)\s*(?:TODO|FIXME)\b", re.IGNORECASE | re.MULTILINE)),
    ("debug_print", "LOW", "Debug print statement present", re.compile(r"(?<![\w.])print\(")),
]


def _heuristic_findings(unit: CodeUnit) -> list[Finding]:
    text = unit.raw_text
    findings: list[Finding] = []
    for idx, (kind, severity, title, pattern) in enumerate(_HEURISTIC_RULES):
        m = pattern.search(text)
        if not m:
            continue
        offset = text.count("\n", 0, m.start())
        line = source_line(unit, offset)  # a module unit's text isn't contiguous in the file
        shown = text
        if kind == "hardcoded_secret":
            # Findings are stored and served: never copy the secret literal itself. Mask the rule's
            # `secret` group, or the whole match for a rule without one.
            start, end = m.span("secret") if "secret" in pattern.groupindex else m.span()
            shown = text[:start] + "***" + text[end:]
        evidence = shown.split("\n")[offset].strip()[:200] if text else unit.symbol
        findings.append(
            Finding(
                id=f"heuristic:{unit.id}:{idx}",
                type="security" if kind == "hardcoded_secret" else "code_quality",
                severity=severity,
                repo=unit.repo,
                file_path=unit.file_path,
                line=line,
                title=title,
                description=f"Matched heuristic rule: {kind}",
                evidence=evidence or unit.symbol,
                recommendation="Review this code path and apply project standards.",
                source="heuristic",
            )
        )
    return findings
