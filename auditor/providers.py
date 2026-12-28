"""Cloud model providers: which one a model belongs to, whether its key is set, and whether its
calls are free.

The usage dashboard shows a panel per provider whose key is set (or that has spend this month),
so a provider appears when its key goes into ``.env`` and disappears when it is taken out.

A provider listed in ``AI_AUDIT_FREE_TIER_PROVIDERS`` (comma-separated, e.g. ``gemini``) is on a
free tier: its calls are recorded with their tokens at $0 and no lane budget blocks them. Leave it
out once billing is enabled, or the ledger under-reports what the calls cost.

**Own keys** (2026-12-13): the suite's provider keys (``GEMINI_API_KEY``, ``XAI_API_KEY``, ``OPENAI_API_KEY`` in
``/etc/argus/suite.env``) are shared by every suite service, so a provider's console and this ledger can't be
reconciled: other services' calls show in one and not the other. The auditor reads its own key first, under
``AI_AUDIT_<shared name>`` (:func:`key_var`; ``AI_AUDIT_GEMINI_API_KEY``), and falls back to the shared one with
a warning (:func:`key_source` says ``shared``; ``ai-audit budget`` and the watchdog flag it). Configs and the
conductor name the shared variable and read through :func:`key_for_env` / :func:`litellm_key`. No outside
provider's key, shared or own, reaches the fix loop's git or a Claude pack-loop session (``pack_loop.session_env``,
``session_settings``). Anthropic keeps ``ANTHROPIC_API_KEY``: Claude Code and
LiteLLM read that name themselves.

Anthropic and local models may see any repo's code. Others are outside models: they see a repo only
when its entry in ``config/ecosystem.yaml`` sets ``allow_outside_models: true`` (``auditor/model_scope.py``),
and the outside-model judge (``auditor/outside_models.py``) also needs it public and opsec-clean.

A model id answers two questions, and each has its own function (#571):

- :func:`provider_of` is who **hosts** the call: whose servers see what it is sent and whose account pays for it.
  Model scope, conductor fallbacks, the spend ledger, its caps and the usage panels ask this. A hosting prefix
  names its host whatever model follows it: ``vertex_ai/claude-…`` is Google Vertex AI's (``vertex``), not
  Anthropic's, so it is an outside model and its spend is Vertex's. A ``<prefix>/`` this module doesn't know is
  no provider at all (``""``): never the bare name's, so an unknown host is outside and never exempt.
- :func:`model_vendor_of` is who **made** the model, whoever hosts it. An agent id's model part ignores the host
  (``trailers.canonical_model``: ``vertex_ai/claude-opus-5-5`` is ``claude-opus-5.5``); its tool part is the harness
  that ran the session (``trailers.agent_for``), which the pack loop picks by host (:func:`is_outside`). Only an id
  named without its harness (an old run-log row) takes the tool from the maker (:func:`is_outside_maker`): a Claude
  model's is Claude Code, whoever hosts it, and one whose maker this module doesn't know is never Claude Code's.

A hosted provider (``hosted``) has no bare model names of its own, and its monthly cap defaults to 0
(``auditor/limits.py``), so nothing is spent there until a person sets one. OpenRouter alone has a chat endpoint
(``outside_models.ENDPOINTS``), for the model taste (``auditor/model_taste.py``) and for pack-loop sessions
(:data:`PACK_LOOP`), which the loop starts only on a model a person names (``pack-loop --model`` or
``--assign``, an arm of a comparison) or on that model's PRs.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Provider:
    id: str
    label: str
    key_env: str
    prefixes: tuple[str, ...]  # bare model-name prefixes of the models it makes, after any "<prefix>/" is dropped
    heads: tuple[str, ...] = ()  # the "<prefix>/" routes it hosts; () means its own id
    hosted: bool = False  # hosts other makers' models (a cloud platform or router), makes none of its own
    own_key: bool = False  # the auditor reads its own key, AI_AUDIT_<key_env>, before the suite's shared one

    @property
    def own_env(self) -> str:
        """The auditor's own key's variable, or "" when this provider has none (Anthropic, the hosted platforms)."""
        return f"{OWN_KEY_PREFIX}{self.key_env}" if self.own_key else ""


logger = logging.getLogger(__name__)

OWN_KEY_PREFIX = "AI_AUDIT_"  # an own key's name is this before the shared one's: AI_AUDIT_GEMINI_API_KEY

PROVIDERS: tuple[Provider, ...] = (
    Provider("anthropic", "Anthropic (Claude)", "ANTHROPIC_API_KEY", ("claude",)),
    Provider("gemini", "Google Gemini", "GEMINI_API_KEY", ("gemini",), own_key=True),
    Provider("xai", "xAI (Grok)", "XAI_API_KEY", ("grok",), own_key=True),
    Provider("openai", "OpenAI", "OPENAI_API_KEY", ("gpt", "o1", "o3", "o4"), own_key=True),
    # Hosting prefixes (LiteLLM's provider names) for platforms that serve other makers' models.
    Provider("vertex", "Google Vertex AI", "VERTEXAI_PROJECT", (), ("vertex_ai", "vertex_ai_beta", "vertex"), True),
    Provider("bedrock", "AWS Bedrock", "AWS_BEARER_TOKEN_BEDROCK", (), ("bedrock",), True),
    Provider("azure", "Microsoft Azure", "AZURE_API_KEY", (), ("azure", "azure_ai", "azure_text"), True),
    Provider("openrouter", "OpenRouter", "OPENROUTER_API_KEY", (), ("openrouter",), True),
)
BY_ID = {p.id: p for p in PROVIDERS}
# Providers that make models: every one but the hosted platforms.
MAKERS: tuple[Provider, ...] = tuple(p for p in PROVIDERS if not p.hosted)
# Providers with a pack-loop night budget and per-severity cap (config/limits.yaml).
PACK_LOOP: tuple[Provider, ...] = (*MAKERS, BY_ID["openrouter"])
_BY_HEAD = {h: p.id for p in PROVIDERS for h in (p.heads or (p.id,))}
LOCAL = "local"
LOCAL_HEADS = ("ollama/", "ollama_chat/")
# Ledger rows the dashboard can't attribute to a model (record_manual's evals, baselines).
MANUAL = "manual"

# A Bedrock id names its maker and a region before the model (``us.anthropic.claude-…-v1:0``); a Vertex id may pin
# a snapshot with ``@`` (``claude-…@20250514``). Neither is part of the model's own name.
_HOSTED_NAME_HEAD = re.compile(r"^(?:[a-z]{2,6}(?:-[a-z]+)?\.)?(?:anthropic|openai|xai|google|meta|amazon|mistral)\.")
_HOSTED_NAME_TAIL = re.compile(r"(?:@[\w.-]+|-v\d+:\d+)$")


def provider_of(model: str) -> str:
    """Who hosts *model*: the provider whose servers see the call and whose account pays for it.

    A bare name is its maker's own API (``claude-…`` is ``anthropic``); ``<prefix>/…`` is the provider that prefix
    routes to, whatever model follows (``vertex_ai/claude-…`` is ``vertex``). ``ollama/…`` is ``local``; ``manual``
    ledger entries are ``manual``. A bare Bedrock id (``us.anthropic.claude-…-v1:0``) is ``bedrock``. An unknown
    name, and any unknown ``<prefix>/``, is ``""``: never the bare name's provider, so a model behind a host this
    module doesn't know is never in scope as Anthropic's or local. Its spend has no cap of its own: the total cap
    counts it, with Anthropic's.
    """
    if model.startswith(LOCAL_HEADS):
        return LOCAL
    if model == MANUAL:
        return MANUAL
    head, sep, _ = model.partition("/")
    if sep:
        return _BY_HEAD.get(head.lower(), "")
    if _HOSTED_NAME_HEAD.match(model):  # a bare Bedrock id (``us.anthropic.claude-…``): LiteLLM sends it to Bedrock
        return "bedrock"
    return _maker_by_name(model)


def model_name_of(model: str) -> str:
    """The model's own name, whoever hosts it: the last ``/`` segment, without a Bedrock region and maker
    (``us.anthropic.``) or a hosted snapshot suffix (``@20250514``, ``-v1:0``)."""
    name = str(model or "").rsplit("/", 1)[-1]
    return _HOSTED_NAME_TAIL.sub("", _HOSTED_NAME_HEAD.sub("", name))


def model_vendor_of(model: str) -> str:
    """Who made *model*, whichever provider hosts it (``vertex_ai/claude-…`` and ``claude-…`` are both
    ``anthropic``). For grouping agents by model (trust, promotion, model tiers), never for scope or spend:
    those ask :func:`provider_of`. ``local``, ``manual`` and ``""`` as :func:`provider_of` has them."""
    if model.startswith(LOCAL_HEADS):
        return LOCAL
    if model == MANUAL:
        return MANUAL
    if got := _maker_by_name(model_name_of(model)):
        return got
    head, sep, _ = model.partition("/")
    host = _BY_HEAD.get(head.lower(), "") if sep else ""
    return host if host and not BY_ID[host].hosted else ""  # ``xai/some-model``: its maker's own route


def _maker_by_name(name: str) -> str:
    for p in MAKERS:
        if name.startswith(p.prefixes):
            return p.id
    return ""


def key_source(provider: str) -> str:
    """Where *provider*'s key comes from now: ``own`` (the auditor's ``AI_AUDIT_<name>``), ``shared`` (the suite's
    name: other services' calls go on the same key) or "" (none set)."""
    p = BY_ID.get(provider)
    if not p:
        return ""
    if p.own_env and os.getenv(p.own_env, "").strip():
        return "own"
    return "shared" if os.getenv(p.key_env, "").strip() else ""


def key_var(provider: str) -> str:
    """The variable *provider*'s key is read from now; with none set, the one to set (the own key's, if it has
    one). "" for a provider this module doesn't know."""
    p = BY_ID.get(provider)
    if not p:
        return ""
    return p.key_env if key_source(provider) == "shared" or not p.own_env else p.own_env


def key_for_env(name: str) -> str:
    """The key a config names by its shared variable (``api_key_env: XAI_API_KEY``): for a provider with an own key,
    :func:`api_key` (the own key first, the shared one warned); any other name, that variable as set."""
    p = next((p for p in PROVIDERS if p.own_env and p.key_env == name), None)
    return api_key(p.id) if p else os.getenv(name, "").strip()


def litellm_key(model: str) -> dict[str, str]:
    """``{"api_key": ...}`` for a LiteLLM call on *model* when its provider has an own key and a key is set: LiteLLM
    would otherwise read the shared variable itself. ``{}`` otherwise (Anthropic, local, no key: LiteLLM's own)."""
    pid = provider_of(model)
    p = BY_ID.get(pid)
    return {"api_key": api_key(pid)} if p and p.own_env and key_set(pid) else {}


def outside_key_vars() -> frozenset[str]:
    """The key variables, shared and own, of the outside providers the pack loop runs sessions on (OpenRouter too): a
    Claude session never needs them, so it never gets them (``pack_loop.session_env``). Anthropic's and the cloud
    platforms' stay: Claude Code may bill through them."""
    return frozenset(v for p in PACK_LOOP if p.id != "anthropic" for v in (p.key_env, p.own_env) if v)


def key_set(provider: str) -> bool:
    return bool(key_source(provider))


def free_tier(provider: str) -> bool:
    raw = os.getenv("AI_AUDIT_FREE_TIER_PROVIDERS", "")
    return str(provider or "").strip().lower() in {s.strip().lower() for s in raw.split(",") if s.strip()}


def is_free_variant(model: str) -> bool:
    """Whether *model* carries a router's ``:free`` variant tag (``openrouter/<maker>/<model>:free``), or is the router
    that picks among them (``openrouter/openrouter/free``): its host may keep or train on what it is sent, so only
    :mod:`auditor.model_taste` (public repos, chat only) may run it."""
    name, *tags = model_name_of(model).lower().split(":")
    return name == "free" or "free" in tags


_warned: set[str] = set()


def api_key(provider: str) -> str:
    """*provider*'s key: the auditor's own, else the suite's shared one (warned once a process), else ""."""
    source = key_source(provider)
    if not source:
        return ""
    p = BY_ID[provider]
    if source == "shared" and p.own_env and provider not in _warned:
        _warned.add(provider)
        logger.warning("%s: using the suite's shared %s; set %s so this console and the spend ledger see the "
                       "auditor's calls alone", p.label, p.key_env, p.own_env)
    return os.getenv(key_var(provider), "").strip()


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
    """Whether *model* is hosted outside Anthropic and this host: an outside provider's, or behind a ``<prefix>/``
    this module doesn't know. Its pack-loop sessions run in :mod:`auditor.fix_loop` (:func:`runs_in_fix_loop`) and need
    the repo's opt-in. Hosting decides, not the maker: ``vertex_ai/claude-…`` is outside."""
    pid = provider_of(model)
    if pid:
        return pid not in ("anthropic", LOCAL, MANUAL)
    return "/" in model


def runs_in_fix_loop(model: str) -> bool:
    """Whether a pack-loop session on *model* runs in :mod:`auditor.fix_loop` and not Claude Code: an outside model's
    (:func:`is_outside`), or a local one's, which is not outside (it needs no opt-in, key or budget) but is no Claude
    Code model either."""
    return is_outside(model) or provider_of(model) == LOCAL


def is_outside_maker(model: str) -> bool:
    """Whether *model* was made by anyone but Anthropic (or runs on this host), whoever hosts it: the tool
    ``trailers.agent_for`` infers for an agent id named without the harness that ran it (an old run-log row), as every
    id was before the harness was passed. A maker this module doesn't know (``kimi-k3.1-pro``, with or without its host)
    is outside too. No model at all is not: such a row is from before any but Claude Code ran."""
    return bool(model) and model_vendor_of(model) not in ("anthropic", LOCAL, MANUAL)
