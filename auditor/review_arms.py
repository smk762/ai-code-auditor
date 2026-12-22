"""The models that review code units, and how each one's requests are sent (#1636).

A :class:`Reviewer` is one model at one effort. The batch review may accept several (:func:`accepted`): a unit any of
them has a fresh review of is not sent again, and :func:`find` reads that review back whichever of them wrote it.

Every reviewer gets the same prompt text (``LLMClient.build_prompt_blocks``), screened for credentials, and its reply
goes through the same parser. Claude models go out as Message Batches. The outside models:

- **Google**: the Gemini Batch API, at half price (read 2026-12-22). :class:`GeminiBatches` answers with the shapes
  ``batch_review._harvest`` reads from the Anthropic SDK, so one harvest serves both.
- **xAI**: one chat call per unit, several at a time (:func:`xai_review`). Its batch price is 20% off, not half.

:data:`MAX_OUTPUT_TOKENS` is larger than Claude's 8,192 because their thinking counts toward it, and a reply cut off by
it is lost. No temperature is sent, as for Claude.
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import requests

from auditor import limits, model_scope, secret_screen
from auditor.contracts import CodeUnit
from auditor.job_models import Plan
from auditor.llm_cache import ReviewCache, legacy_review_key, normalise_code, review_key
from auditor.model_registry import REGISTRY
from auditor.outside_models import ENDPOINTS, _transient
from auditor.providers import api_key, billed_tokens, cached_tokens, key_var, provider_of
from auditor.retry import with_retries
from auditor.spend_ledger import cost_usd, get_ledger

logger = logging.getLogger(__name__)

MAX_OUTPUT_TOKENS = 16_000
GEMINI = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_MAX_BYTES = 15_000_000  # the API takes 20 MB of requests in one batch
GEMINI_ENDED = {"BATCH_STATE_SUCCEEDED", "BATCH_STATE_FAILED", "BATCH_STATE_CANCELLED", "BATCH_STATE_EXPIRED"}


@dataclass(frozen=True)
class Reviewer:
    model: str
    effort: str

    @property
    def provider(self) -> str:
        return provider_of(self.model)

    @property
    def outside(self) -> bool:
        return model_scope.provider_class(self.model) == model_scope.OUTSIDE

    def key(self, unit: CodeUnit, instructions: str, code: str | None = None) -> str:
        return review_key(provider=self.provider, model=self.model, effort=self.effort, instructions=instructions,
                          unit=unit, code=code)


def accepted(plan: Plan) -> tuple[Reviewer, ...]:
    """The reviewers whose fresh reviews count for the job: the ones it runs, the ones ``keep_reviews_by`` names, and
    a mix that a pinned model switched off. Without the last two, leaving a mix would pay for its reviews again."""
    entry = REGISTRY.jobs[plan.job]
    models = (*plan.models, *entry.keep_reviews_by, *(entry.mix.models if entry.mix else ()))
    return tuple(Reviewer(m, plan.effort) for m in dict.fromkeys(models))


@dataclass(frozen=True)
class Found:
    reviewer: Reviewer
    key: str
    response: str


def find(cache: ReviewCache, unit: CodeUnit, reviewers: Sequence[Reviewer], instructions: str) -> Found | None:
    """The newest fresh review of *unit* by any of *reviewers*, or None."""
    code = normalise_code(unit.raw_text, unit.language)
    best: tuple[float, Found] | None = None
    for r in reviewers:
        key = r.key(unit, instructions, code)
        legacy = () if r.outside else (legacy_review_key(provider=r.provider, model=r.model, effort=r.effort,
                                                         instructions=instructions, unit=unit),)
        hit = cache.entry(key, *legacy)
        if hit is not None and (best is None or hit[2] > best[0]):
            best = hit[2], Found(r, key, hit[0])
    return best[1] if best else None


# ── what an outside provider may spend a night ───────────────────────────────

def night_left(provider: str, lane: str) -> float:
    """USD *provider*'s reviewers may still spend tonight: ``spend.finder_night_usd`` less what the lane spent and
    holds with it in the last 12 hours. Its monthly cap and the lane's bind too (``SpendLedger.remaining``)."""
    cap = limits.usd(f"spend.finder_night_usd.{provider}")
    if cap is None:
        return 0.0
    ledger = get_ledger()
    spent = sum(r[7] for r in ledger.rows_since(time.time() - 12 * 3600) if r[1] == lane and provider_of(r[2]) == provider)
    return cap - spent - ledger.reserved(lane, provider=provider)


# ── Google: the Gemini Batch API ─────────────────────────────────────────────

def _call(send: Callable[[], Any], what: str) -> dict[str, Any]:
    def once() -> dict[str, Any]:
        resp = send()
        resp.raise_for_status()
        body = resp.json()
        if not isinstance(body, dict):
            raise ValueError(f"{what}: the reply is not an object")
        return body

    return with_retries(once, retries=4, base_delay_s=5.0, what=what,
                        retry_if=lambda exc: _transient(exc) and not isinstance(exc, requests.ReadTimeout))


