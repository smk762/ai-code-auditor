"""A model reply cut off at its length limit is no review: the file stays unreviewed and nothing is cached, whatever
the part that arrived parses as."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import auditor.llm_client as lc
from auditor.config import ModelProviderConfig
from auditor.contracts import CodeUnit
from auditor.outside_models import GeminiBatches

CLEAN = "Checked it all: []"  # reads as a clean review, so only the stop reason tells
CUT = '[{"type": "bug", "severity": "HIGH", "title": "x", "description": "returns [] on error", "recommendation": "rai'
UNIT = CodeUnit(id="r:a.py:f", repo="r", file_path="/m/r/a.py", symbol="f", kind="function", language="python",
                start_line=1, end_line=2, raw_text="def f():\n    return 1\n")


@pytest.fixture(autouse=True)
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_AUDIT_LLM_CACHE", "1")
    monkeypatch.setenv("AI_AUDIT_LLM_CACHE_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path / "spend.db"))


def _message(text: str, stop: str) -> SimpleNamespace:
    return SimpleNamespace(model="claude-haiku-5-5", stop_reason=stop, content=[SimpleNamespace(type="text", text=text)],
                           usage=SimpleNamespace(input_tokens=10, output_tokens=5))


def _claude(text: str, stop: str) -> lc.LLMClient:
    c = lc.LLMClient(provider_config=ModelProviderConfig(provider="anthropic", model="claude-haiku-5-5", endpoint=""))
    c._anthropic = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: _message(text, stop)))
    return c


def _local(monkeypatch: pytest.MonkeyPatch, provider: str, body: dict[str, Any]) -> lc.LLMClient:
    resp = SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)
    monkeypatch.setattr(lc.requests, "post", lambda *a, **k: resp)
    return lc.LLMClient(provider_config=ModelProviderConfig(provider=provider, model="m",
                                                            endpoint="http://127.0.0.1:1/v1/chat/completions"))


def _reviewed(c: lc.LLMClient) -> bool:
    c.analyze_code(UNIT, "/m/r")
    assert c.cache is not None
    cached = c.cache.get(c.cache_key(UNIT)) is not None
    assert cached == (UNIT.file_path not in c.unreviewed_files)
    return cached


@pytest.mark.parametrize(("text", "stop", "reviewed"), [
    (CLEAN, "max_tokens", False),
    (CLEAN, "model_context_window_exceeded", False),
    (CUT, "max_tokens", False),
    (CLEAN, "end_turn", True),
])
def test_a_claude_reply_counts_only_when_it_reached_its_end(text: str, stop: str, reviewed: bool) -> None:
    assert _reviewed(_claude(text, stop)) is reviewed


@pytest.mark.parametrize(("why", "reviewed"), [("length", False), ("stop", True)])
def test_the_other_providers_too(monkeypatch: pytest.MonkeyPatch, why: str, reviewed: bool) -> None:
    chat = {"choices": [{"message": {"content": CLEAN}, "finish_reason": why}]}
    assert _reviewed(_local(monkeypatch, "openai-compatible", chat)) is reviewed


@pytest.mark.parametrize(("why", "text"), [("length", ""), ("stop", CLEAN)])
def test_a_local_model_out_of_room_gives_no_answer(monkeypatch: pytest.MonkeyPatch, why: str, text: str) -> None:
    c = _local(monkeypatch, "ollama", {"response": CLEAN, "done": True, "done_reason": why})
    assert c._do_generate({}, {}) == text


def test_a_cut_reply_already_in_the_cache_is_not_a_review() -> None:
    c = _claude("[]", "end_turn")
    assert c.cache is not None
    c.cache.put(c.cache_key(UNIT), "claude-haiku-5-5", CUT)
    c.cache_only = True
    c.analyze_code(UNIT, "/m/r")
    assert c.cache_hits == 0 and c.unreviewed_files == {UNIT.file_path}


def test_a_gemini_batch_says_why_each_reply_ended(monkeypatch: pytest.MonkeyPatch) -> None:
    reply = {"metadata": {"key": "k"}, "response": {
        "candidates": [{"content": {"parts": [{"text": CLEAN}]}, "finishReason": "MAX_TOKENS"}]}}
    batches = GeminiBatches.__new__(GeminiBatches)
    monkeypatch.setattr(batches, "_operation", lambda bid: {
        "response": {"inlinedResponses": {"inlinedResponses": [reply]}}}, raising=False)
    (got,) = batches.results("b")
    assert lc.cut_short(got.result.message.stop_reason)
