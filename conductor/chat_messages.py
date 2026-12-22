"""The tool loop on an outside model: the Anthropic ``messages.create`` call, answered by a chat-completions endpoint.

``conductor.hunter_loop`` speaks the Messages API (``tool_use`` and ``tool_result`` blocks). For a Grok or Gemini model
:class:`ChatMessages` translates each turn to the provider's OpenAI-compatible endpoint and the reply back, so the
loop, its budgets, its prompt and its parsing are the same for every model. The assistant's own message is kept as the
provider sent it, in a ``chat_message`` block, and sent back unchanged: Gemini refuses a turn whose tool calls lost
the signatures it put on them.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import requests

from auditor.outside_models import ENDPOINTS, _transient
from auditor.providers import api_key, billed_tokens, cached_tokens, key_var, provider_of
from auditor.retry import with_retries

_STOP = {"length": "max_tokens", "content_filter": "refusal"}


def _chat(messages: list[dict[str, Any]], system: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for m in messages:
        content = m["content"]
        if isinstance(content, str):
            out.append({"role": m["role"], "content": content})
            continue
        if m["role"] == "assistant":
            out.append(next(b["message"] for b in content if b["type"] == "chat_message"))
            continue
        out += [{"role": "tool", "tool_call_id": b["tool_use_id"], "content": b["content"]}
                for b in content if b["type"] == "tool_result"]
        if text := "\n\n".join(b["text"] for b in content if b["type"] == "text"):
            out.append({"role": "user", "content": text})
    return out


def _blocks(message: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"type": "chat_message", "message": message}]
    if text := message.get("content"):
        out.append({"type": "text", "text": str(text)})
    for call in message.get("tool_calls") or []:
        fn = call.get("function") or {}
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except ValueError:
            args = None  # the reader refuses it, and the model is told so
        out.append({"type": "tool_use", "id": call.get("id"), "name": fn.get("name"), "input": args or {}})
    return out


class ChatMessages:
    """A client for ``conductor.llm.tool_turn``: ``client.messages.create`` on *model*'s own endpoint."""

    def __init__(self, model: str, *, post: Callable[..., Any] | None = None) -> None:
        self.provider = provider_of(model)
        if self.provider not in ENDPOINTS:
            raise ValueError(f"no chat endpoint for {model}")
        self._post = post
        self.messages = self

    def create(self, *, model: str, max_tokens: int, system: str, messages: list[dict[str, Any]],
               tools: list[dict[str, Any]], tool_choice: dict[str, Any], output_config: dict[str, Any] | None = None,
               **_anthropic_only: Any) -> Any:
        if not (key := api_key(self.provider)):
            raise RuntimeError(f"{key_var(self.provider)} is not set")
        body: dict[str, Any] = {
            "model": model, "max_tokens": max_tokens, "messages": _chat(messages, system),
            "tools": [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                        "parameters": t["input_schema"]}} for t in tools],
            "tool_choice": tool_choice["type"]}
        if output_config:
            body["reasoning_effort"] = output_config["effort"]

        def call() -> dict[str, Any]:
            resp = (self._post or requests.post)(
                ENDPOINTS[self.provider], json=body, timeout=600,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
            resp.raise_for_status()
            data: dict[str, Any] = resp.json()
            return data

        data = with_retries(call, retries=3, base_delay_s=10.0, what=model,
                            retry_if=lambda exc: _transient(exc) and not isinstance(exc, requests.ReadTimeout))
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {"role": "assistant", "content": ""}
        content = _blocks(message)
        uses = any(b["type"] == "tool_use" for b in content)
        usage = data.get("usage") or {}
        prompt, output = billed_tokens(usage)
        cached = cached_tokens(usage)
        return SimpleNamespace(
            content=content, stop_details=None,
            stop_reason="tool_use" if uses else _STOP.get(str(choice.get("finish_reason")), "end_turn"),
            usage={"input_tokens": prompt - cached, "cache_read_input_tokens": cached, "output_tokens": output})
