"""LiteLLM multi-provider client for conductor / workers.

The main model is refused when it is neither Anthropic nor local and the call's repo hasn't opted in
(``auditor/model_scope.py``); a fallback is Anthropic or local only (``fallbacks_allowed``).
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
import yaml

from auditor import model_outage, model_scope, secret_screen
from auditor.providers import LOCAL, key_for_env, litellm_key, provider_of
from auditor.spend_ledger import LOCAL_PROVIDERS, BudgetExceeded, cost_usd, get_ledger
from conductor.chat_messages import ChatMessages

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ConductorModels:
    conductor: str
    workers: str
    pr_review: str
    fallbacks: list[str]


def load_conductor_models(path: str | Path = "config/generator.yaml") -> ConductorModels:
    raw: dict[str, Any] = {}
    p = Path(path)
    if p.exists():
        with p.open("r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
    fallbacks = raw.get("fallbacks") or []
    if isinstance(fallbacks, str):  # one model written without the list: a str would iterate by character
        fallbacks = [fallbacks]
    if not isinstance(fallbacks, list):
        raise ValueError(f"{p}: fallbacks must be a list of model ids, not {type(fallbacks).__name__}")
    return ConductorModels(
        conductor=str(
            os.getenv("AI_AUDIT_CONDUCTOR_MODEL")
            or (raw.get("conductor") or {}).get("model")
            or "anthropic/claude-opus-4-5"
        ),
        workers=str(
            os.getenv("AI_AUDIT_WORKER_MODEL")
            or (raw.get("workers") or {}).get("model")
            or "anthropic/claude-opus-4-5"
        ),
        pr_review=str(
            os.getenv("AI_AUDIT_PR_REVIEW_MODEL")
            or (raw.get("pr_review") or {}).get("model")
            or "anthropic/claude-opus-4-5"
        ),
        fallbacks=[str(x) for x in fallbacks],
    )


def completion(
    messages: list[dict[str, str]],
    *,
    model: str | None = None,
    temperature: float | None = 0.1,
    max_tokens: int = 4096,
    effort: str | None = None,
    use_fallbacks: bool = True,
    lane: str = "conductor",
    note: str = "",
    repo: str | None = None,
) -> str:
    """Chat completion via LiteLLM when installed; otherwise Anthropic/OpenAI HTTP.

    temperature=None omits the parameter (required for Claude 5.x, which rejects
    sampling params). effort sets Anthropic output_config.effort (low|medium|high|xhigh|max).
    lane is the spend-ledger budget lane; every call but a local model's raises BudgetExceeded once it is spent.
    note labels the ledger row (e.g. mission:task id, repo) for the usage dashboard.
    repo is whose code the messages carry: a model that is neither Anthropic nor local raises
    OutsideModelRefused unless that repo opted in, or, with no repo, unless every repo did (auditor/model_scope.py).
    """
    models = load_conductor_models()
    chosen = model or models.conductor
    model_scope.check(repo, chosen)
    # committed credentials in the repo text are replaced in the request (auditor/secret_screen.py)
    messages = secret_screen.screen_request(messages, where=note or lane)
    is_anthropic = _is_anthropic(chosen)
    requested_temperature = temperature
    if is_anthropic:
        # Current Claude models reject sampling params with a 400 ("`temperature` is
        # deprecated for this model"), so never send it on the Anthropic path.
        temperature = None
    elif _is_openai_reasoning(chosen):
        temperature = None  # OpenAI reasoning models reject a non-default temperature
    if _is_metered(chosen):
        get_ledger().check(lane, chosen)
    extra: dict[str, Any] = {}
    if temperature is not None:
        extra["temperature"] = temperature
    if effort and is_anthropic:  # bare ``claude-*`` ids too, which LiteLLM routes to Anthropic
        extra["output_config"] = {"effort": effort}
    elif effort and _is_openai_reasoning(chosen):
        extra["reasoning_effort"] = _openai_effort(effort)
    elif effort and not is_anthropic:
        logger.warning("effort=%s ignored: %s takes no reasoning effort", effort, chosen)
    try:
        import litellm
    except ImportError:
        logger.debug("litellm not installed; using requests fallback for %s", chosen)
        return _requests_completion(
            chosen, messages, temperature=temperature, max_tokens=max_tokens, effort=effort, lane=lane,
            note=note,
        )
    try:
        resp = litellm.completion(
            model=chosen,
            messages=messages,
            max_tokens=max_tokens,
            **extra,
            **litellm_key(chosen),  # the auditor's own key, else LiteLLM reads the suite's shared one itself
        )
    except Exception as exc:
        # Only a failed model call reaches the fallbacks: once a call has succeeded (and
        # been billed), nothing after it may re-issue the request to another model.
        if not use_fallbacks:
            raise
        budget_exc: BudgetExceeded | None = None
        for fb in fallbacks_allowed(models.fallbacks):
            fb_anthropic = _is_anthropic(fb)
            # Same rules as the primary path: Claude rejects sampling params, and
            # every cloud call is budget-checked and every call recorded in the ledger (#172).
            fb_temperature = None if fb_anthropic or _is_openai_reasoning(fb) else requested_temperature
            if _is_metered(fb):
                try:
                    get_ledger().check(lane, fb)
                except BudgetExceeded as be:
                    # Only this fallback is blocked: a later local one still runs.
                    logger.warning("fallback %s skipped: %s", fb, be)
                    budget_exc = budget_exc or be
                    continue
            try:
                resp = litellm.completion(
                    model=fb,
                    messages=messages,
                    max_tokens=max_tokens,
                    **({"temperature": fb_temperature} if fb_temperature is not None else {}),
                    **litellm_key(fb),
                )
            except Exception as fb_exc:  # noqa: BLE001 — try the next fallback; the primary's error is raised last
                logger.warning("fallback model %s failed too: %s", fb, fb_exc)
                continue
            _record_litellm_usage(lane, fb, resp, note)
            logger.warning("primary model %s failed (%s); used fallback %s", chosen, exc, fb)
            return str(resp.choices[0].message.content or "")
        if budget_exc is not None:
            # A spent lane stays visible as BudgetExceeded; the primary's failure is its cause.
            raise budget_exc from exc
        raise
    _record_litellm_usage(lane, chosen, resp, note)
    return str(resp.choices[0].message.content or "")


def fallbacks_allowed(fallbacks: list[str]) -> list[str]:
    """The fallbacks a failed call may try: Anthropic and local models only.

    The conductor sends repo code, private repos included, and nothing here knows which repo a call
    is about. A main model is chosen on purpose; a fallback runs when nobody is watching, so it must
    never be the first time code reaches another provider. Hosted by them, not only made by them: a Claude model
    behind ``vertex_ai/`` or ``bedrock/`` is refused (``providers.provider_of``), and so is an unrecognised name.
    """
    kept = [fb for fb in fallbacks if provider_of(fb) in ("anthropic", LOCAL)]
    for fb in fallbacks:
        if fb not in kept:
            logger.warning("fallback %s skipped: only Anthropic or local models may be fallbacks", fb)
    return kept


def _is_anthropic(model: str) -> bool:
    return model.startswith("anthropic/") or model.startswith("claude")


def _is_metered(model: str) -> bool:
    """Whether a call costs money, so the lane budget applies: anything but a local model."""
    return not model.startswith(LOCAL_PROVIDERS)


def _is_openai_reasoning(model: str) -> bool:
    """OpenAI reasoning models (o1/o3/o4, gpt-5): they take ``max_completion_tokens`` and
    ``reasoning_effort``, and reject ``max_tokens`` and a non-default ``temperature``."""
    if not (model.startswith("openai/") or model.startswith("gpt") or model[:2] in ("o1", "o3", "o4")):
        return False
    name = model.split("/", 1)[-1].lower()
    return name.startswith(("o1", "o3", "o4", "gpt-5"))


def _openai_effort(effort: str) -> str:
    """Anthropic effort levels (low..max) mapped onto OpenAI's reasoning_effort (low|medium|high)."""
    e = (effort or "").strip().lower()
    return e if e in ("minimal", "low", "medium", "high") else "high"


