from __future__ import annotations

import contextlib
import json
import logging
import os
import re
from collections import Counter
from collections.abc import Iterator
from typing import Any

import requests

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
from auditor.retry import breaker_for, with_retries
from auditor.spend_ledger import get_ledger

logger = logging.getLogger(__name__)

# Providers whose endpoint speaks POST /v1/chat/completions (OpenAI, DeepSeek, Qwen, vLLM, …).
OPENAI_CHAT_PROVIDERS = {"openai", "openai-compatible", "xai"}
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)
_FENCE_RE = re.compile(r"```[A-Za-z0-9_-]*[ \t]*\n(.*?)```", re.DOTALL)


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

# v4: v3's lenses with a reachability rule for every finding. The first prompt gate run (#224, 2026-12-01,
# reports/model_eval/20261201-085144) found v3's extra recall paid for with 12 more false positives, nearly all of
# one shape: a trigger the code shown never produces ("if any caller passes…", "if ids can be 0", "if a caller
# mutates the returned dict"), or hardening against values nothing shown creates. v3's "name the concrete input"
# was met by inventing one. v4 asks where the input comes from instead. Opt-in (AI_AUDIT_LLM_PROMPT=v4) until
# the gate judges it against v2 on a fresh sample.
_V4_REACH = """

Every finding needs a trigger the code shown can actually receive or produce:
- a value the code shown itself creates, or
- input that crosses a boundary visible in the code: a request or its body, a response from another \
service, a CLI argument, an environment variable, a file or message it reads.
Do not report what would happen "if a caller passes", "if this value can be zero/negative/huge" or "if \
a caller mutates the returned object" when nothing shown passes, produces or mutates it that way. Do not \
report missing guards (bounds, timeouts, size limits, atomic writes) as hardening advice; report one only \
when the code shown reaches the failure. In the description, say where the triggering input comes from."""

AUDIT_INSTRUCTIONS_V4 = AUDIT_INSTRUCTIONS_V3.replace(
    """

For any finding of this kind, the description MUST give the concrete input, interleaving or failure \
point that breaks it (e.g. "batch 2 of 3 fails → batch 1's ids are in the collection but not the \
ledger"). If you cannot name one, do not report it.""",
    """

For any finding of this kind, the description MUST give the interleaving or failure point that breaks \
it (e.g. "batch 2 of 3 fails → batch 1's ids are in the collection but not the ledger").""" + _V4_REACH, 1)

# v5: v2 plus v3's state lenses narrowed to state that persists or is shared, ranked after security and correctness
# findings, with room for 7. In the v4 gate run (#224, reports/model_eval/20261201-090336) the state lenses found
# every MEDIUM issue v2 missed, but they took the 5 slots from LOW bugs (real bug findings 116 → 92) and 16 of their
# 38 judged findings were false: mostly in-memory state that dies with the call (stale fields, a cache pinning None,
# a buffer not cleared), and the model rated most state findings MEDIUM where the judge said LOW. v4's
# reachability rule did not cut false positives, so v5 drops it. Opt-in (AI_AUDIT_LLM_PROMPT=v5) until the gate
# judges it against v2 on a fresh sample.
_V5_STATE = """
Then, only where the code shown makes it evident, look for state that is left wrong after the call. Report \
one only when the bad state is persisted (a file, database row, object store, external service, or a cache \
or record later runs read) or shared between concurrent calls; state that dies with the call is not a finding:
- a partial failure that leaves two persisted records disagreeing, or one step's side effects in place \
after a later step fails, with no rollback or cleanup
- a retry or re-run that duplicates, overwrites or destroys what an earlier run stored
- read-modify-write or check-then-act on persisted or shared state with no lock, where concurrent calls \
are possible in the code shown
- writes to os.environ or module globals that change what later, unrelated calls do
For each, the description MUST name the failure point or interleaving and what is left wrong \
(e.g. "batch 2 of 3 fails → batch 1's ids are in the collection but not the ledger"). Rate it MEDIUM only \
if it loses or corrupts data a user relies on; otherwise LOW."""

AUDIT_INSTRUCTIONS_V5 = AUDIT_INSTRUCTIONS_V2.replace(
    "\n\nDo NOT report:", _V5_STATE + "\n\nDo NOT report:", 1
).replace(
    "Return a JSON array of at most 5 findings, most important first.",
    "Return a JSON array of at most 7 findings: security and correctness findings first, most important first, "
    "then state findings in the slots that remain.", 1,
).replace("type (security|bug|contract)", "type (security|bug|contract|state)", 1)

