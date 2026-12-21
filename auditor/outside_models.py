"""Outside models: a non-Anthropic model (Gemini, Grok) as an independent judge, on public text only.

Every model that labels, checks or grades findings here is a Claude model, so their agreement is
correlated. An outside model is the control: it sees the same question and its agreement is
measured, but it decides nothing.

What it may see is decided here and nowhere else:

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
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests

from auditor import model_scope, secret_screen
from auditor.fsutil import atomic_write_text
from auditor.providers import api_key, billed_tokens, free_tier, key_var, provider_of
from auditor.retry import with_retries
from auditor.spend_ledger import cost_usd, get_ledger

logger = logging.getLogger(__name__)

ENDPOINTS = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    "xai": "https://api.x.ai/v1/chat/completions",
}
DEFAULT_MODELS = "gemini/gemini-3.8-flash"
PUBLIC = "public"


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


class PublicScope:
    """Whether a piece of text from a repo may be sent to an outside model."""

    def __init__(self, *, visibility: Callable[[str], str | None] | None = None,
                 denylist: list[str] | None = None, repos: list[str] | None = None,
                 opted_in: Callable[[str], bool] | None = None):
        from wiki import public

        # allow_outside_models in config/ecosystem.yaml (auditor/model_scope.py): off for every repo by default.
        self._opted_in = opted_in or model_scope.opted_in
        self._opt: dict[str, bool] = {}
        if visibility is None:
            from auditor.merge_poll import github_token

            token = github_token()
            visibility = lambda r: public.github_visibility(r, token)
        if repos is None:
            from auditor.config import load_ecosystem_config

            repos = [r.name for r in load_ecosystem_config().repos]
        self._lookup = visibility
        self._vis: dict[str, str | None] = {}
        # Raises without a deny-list: fail closed, as the public export does.
        self.denylist = public.load_denylist() if denylist is None else denylist
        if not any(t.strip() for t in self.denylist):  # the gate skips blank entries: they filter nothing
            raise ValueError("outside models need a non-empty opsec deny-list")
        self.private_names = public.private_repo_names({r: self.visibility(r) for r in repos})

    def visibility(self, repo: str) -> str | None:
        if repo not in self._vis:
            self._vis[repo] = self._lookup(repo)
        return self._vis[repo]

    def refusal(self, repo: str, text: str) -> str | None:
        """Why *text* from *repo* may not be sent, or None. The reason never quotes the match."""
        from wiki.public import gate

        if not repo or self.visibility(repo) != PUBLIC:
            return "repo not public"
        if repo not in self._opt:
            self._opt[repo] = bool(self._opted_in(repo))
        if not self._opt[repo]:
            return "repo not opted in"
        hit = gate(text, self.denylist, self.private_names)
        return f"opsec gate: {hit[0]}" if hit else None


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
        self.sent += 1
        if not text.strip():
            return text  # no answer is not cached: the next run asks again
        try:
            self._save(k, text)
        except OSError:
            # the reply is paid for: a cache that can't be written must not lose it
            logger.exception("outside model cache %s not written", self._cache_path)
        return text