def _record_litellm_usage(lane: str, model: str, resp: Any, note: str = "") -> None:
    try:
        u = getattr(resp, "usage", None)
        get_ledger().record(
            lane, model,
            int(getattr(u, "prompt_tokens", 0) or 0),
            int(getattr(u, "completion_tokens", 0) or 0),
            note=note,
        )
    except Exception:
        logger.exception("spend ledger record failed")


def _requests_completion(
    model: str,
    messages: list[dict[str, str]],
    *,
    temperature: float | None,
    max_tokens: int,
    effort: str | None = None,
    lane: str = "conductor",
    note: str = "",
) -> str:
    if model.startswith("anthropic/") or model.startswith("claude"):
        key = os.getenv("ANTHROPIC_API_KEY", "")
        if not key:
            raise RuntimeError("ANTHROPIC_API_KEY required")
        name = model.split("/", 1)[-1]
        body: dict[str, Any] = {
            "model": name,
            "max_tokens": max_tokens,
            "messages": [m for m in messages if m.get("role") != "system"],
        }
        system = next((m["content"] for m in messages if m.get("role") == "system"), "")
        if system:
            body["system"] = system
        if temperature is not None:
            body["temperature"] = temperature
        if effort:
            body["output_config"] = {"effort": effort}
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json=body,
            timeout=180,
        )
        if not resp.ok:
            # Surface the API's error message (e.g. unknown model, rejected param).
            raise RuntimeError(f"Anthropic API {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        get_ledger().record_usage_or_refuse(lane, name, data.get("usage") or {}, note=note)
        if data.get("stop_reason") == "refusal":
            raise RuntimeError(f"Anthropic refusal: {data.get('stop_details')}")
        parts = data.get("content") or []
        return "".join(
            p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text"
        )

    # OpenAI-compatible (openai/, xai/, etc.)
    if model.startswith("openai/") or model.startswith("gpt"):
        key = key_for_env("OPENAI_API_KEY")
        base = "https://api.openai.com/v1/chat/completions"
        name = model.split("/", 1)[-1] if "/" in model else model
    elif model.startswith("xai/") or model.startswith("grok"):
        key = key_for_env("XAI_API_KEY")
        base = "https://api.x.ai/v1/chat/completions"
        name = model.split("/", 1)[-1]
    else:
        raise RuntimeError(f"unsupported model without litellm: {model}")

    if not key:
        raise RuntimeError("API key missing for provider")
    is_openai = base.startswith("https://api.openai.com/")
    reasoning = is_openai and _is_openai_reasoning(model)
    body = {
        "model": name,
        "messages": messages,
        # OpenAI deprecated max_tokens, and its reasoning models reject it with a 400.
        ("max_completion_tokens" if is_openai else "max_tokens"): max_tokens,
    }
    if temperature is not None and not reasoning:
        body["temperature"] = temperature
    if effort and reasoning:
        body["reasoning_effort"] = _openai_effort(effort)
    elif effort:
        logger.warning("effort=%s ignored: %s takes no reasoning effort", effort, model)
    resp = requests.post(
        base,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json=body,
        timeout=120,
    )
    try:
        resp.raise_for_status()
    except requests.HTTPError as exc:
        # Surface the API's error message (e.g. unknown model, rejected param).
        raise RuntimeError(f"{model} API {resp.status_code}: {resp.text[:300]}") from exc
    data = resp.json()
    usage = data.get("usage") or {}
    # OpenAI-style usage names; the ledger reads Anthropic names.
    get_ledger().record_usage_or_refuse(
        lane, name,
        {"input_tokens": usage.get("prompt_tokens", 0), "output_tokens": usage.get("completion_tokens", 0)},
        note=note,
    )
    return str(data["choices"][0]["message"]["content"] or "")


def anthropic_client() -> Any:
    """The Anthropic SDK client the tool loop calls through (#210); tests pass a fake instead."""
    import anthropic

    return anthropic.Anthropic()


class TurnTimedOut(requests.ReadTimeout):
    """An outside model's turn that was sent and got no answer in time. *usd* is what it was charged in the ledger, for
    the caller's own figure."""

    def __init__(self, message: str, usd: float) -> None:
        super().__init__(message)
        self.usd = usd

    def __reduce__(self) -> tuple[Any, tuple[Any, ...]]:
        return (self.__class__, (self.args[0] if self.args else "", self.usd))


def tool_turn(
    client: Any,
    *,
    model: str,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    max_tokens: int = 16000,
    effort: str | None = None,
    tool_choice: dict[str, Any] | None = None,
    lane: str,
    note: str = "",
    first: bool = False,
) -> tuple[Any, float]:
    """One Messages API turn of a tool-use loop: checked against *lane*'s budget before, recorded in the ledger
    after (refusals included: they are billed). Returns (response, cost in USD).

    The loop speaks the Messages API's tool_use / tool_result; an outside model's *client* is a
    ``conductor.chat_messages.ChatMessages``, which translates them. ``tool_choice`` is ``auto``
    unless given: forced ``any``/``tool`` is a 400 on current models, ``none`` is how a loop asks for its final
    answer. Thinking is left at the model's default (it can't be disabled on Claude 5.5); effort goes in
    ``output_config``. The prompt is auto-cached, so each turn re-reads the conversation at the cache rate.

    *first*: another model may get the task if this turn isn't answered, so a Claude model's is sent again only while
    it was certainly not taken (``model_outage.send_safely``).
    """
    outside = not _is_anthropic(model)
    if outside and not isinstance(client, ChatMessages):
        raise ValueError(f"the tool loop runs {model} through conductor.chat_messages only")
    name = model.split("/", 1)[-1]
    ledger = get_ledger()
    ledger.check(lane, name)
    kwargs: dict[str, Any] = {
        "model": name,
        "max_tokens": max_tokens,
        "system": secret_screen.screen_request(system, where=note or lane),
        "messages": secret_screen.screen_request(messages, where=note or lane),
        "tools": tools,
        "tool_choice": tool_choice or {"type": "auto"},
        "cache_control": {"type": "ephemeral"},
    }
    if effort:
        kwargs["output_config"] = {"effort": effort}
    chars = len(json.dumps([kwargs["system"], kwargs["messages"], tools], default=str))
    guess = int(chars / 3.5)
    with ledger.hold(lane, cost_usd(name, guess, max_tokens), model=name):
        if outside:
            try:
                resp = client.messages.create(**kwargs)
            except requests.ReadTimeout as exc:  # sent, so it may be billed: charged as held
                usd = ledger.record_usage_or_refuse(lane, name, {"input_tokens": guess, "output_tokens": max_tokens},
                                                    note=f"{note} (timed out, estimate)")
                raise TurnTimedOut(str(exc), usd) from exc
            usage = getattr(resp, "usage", None)
            if not usage:
                usage = {"input_tokens": guess, "output_tokens": max_tokens}
            return resp, ledger.record_usage_or_refuse(lane, name, usage, note=note)
        try:
            if first:
                once = client.with_options(max_retries=0)
                resp = model_outage.send_safely(lambda: once.messages.create(**kwargs), f"{name}'s first turn")
            else:
                resp = client.messages.create(**kwargs)
        except Exception as exc:
            if model_outage.unclear(exc):  # sent and possibly billed (timeout, dropped stream, 5xx): charge as held
                ledger.record_usage_or_refuse(lane, name, {"input_tokens": guess, "output_tokens": max_tokens},
                                              note=f"{note} (failed after send, estimate)".strip())
            raise
        usage = getattr(resp, "usage", None)
        if not usage:
            usage = {"input_tokens": guess, "output_tokens": max_tokens}
        return resp, ledger.record_usage_or_refuse(lane, name, usage, note=note)
