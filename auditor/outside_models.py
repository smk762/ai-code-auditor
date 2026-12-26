"""Outside models: a non-Anthropic model (Gemini, Grok) as an independent judge, on public text only.

Every model that labels, checks or grades findings here is a Claude model, so their agreement is
correlated. An outside model is the control: it sees the same question and its agreement is
measured, but it decides nothing.

What the judge may see is decided in ``auditor/public_scope.py`` and nowhere else:

- only findings in repos GitHub reports ``public`` (a failed lookup counts as private) whose entry in
  ``config/ecosystem.yaml`` sets ``allow_outside_models: true`` (``auditor/model_scope.py``), and
- only text the public-wiki opsec gate passes (``wiki.public.gate``: no private repo names,
  deny-listed terms, private IPs, home paths or emails). The gate fails closed: no deny-list, no
  calls. An item that fails is skipped whole, never redacted.

Models come from ``AI_AUDIT_OUTSIDE_MODELS`` (comma-separated ``<provider>/<model>``, default
``gemini/gemini-3.8-flash``); one whose provider key isn't set is left out. Calls go to the
provider's OpenAI-compatible endpoint, are recorded in the spend ledger (at $0 for a provider in
``AI_AUDIT_FREE_TIER_PROVIDERS``) and are paced by ``AI_AUDIT_OUTSIDE_PACE_S`` (default 7s, inside
Gemini's free-tier requests-per-minute). Replies are cached by request hash, so a rerun sends only
what changed. Parallel processes share a cache file: each write merges what is on disk under a lock,
and an unreadable cache reads as empty (with a warning) rather than stopping every run.

The outside models of a mix (#1636) are not judges: they review code of the repos that opted in, public or not, through
:class:`GeminiBatches`, :func:`xai_review` and :func:`post_chat`.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import requests

from auditor import model_outage, model_scope, secret_screen
from auditor.fsutil import atomic_write_text
from auditor.model_outage import NoKey
from auditor.providers import api_key, billed_tokens, cached_tokens, free_tier, key_var, provider_of
from auditor.retry import with_retries
from auditor.spend_ledger import cost_usd, get_ledger

logger = logging.getLogger(__name__)

ENDPOINTS = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    "xai": "https://api.x.ai/v1/chat/completions",
    # a router for other makers' models (``openrouter/<maker>/<model>``): only a model priced in config/models.yaml
    # is charged its own rate, and its monthly cap (config/limits.yaml) is kept small (``auditor/model_taste.py``)
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
}
DEFAULT_MODELS = "gemini/gemini-3.8-flash"


def configured_models() -> list[str]:
    """Outside models to run: those named in ``AI_AUDIT_OUTSIDE_MODELS`` whose provider key is set."""
    raw = os.getenv("AI_AUDIT_OUTSIDE_MODELS", DEFAULT_MODELS)
    out = []
    for m in (s.strip() for s in raw.split(",")):
        if not m:
            continue
        provider = provider_of(m)
        if provider not in ENDPOINTS:
            logger.warning("outside model %r skipped: no endpoint for provider %r", m, provider)
        elif not api_key(provider):
            logger.info("outside model %r skipped: %s is not set", m, key_var(provider))
        else:
            out.append(m)
    return out


def _transient(exc: Exception) -> bool:
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return True
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return exc.response.status_code >= 500 or exc.response.status_code == 429
    return False


class OutsideClient:
    """Sync chat calls to one outside model, cached on disk and recorded in the ledger."""

    def __init__(self, model: str, cache_dir: str | Path, *, lane: str, pace_s: float | None = None,
                 post: Callable[..., Any] | None = None):
        self.model, self.lane = model, lane
        self.provider = provider_of(model)
        if self.provider not in ENDPOINTS:
            raise ValueError(f"no outside endpoint for {model!r}")
        self.name = model.split("/", 1)[-1]
        self.pace_s = float(os.getenv("AI_AUDIT_OUTSIDE_PACE_S", "7") if pace_s is None else pace_s)
        self._post = post or requests.post
        # a '/' in the name (models/gemini-…) must not point the cache into a subdirectory
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", self.name)
        self._cache_path = Path(cache_dir) / f"outside-{self.provider}-{safe}.json"
        self._cache: dict[str, str] = self._read_cache()
        self._last = 0.0
        self.sent = self.cached = 0
        # The latest call: tokens, cost, latency, attempts (1 + retries), cached.
        self.last: dict[str, Any] = {}

    def _read_cache(self) -> dict[str, str]:
        """The cache on disk; empty when missing, and empty with a warning when unreadable."""
        if not self._cache_path.is_file():
            return {}
        try:
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.warning("outside model cache %s unreadable, starting empty: %s", self._cache_path, exc)
            return {}
        if not isinstance(data, dict):
            logger.warning("outside model cache %s is not a JSON object, starting empty", self._cache_path)
            return {}
        return data

    def _save(self, k: str, text: str) -> None:
        """Add one reply to the cache file, keeping what other processes wrote since this one read it."""
        self._cache_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._cache_path.with_name(f".{self._cache_path.name}.lock"), "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                self._cache = {**self._read_cache(), **self._cache, k: text}
                atomic_write_text(self._cache_path, json.dumps(self._cache, indent=1))
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    @staticmethod
    def key(system: str, user: str, model: str) -> str:
        return hashlib.sha256(json.dumps([model, system, user]).encode("utf-8")).hexdigest()[:24]

    def complete(self, system: str, user: str, *, note: str = "", max_tokens: int = 8000) -> str:
        k = self.key(system, user, self.model)
        if k in self._cache:
            self.cached += 1
            self.last = {"cached": True, "input_tokens": 0, "output_tokens": 0, "cost": 0.0,
                         "latency_s": 0.0, "attempts": 0}
            return self._cache[k]
        key = api_key(self.provider)
        if not key:
            raise RuntimeError(f"{key_var(self.provider)} is not set")
        paid = not free_tier(self.provider)
        if paid:
            get_ledger().check(self.lane, self.model)
        wait = self.pace_s - (time.monotonic() - self._last)
        if self._last and wait > 0:
            time.sleep(wait)
        body = {"model": self.name, "max_tokens": max_tokens, "temperature": 0,
                "messages": secret_screen.screen_request(
                    ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": user}],
                    where=note)}

        attempts = 0

        def call() -> dict[str, Any]:
            nonlocal attempts
            attempts += 1
            try:
                resp = self._post(ENDPOINTS[self.provider], json=body, timeout=180,
                                  headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
            except requests.Timeout as exc:
                # a read timeout after the request went out: the provider may have generated and billed the
                # whole reply. Charge the worst case now, as the retry that follows can't tell us what it cost.
                if paid and not isinstance(exc, requests.ConnectTimeout):
                    try:
                        get_ledger().record(self.lane, self.model, int(len(system + user) / 3.5), max_tokens,
                                            note=f"{note} (timed out, worst case)")
                    except Exception:
                        logger.exception("spend ledger record failed")
                raise
            resp.raise_for_status()
            return resp.json()

        # held at its worst case (the whole max_tokens) until the real cost is recorded, so a parallel
        # process can't spend the same money while this call runs (#411)
        worst = cost_usd(self.model, int(len(system + user) / 3.5), max_tokens)
        with (get_ledger().hold(self.lane, worst, model=self.model) if paid else contextlib.nullcontext()):
            t0 = time.monotonic()
            try:
                data = with_retries(call, retries=4, base_delay_s=15.0, retry_if=_transient, what=self.model)
            finally:
                self._last = time.monotonic()
                self.last = {"cached": False, "latency_s": round(self._last - t0, 2), "attempts": attempts,
                             "input_tokens": 0, "output_tokens": 0, "cost": 0.0}
            tin, tout = billed_tokens(data.get("usage") or {})
            self.last.update(input_tokens=tin, output_tokens=tout, cost=cost_usd(self.model, tin, tout))
            try:
                # the full id, as check and hold get it: the bare name can lose the provider (and its free tier)
                get_ledger().record(self.lane, self.model, tin, tout, note=note)
            except Exception:
                logger.exception("spend ledger record failed")
        choices = data.get("choices") or [{}]
        text = str((choices[0].get("message") or {}).get("content") or "")
        finish = choices[0].get("finish_reason")
        self.sent += 1
        if not text.strip():
            return text  # no answer is not cached: the next run asks again
        if finish is not None and finish != "stop":
            # cut off (finish_reason "length" at max_tokens) or stopped by a filter: returned, never cached, so the
            # next run asks again instead of being served a partial answer
            logger.warning("outside model %s reply not cached: finish_reason=%r", self.model, finish)
            return text
        try:
            self._save(k, text)
        except OSError:
            # the reply is paid for: a cache that can't be written must not lose it
            logger.exception("outside model cache %s not written", self._cache_path)
        return text

# ── one chat call, metered by its caller ─────────────────────────────────────

def _answer(send: Callable[[], Any], what: str) -> dict[str, Any]:
    """The JSON object *send* gets, retried when the provider is busy, but never after a read timeout: the request was
    sent, so a second one could pay twice."""
    def once() -> dict[str, Any]:
        resp = send()
        resp.raise_for_status()
        body = resp.json()
        if not isinstance(body, dict):
            raise ValueError(f"{what}: the reply is not an object")
        return body

    return with_retries(once, retries=4, base_delay_s=5.0, what=what,
                        retry_if=lambda exc: _transient(exc) and not isinstance(exc, requests.ReadTimeout))


def has_chat(model: str) -> bool:
    return provider_of(model) in ENDPOINTS


def post_chat(model: str, body: dict[str, Any], *, post: Callable[..., Any] | None = None) -> dict[str, Any]:
    """*body* answered by *model*'s chat-completions endpoint. It sends, and no more: the caller has checked that the
    repo opted in, screened the text, and checked and held the lane, and it records the usage (:func:`xai_review`,
    ``conductor.llm.tool_turn``)."""
    provider = provider_of(model)
    if not (key := api_key(provider)):
        raise NoKey(f"{key_var(provider)} is not set")
    return _answer(lambda: (post or requests.post)(
        ENDPOINTS[provider], json=body, timeout=600,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}), model)


# ── reviews for the nightly batch (``auditor/batch_review.py``, #1636) ───────
#
# Google: the Gemini Batch API, at half price (read 2026-12-22), with the shapes ``batch_review._harvest`` reads from the
# Anthropic SDK, so one harvest serves both. xAI: one chat call per unit, or two (ASK_AGAIN); its
# batch price is 20% off, not half.
# MAX_OUTPUT_TOKENS is larger than Claude's 8,192 because their thinking counts toward it, and a reply cut off by it is
# lost. No temperature is sent, as for Claude.

MAX_OUTPUT_TOKENS = 16_000
GEMINI = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_MAX_BYTES = 15_000_000  # the API takes 20 MB of requests in one batch
GEMINI_ENDED = {"BATCH_STATE_SUCCEEDED", "BATCH_STATE_FAILED", "BATCH_STATE_CANCELLED", "BATCH_STATE_EXPIRED"}


class GeminiBatches:
    """The Gemini Batch API behind the calls the harvest makes on an Anthropic client (``messages.batches``)."""

    def __init__(self, *, post: Callable[..., Any] | None = None, get: Callable[..., Any] | None = None) -> None:
        self._post, self._get = post, get
        self.messages = SimpleNamespace(batches=self)

    def _headers(self) -> dict[str, str]:
        if not (key := api_key("gemini")):
            raise NoKey(f"{key_var('gemini')} is not set")
        return {"x-goog-api-key": key, "Content-Type": "application/json"}

    @staticmethod
    def request(repo: str, model: str, key: str, prompt: str, effort: str) -> dict[str, Any]:
        """One review of *repo*'s code as the batch takes it; refused unless the repo opted in. The key comes back in
        the reply's metadata."""
        model_scope.check(repo, model)
        return {"metadata": {"key": key}, "request": {
            "contents": [{"role": "user", "parts": [{"text": secret_screen.screen_request(prompt, where="gemini batch")}]}],
            "generationConfig": {"maxOutputTokens": MAX_OUTPUT_TOKENS,
                                 "thinkingConfig": {"thinkingLevel": effort.upper()}}}}

    def create(self, model: str, requests_: list[dict[str, Any]], name: str) -> str:
        """Send one batch and return its id (``batches/…``). Sent again only when the first send proves it was not
        taken (``model_outage.never_sent``): a retry after a lost answer could pay twice."""
        body = {"batch": {"displayName": name, "inputConfig": {"requests": {"requests": requests_}}}}

        def once() -> str:
            resp = (self._post or requests.post)(f"{GEMINI}/models/{model}:batchGenerateContent", json=body,
                                                 headers=self._headers(), timeout=300)
            resp.raise_for_status()
            return str(resp.json()["name"])

        return with_retries(once, retries=4, base_delay_s=5.0, what=f"{model} batch",
                            retry_if=lambda exc: model_outage.never_sent(exc) and not model_outage.refused(exc))

    def find(self, name: str) -> str:
        """The id of the batch sent as *name*, or "" when the API lists none. Raises when it can't be listed."""
        token = ""
        for _ in range(20):
            url = f"{GEMINI}/batches?pageSize=100{f'&pageToken={token}' if token else ''}"
            page = _answer(partial(self._get or requests.get, url, headers=self._headers(), timeout=300),
                           "gemini batches")
            for op in page.get("operations") or []:
                if (op.get("metadata") or {}).get("displayName") == name:
                    return str(op["name"])
            if not (token := str(page.get("nextPageToken") or "")):
                return ""
        raise RuntimeError(f"more than 20 pages of gemini batches, and {name} not among them")

    def _operation(self, batch_id: str) -> dict[str, Any]:
        return _answer(lambda: (self._get or requests.get)(f"{GEMINI}/{batch_id}", headers=self._headers(), timeout=300),
                       "gemini batch")

    def retrieve(self, batch_id: str) -> Any:
        op = self._operation(batch_id)
        meta = op.get("metadata") or {}
        ended = bool(op.get("done")) or meta.get("state") in GEMINI_ENDED
        waiting = int((meta.get("batchStats") or {}).get("pendingRequestCount") or 0)
        failed = bool(op.get("error")) or meta.get("state") in GEMINI_ENDED - {"BATCH_STATE_SUCCEEDED"}
        return SimpleNamespace(processing_status="ended" if ended else "in_progress", billed=ended and not failed,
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
            answer = (reply.get("candidates") or [{}])[0]
            parts = ((answer.get("content") or {}).get("parts") or [])
            text = "".join(str(p.get("text") or "") for p in parts if not p.get("thought"))
            u = reply.get("usageMetadata") or {}
            prompt, cached = int(u.get("promptTokenCount") or 0), int(u.get("cachedContentTokenCount") or 0)
            output = max(int(u.get("candidatesTokenCount") or 0) + int(u.get("thoughtsTokenCount") or 0),
                         int(u.get("totalTokenCount") or 0) - prompt)
            usage = {"input_tokens": prompt - cached, "cache_read_input_tokens": cached, "output_tokens": output}
            # no model: the harvest records the one the batch was sent to, which is the one the price table knows
            yield SimpleNamespace(custom_id=key, result=SimpleNamespace(type="succeeded", message=SimpleNamespace(
                model=None, usage=usage, stop_reason=answer.get("finishReason"),
                content=[SimpleNamespace(type="text", text=text)])))


# ── xAI: a call per unit, or two ─────────────────────────────────────────────

# Told nothing about tools, Grok ended 12 of 31 reviews early (2026-12-22) with a sentence on what it would open next and
# no findings. Asked once more in the same conversation, all 8 of the measured ones answered. A JSON schema on the reply
# also got an answer every time, but several took only 116 to 146 output tokens: the early stop came back as "no
# findings", which nobody could tell from a clean unit.
ASK_AGAIN = ("You have no tools and can't open other files: everything you can see is in the message above. "
             "Finish the review from that, and reply with only the JSON array.")


@dataclass(frozen=True)
class XaiReview:
    text: str
    usd: float
    asked_again: bool = False
    no_second: str = ""  # why a reply that needed a second ask got no answer to one


def _xai_turn(model: str, effort: str, messages: list[dict[str, Any]], *, lane: str, note: str, review_key: str,
              post: Callable[..., Any] | None) -> tuple[str, float, str]:
    """One call: (its text, USD, why it ended). Checked and held against the caps first, recorded after, under
    ``xai:<a fresh id>:<review_key>``. The hold is a high estimate, not a bound: xAI doesn't count reasoning toward
    ``max_tokens`` but bills it as output (``billed_tokens``), and one reply was billed 23,998 tokens at 16,000."""
    ledger = get_ledger()
    ledger.check(lane, model)
    messages = secret_screen.screen_request(messages, where=note)
    guess = int(sum(len(m["content"]) for m in messages) / 3.5)
    key = f"xai:{uuid.uuid4().hex}:{review_key}"
    body = {"model": model, "max_tokens": MAX_OUTPUT_TOKENS, "reasoning_effort": effort, "messages": messages}
    with ledger.hold(lane, cost_usd(model, guess, MAX_OUTPUT_TOKENS), model=model):
        try:
            data = post_chat(model, body, post=post)
        except requests.ReadTimeout:  # sent, so it may be billed: charged as held, and not sent again tonight
            ledger.record_usage_or_refuse(lane, model, {"input_tokens": guess, "output_tokens": MAX_OUTPUT_TOKENS},
                                          note=f"{note} (timed out, estimate)", key=key)
            raise
        usage = data.get("usage") or {}
        if not usage:  # answered, so billed, but it doesn't say how much: charged as held, never as $0
            logger.warning("%s: %s answered with no usage, charged as held (an estimate)", note, model)
            usd = ledger.record_usage_or_refuse(lane, model, {"input_tokens": guess, "output_tokens": MAX_OUTPUT_TOKENS},
                                                note=f"{note} (no usage in the reply, estimate)", key=key)
        else:
            tin, tout = billed_tokens(usage)
            cached = cached_tokens(usage)
            usd = ledger.record_usage_or_refuse(lane, model, {
                "input_tokens": tin - cached, "cache_read_input_tokens": cached, "output_tokens": tout}, note=note, key=key)
    choice = (data.get("choices") or [{}])[0]
    return str((choice.get("message") or {}).get("content") or ""), usd, str(choice.get("finish_reason") or "")


def xai_review(model: str, effort: str, repo: str, prompt: str, *, lane: str, note: str, review_key: str,
               readable: Callable[[str], bool], post: Callable[..., Any] | None = None,
               ask_again: str = ASK_AGAIN) -> XaiReview:
    """One review by an xAI model. A reply that isn't *readable* and wasn't cut off by length is asked for once more
    (*ask_again*, which names the shape the prompt asked for). Each call is charged under *review_key*, so a unit's
    cost adds up. Raises only for the first call: from then on the unit was sent and paid for, so a second one that
    fails leaves the first reply, and why (``no_second``)."""
    model_scope.check(repo, model)
    messages = [{"role": "user", "content": prompt}]

    def turn() -> tuple[str, float, str]:
        return _xai_turn(model, effort, messages, lane=lane, note=note, review_key=review_key, post=post)

    text, usd, ended = turn()
    if ended == "length" or readable(text):
        return XaiReview(text, usd)
    messages += [{"role": "assistant", "content": text}, {"role": "user", "content": ask_again}]
    try:
        again, more, _ = turn()
    except Exception as exc:
        why = model_outage.key_refused(exc) or f"{type(exc).__name__}: {str(exc)[:200]}"
        logger.warning("%s gave no findings array and could not be asked again (%s)", model, why, exc_info=True)
        return XaiReview(text, usd, asked_again=not model_outage.never_sent(exc), no_second=why)
    return XaiReview(again, usd + more, asked_again=True)