class GeminiBatches:
    """The Gemini Batch API behind the calls the harvest makes on an Anthropic client (``messages.batches``)."""

    def __init__(self, *, post: Callable[..., Any] | None = None, get: Callable[..., Any] | None = None) -> None:
        self._post, self._get = post, get
        self.messages = SimpleNamespace(batches=self)

    def _headers(self) -> dict[str, str]:
        if not (key := api_key("gemini")):
            raise RuntimeError(f"{key_var('gemini')} is not set")
        return {"x-goog-api-key": key, "Content-Type": "application/json"}

    @staticmethod
    def request(key: str, prompt: str, effort: str) -> dict[str, Any]:
        """One review as the batch takes it. The key comes back in the reply's metadata."""
        return {"metadata": {"key": key}, "request": {
            "contents": [{"role": "user", "parts": [{"text": secret_screen.screen_request(prompt, where="gemini batch")}]}],
            "generationConfig": {"maxOutputTokens": MAX_OUTPUT_TOKENS,
                                 "thinkingConfig": {"thinkingLevel": effort.upper()}}}}

    def create(self, model: str, requests_: list[dict[str, Any]], name: str) -> str:
        """Send one batch and return its id (``batches/…``). Sent once: a retry after a lost answer could pay twice."""
        body = {"batch": {"displayName": name, "inputConfig": {"requests": {"requests": requests_}}}}
        resp = (self._post or requests.post)(f"{GEMINI}/models/{model}:batchGenerateContent", json=body,
                                             headers=self._headers(), timeout=300)
        resp.raise_for_status()
        return str(resp.json()["name"])

    def _operation(self, batch_id: str) -> dict[str, Any]:
        return _call(lambda: (self._get or requests.get)(f"{GEMINI}/{batch_id}", headers=self._headers(), timeout=300),
                     "gemini batch")

    def retrieve(self, batch_id: str) -> Any:
        op = self._operation(batch_id)
        meta = op.get("metadata") or {}
        ended = bool(op.get("done")) or meta.get("state") in GEMINI_ENDED
        waiting = int((meta.get("batchStats") or {}).get("pendingRequestCount") or 0)
        return SimpleNamespace(processing_status="ended" if ended else "in_progress",
                               request_counts=SimpleNamespace(processing=waiting))

    def results(self, batch_id: str) -> Iterator[Any]:
        """Each reply, by its key. A batch that failed as a whole has none: its units are sent again another night."""
        op = self._operation(batch_id)
        if op.get("error"):
            logger.warning("gemini batch %s failed: %s", batch_id, json.dumps(op["error"])[:300])
        out = op.get("response") or (op.get("metadata") or {}).get("output") or {}
        for item in ((out.get("inlinedResponses") or {}).get("inlinedResponses") or []):
            key = str((item.get("metadata") or {}).get("key") or "")
            if not key:
                logger.warning("gemini batch %s: a reply without its key was dropped", batch_id)
                continue
            reply = item.get("response")
            if not isinstance(reply, dict):
                yield SimpleNamespace(custom_id=key, result=SimpleNamespace(type="errored"))
                continue
            parts = (((reply.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
            text = "".join(str(p.get("text") or "") for p in parts if not p.get("thought"))
            u = reply.get("usageMetadata") or {}
            prompt, cached = int(u.get("promptTokenCount") or 0), int(u.get("cachedContentTokenCount") or 0)
            output = max(int(u.get("candidatesTokenCount") or 0) + int(u.get("thoughtsTokenCount") or 0),
                         int(u.get("totalTokenCount") or 0) - prompt)
            usage = {"input_tokens": prompt - cached, "cache_read_input_tokens": cached, "output_tokens": output}
            # no model: the harvest records the one the batch was sent to, which is the one the price table knows
            yield SimpleNamespace(custom_id=key, result=SimpleNamespace(type="succeeded", message=SimpleNamespace(
                model=None, usage=usage, content=[SimpleNamespace(type="text", text=text)])))


# ── xAI: one call per unit ───────────────────────────────────────────────────

def xai_review(reviewer: Reviewer, repo: str, prompt: str, *, lane: str, note: str,
               post: Callable[..., Any] | None = None) -> tuple[str, float]:
    """One review by an xAI model: (its text, USD). Checked and held against the caps first, recorded after."""
    model_scope.check(repo, reviewer.model)
    if not (key := api_key("xai")):
        raise RuntimeError(f"{key_var('xai')} is not set")
    ledger = get_ledger()
    ledger.check(lane, reviewer.model)
    body = {"model": reviewer.model, "max_tokens": MAX_OUTPUT_TOKENS, "reasoning_effort": reviewer.effort,
            "messages": [{"role": "user", "content": secret_screen.screen_request(prompt, where=note)}]}
    guess = int(len(prompt) / 3.5)
    with ledger.hold(lane, cost_usd(reviewer.model, guess, MAX_OUTPUT_TOKENS), model=reviewer.model):
        try:
            data = _call(lambda: (post or requests.post)(
                ENDPOINTS["xai"], json=body, timeout=600,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}), reviewer.model)
        except requests.ReadTimeout:  # sent, so it may be billed: charged in full, and not sent again tonight
            ledger.record_usage_or_refuse(lane, reviewer.model, {"input_tokens": guess, "output_tokens": MAX_OUTPUT_TOKENS},
                                          note=f"{note} (timed out, worst case)")
            raise
        usage = data.get("usage") or {}
        tin, tout = billed_tokens(usage)
        cached = cached_tokens(usage)
        usd = ledger.record_usage_or_refuse(lane, reviewer.model, {
            "input_tokens": tin - cached, "cache_read_input_tokens": cached, "output_tokens": tout}, note=note)
    choice = (data.get("choices") or [{}])[0]
    return str((choice.get("message") or {}).get("content") or ""), usd