PROMPTS = {"v1": AUDIT_INSTRUCTIONS, "v2": AUDIT_INSTRUCTIONS_V2, "v3": AUDIT_INSTRUCTIONS_V3,
           "v4": AUDIT_INSTRUCTIONS_V4, "v5": AUDIT_INSTRUCTIONS_V5}


def _safe_line(value: Any, default: int) -> int:
    try:
        return max(int(value), 0)
    except (TypeError, ValueError, OverflowError):  # OverflowError: inf from "1e999"
        return default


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
        self.lease_counts: Counter[str] = Counter()
        # Effort only applies to Claude; it is part of the cache key so changing it re-reviews.
        self.effort = os.getenv("AI_AUDIT_LLM_EFFORT", "low") if self.provider == "anthropic" else ""
        self.instructions = PROMPTS.get(os.getenv("AI_AUDIT_LLM_PROMPT", "v2"), AUDIT_INSTRUCTIONS_V2)
        self.cache = ReviewCache.from_env()
        self.cache_hits = 0
        # Cache-only: never call the model (used after a batch prefetch so misses
        # can't turn into full-price synchronous calls).
        self.cache_only = os.getenv("AI_AUDIT_LLM_CACHE_ONLY", "").strip().lower() in {"1", "true", "yes", "on"}
        self.cache_misses = 0
        # Files with a unit this client returned no model review for (a cache-only miss, or no
        # usable response). A scan's silence about these proves nothing (pack GC, trust metrics).
        self.unreviewed_files: set[str] = set()
        self._note = ""  # spend-ledger label for the call in flight (repo name)
        # Pre-built ecosystem context injected into every audit prompt
        self._ecosystem_overview = build_ecosystem_overview()
        self._repo_briefing = repo_briefing
        self._anthropic: Any = None  # SDK client, built on first Anthropic call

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
        self.lease_counts[state] += 1
        if len(self.lease_events) < 200:
            event: dict[str, Any] = {"caller": caller, "kind": kind, "state": state}
            if node:
                event["node"] = node
            if detail:
                event["detail"] = detail[:500]
            self.lease_events.append(event)

    def generate(self, prompt: str | list[dict[str, Any]]) -> str:
        """Return the model's text, or "" on failure (logged — callers fall back to heuristics).

        *prompt* may be Anthropic text blocks (build_prompt_blocks); other providers get the
        blocks joined into one string. Local Ollama calls run under a GPU lease (gpu_lease).
        """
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
            if self.provider in OPENAI_CHAT_PROVIDERS:
                payload: dict[str, Any] = {
                    "model": self.model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": self.provider_config.temperature,
                    "max_tokens": 4096,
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
            headers: dict[str, str] = {}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            if not self.breaker.allow():
                self.breaker_skips += 1
                return ""
            text = with_retries(
                lambda: self._do_generate(payload=payload, headers=headers),
                retries=3,
                base_delay_s=1.0,
                retry_if=_transient,
            )
            self.breaker.success()
            return text
        except Exception as exc:  # noqa: BLE001 — never let one unit kill the audit run
            self._failures += 1
            if self.provider != "anthropic" and self.breaker.failure():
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
        lane = self.lane or os.getenv("AI_AUDIT_SPEND_LANE", "audit")
        ledger = get_ledger()
        ledger.check(lane)
        if self._anthropic is None:
            import anthropic

            # The key and endpoint health_check vouched for, not the SDK's own env defaults.
            self._anthropic = anthropic.Anthropic(
                api_key=self.api_key or None, base_url=_anthropic_base_url(self.endpoint),
                max_retries=4, timeout=float(self.timeout_s or 600),
            )
        params: dict[str, Any] = {
            "model": self.model,
            "max_tokens": 8192,
            "messages": [{"role": "user", "content": prompt}],
        }
        if self.effort:
            params["output_config"] = {"effort": self.effort}
        msg = self._anthropic.messages.create(**params)
        try:
            ledger.record_usage(lane, self.model, msg.usage, note=self._note)
        except Exception:  # never fail a paid call over bookkeeping
            logger.exception("spend ledger record failed")
        if msg.stop_reason == "refusal":
            raise RuntimeError(f"Anthropic refusal: {getattr(msg, 'stop_details', None)}")
        return "".join(b.text for b in msg.content if b.type == "text")

    def _do_generate(self, payload: dict[str, Any], headers: dict[str, str]) -> str:
        resp = requests.post(self.endpoint, json=payload, headers=headers, timeout=self.timeout_s)
        resp.raise_for_status()
        body: dict[str, Any] = resp.json()
        if self.provider in OPENAI_CHAT_PROVIDERS and "choices" in body:
            choices = body.get("choices", [])
            if choices and isinstance(choices[0], dict):
                message = choices[0].get("message", {})
                # A null content (reasoning-only or empty completion) is no answer, not "None".
                return str(message.get("content") or "")
        answer = body.get("response")
        # A null "response"/"text" is no answer, not "None".
        return str((body.get("text") or "") if answer is None else answer)

    def health_check(self) -> tuple[bool, str]:
        # Use the short healthcheck timeout — we just want to know if the server responds,
        # not wait for a full model load/generate cycle.
        timeout = self.provider_config.healthcheck_timeout_s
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
        # Cloud providers: don't spend tokens on a probe; just verify a key is configured.
        key_env = self.provider_config.api_key_env or (
            "ANTHROPIC_API_KEY" if self.provider == "anthropic" else ""
        )
        if key_env and not os.getenv(key_env):
            return False, f"{key_env} is not set"
        return True, "ok (key present; endpoint not probed)"

    def build_prompt(self, unit: CodeUnit, repo_path: str = "", instructions: str | None = None) -> str:
        """The per-unit audit prompt (shared by sync, batch, and model-eval paths)."""
        return "".join(b["text"] for b in self.build_prompt_blocks(unit, repo_path, instructions))

    def build_prompt_blocks(self, unit: CodeUnit, repo_path: str = "", instructions: str | None = None,
                            *, ttl: str | None = None) -> list[dict[str, Any]]:
        """build_prompt() as Anthropic text blocks, with prompt-cache breakpoints after the
        ecosystem overview (same for every unit) and the repo briefing (same for every unit of
        a repo). Joined, the blocks are exactly build_prompt(). *ttl* "1h" for batches, whose
        requests run in no particular order; None is the 5-minute default.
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
                (f"{self._ecosystem_overview}\n\n", True),
                (f"{self._repo_briefing}\n\n", True),
                (
                    (
                        f"---\n{file_ctx}\n"
                        f"File: {unit.file_path}\n"
                        f"Symbol: {unit.symbol}\n\n"
                        f"{instructions}\n\n"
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
            cached = self.cache.get(key, *self.legacy_cache_keys(unit))
            if cached is not None:
                parsed = _parse_findings_json(cached, unit)
                if parsed is not None:
                    self.cache_hits += 1
                    return parsed
        if self.cache_only:
            self.cache_misses += 1
            self.unreviewed_files.add(unit.file_path)
            return []
        self._note = unit.repo
        response = self.generate(self.build_prompt_blocks(unit, repo_path))
        parsed_ok = bool(response) and _parse_findings_json(response, unit) is not None
        if self.cache and parsed_ok:
            self.cache.put(key, self.model, response)
        if not parsed_ok:  # over budget, backend down or unparseable: heuristics at most
            self.unreviewed_files.add(unit.file_path)
        return self.findings_from_response(response, unit)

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


def _extract_json_array(raw: str) -> Any:
    """Parse a JSON array from model output, tolerating <think> blocks, ``` fences, prose and a
    wrapper object such as ``{"findings": [...], "notes": []}``."""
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
    pos = text.find("[")
    while pos != -1:
        try:
            value, _ = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            value = None
        if isinstance(value, list):
            if value and all(isinstance(v, dict) for v in value):
                return value
            arrays.append(value)
        pos = text.find("[", pos + 1)
    return next((a for a in arrays if not a), arrays[0] if arrays else None)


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
        findings.append(
            Finding(
                id=f"llm:{unit.id}:{idx}",
                type=str(item.get("type", "code_quality")),
                severity=severity if severity in {"CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"} else "LOW",
                repo=unit.repo,
                file_path=unit.file_path,
                line=_safe_line(item.get("line"), unit.start_line),
                title=str(item.get("title", "LLM finding")),
                description=str(item.get("description", "")),
                evidence=unit.symbol,
                recommendation=str(item.get("recommendation", "Review and remediate.")),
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
        r"""\b\w*(?:password|passwd|secret|api_?key|token)\w*['"]?\s*(?::\s*[\w\[\], .]+?\s*=|[:=])\s*[rbuf]?(['"])[^'"\s]{4,}\1""",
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
            # Findings are stored and served: never copy the secret literal itself.
            shown = text[: m.end(1)] + "***" + text[m.end() - 1 :]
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
