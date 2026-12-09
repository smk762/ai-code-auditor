"""Cloud model providers: which one a model belongs to, whether its key is set, and whether its
calls are free.

The usage dashboard shows a panel per provider whose key is set (or that has spend this month),
so a provider appears when its key goes into ``.env`` and disappears when it is taken out.

A provider listed in ``AI_AUDIT_FREE_TIER_PROVIDERS`` (comma-separated, e.g. ``gemini``) is on a
free tier: its calls are recorded with their tokens at $0 and no lane budget blocks them. Leave it
out once billing is enabled, or the ledger under-reports what the calls cost.

Anthropic and local models may see any repo's code. Others are outside models: they see a repo only
when its entry in ``config/ecosystem.yaml`` sets ``allow_outside_models: true`` (``auditor/model_scope.py``),
and the outside-model judge (``auditor/outside_models.py``) also needs it public and opsec-clean.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Provider:
    id: str
    label: str
    key_env: str
    prefixes: tuple[str, ...]  # bare model-name prefixes, after any "<provider>/" is dropped


PROVIDERS: tuple[Provider, ...] = (
    Provider("anthropic", "Anthropic (Claude)", "ANTHROPIC_API_KEY", ("claude",)),
    Provider("gemini", "Google Gemini", "GEMINI_API_KEY", ("gemini",)),
    Provider("xai", "xAI (Grok)", "XAI_API_KEY", ("grok",)),
    Provider("openai", "OpenAI", "OPENAI_API_KEY", ("gpt", "o1", "o3", "o4")),
)
BY_ID = {p.id: p for p in PROVIDERS}
LOCAL = "local"
# Ledger rows the dashboard can't attribute to a model (record_manual's evals, baselines).
MANUAL = "manual"


def provider_of(model: str) -> str:
    """Provider id for a model name, with or without a ``<provider>/`` prefix.

    ``ollama/…`` is ``local``; ``manual`` ledger entries are ``manual``; an unknown name is ``""``.
    """
    if model.startswith(("ollama/", "ollama_chat/")):
        return LOCAL
    if model == MANUAL:
        return MANUAL
    head, _, bare = model.partition("/")
    if bare and head in BY_ID:
        return head
    name = bare or head
    if head == "anthropic":
        return "anthropic"
    for p in PROVIDERS:
        if name.startswith(p.prefixes):
            return p.id
    return ""


def key_set(provider: str) -> bool:
    p = BY_ID.get(provider)
    return bool(p and os.getenv(p.key_env, "").strip())


def free_tier(provider: str) -> bool:
    raw = os.getenv("AI_AUDIT_FREE_TIER_PROVIDERS", "")
    return provider in {s.strip().lower() for s in raw.split(",") if s.strip()}


def api_key(provider: str) -> str:
    p = BY_ID.get(provider)
    return os.getenv(p.key_env, "").strip() if p else ""


def cached_tokens(usage: dict[str, Any]) -> int:
    """The prompt tokens an OpenAI-style ``usage`` says were read from the provider's cache
    (``prompt_tokens_details.cached_tokens``: xAI and Gemini's compatible endpoint both report it). They are part of
    ``prompt_tokens`` and bill at the model's cache-read rate. 0 when the reply doesn't say, so an unknown shape is
    charged in full."""
    details = usage.get("prompt_tokens_details")
    try:
        cached = int((details or {}).get("cached_tokens") or 0) if isinstance(details, dict) else 0
    except (TypeError, ValueError):
        return 0
    return max(0, min(cached, int(usage.get("prompt_tokens") or 0)))


def billed_tokens(usage: dict[str, Any]) -> tuple[int, int]:
    """(input, output) tokens to charge from an OpenAI-style ``usage`` (OpenAI, xAI, Gemini's compatible endpoint).
    Reasoning tokens bill as output, and providers disagree on whether ``completion_tokens`` includes them, so
    output is whichever is larger: the completion count, or the total less the prompt."""
    tin = int(usage.get("prompt_tokens") or 0)
    tout = int(usage.get("completion_tokens") or 0)
    total = int(usage.get("total_tokens") or 0)
    return tin, max(tout, total - tin)


OUTSIDE_TOOL = "fix-loop"  # the tool part of an outside session's agent id: auditor/fix_loop.py runs it


def is_outside(model: str) -> bool:
    """Whether *model* is an outside provider's (its pack-loop sessions run in :mod:`auditor.fix_loop`, not Claude
    Code)."""
    return provider_of(model) in {p.id for p in PROVIDERS if p.id != "anthropic"}
