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

from auditor.outside_models import has_chat, post_chat
from auditor.providers import billed_tokens, cached_tokens

_STOP = {"length": "max_tokens", "content_filter": "refusal"}


def _chat(messages: list[dict[str, Any]], system: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for m in messages:
        content = m["content"]
        if isinstance(content, str):
            out.append({"role": m["role"], "content": content})
            continue
        if m["role"] == "assistant":
            if not isinstance(content, list) or any(not isinstance(b, dict) for b in content):
                raise ValueError("assistant content must be a list of block dicts")
            if (raw := next((b for b in content if b.get("type") == "chat_message"), None)) is not None:
                msg = raw.get("message")
                if not isinstance(msg, dict):
                    raise ValueError("assistant chat_message block must hold a message dict")
                out.append(msg)
                continue
            text = "\n\n".join(b["text"] for b in content if b.get("type") == "text")
            calls = [{"id": b.get("id"), "type": "function",
                      "function": {"name": b.get("name"), "arguments": json.dumps(b.get("input") or {})}}
                     for b in content if b.get("type") == "tool_use"]
            if text or calls:
                fallback: dict[str, Any] = {"role": "assistant", "content": text or None}
                if calls:
                    fallback["tool_calls"] = calls
                out.append(fallback)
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
        # some providers (Ollama) already parsed arguments into a dict; json.loads only accepts text
        raw = fn.get("arguments")
        try:
            args = raw if isinstance(raw, dict) else json.loads(raw or "{}")
            if not isinstance(args, dict):
                args = None
        except (TypeError, ValueError):
            args = None  # the reader refuses it, and the model is told so
        out.append({"type": "tool_use", "id": call.get("id"), "name": fn.get("name"), "input": args})
    return out


def _tool_choice(tool_choice: dict[str, Any]) -> str | dict[str, Any]:
    """Translate an Anthropic ``tool_choice`` dict to the OpenAI chat-completions wire format."""
    kind = tool_choice.get("type")
    if kind in ("auto", "none"):
        return kind
    if kind == "any":
        return "required"
    if kind == "tool":
        name = tool_choice.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("tool_choice of type 'tool' requires a non-empty 'name'")
        return {"type": "function", "function": {"name": name}}
    raise ValueError(f"unsupported tool_choice type: {kind!r}")


class ChatMessages:
    """A client for ``conductor.llm.tool_turn``: ``client.messages.create`` on *model*'s own endpoint."""

    def __init__(self, model: str, *, post: Callable[..., Any] | None = None) -> None:
        if not has_chat(model):
            raise ValueError(f"no chat endpoint for {model}")
        self._post = post
        self.messages = self

    def create(self, *, model: str, max_tokens: int, system: str, messages: list[dict[str, Any]],
               tools: list[dict[str, Any]], tool_choice: dict[str, Any], output_config: dict[str, Any] | None = None,
               **_anthropic_only: Any) -> Any:
        body: dict[str, Any] = {
            "model": model, "max_tokens": max_tokens, "messages": _chat(messages, system),
            "tools": [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                        "parameters": t["input_schema"]}} for t in tools],
            "tool_choice": _tool_choice(tool_choice)}
        if effort := (output_config or {}).get("effort"):
            body["reasoning_effort"] = effort

        data = post_chat(model, body, post=self._post)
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
