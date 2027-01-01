"""llm_client: array extraction, secret redaction, prompt-block breakpoints, null content."""
from __future__ import annotations

import contextlib
import sys
from types import SimpleNamespace
from typing import Any

import pytest

import auditor.llm_client as lc
from auditor.config import ModelProviderConfig
from auditor.contracts import CodeUnit


def _unit(text: str) -> CodeUnit:
    return CodeUnit(id="u", repo="r", file_path="r/a.py", symbol="f", kind="function",
                    language="python", start_line=10, end_line=12, raw_text=text)


@pytest.mark.parametrize("raw,expected", [
    ('{"findings": [{"title": "x"}]}', [{"title": "x"}]),
    ('[{"title": "x"}]', [{"title": "x"}]),
    ('{"note": "nothing"}', None),
    ("42", None),
])
def test_extract_json_array_only_returns_arrays(raw: str, expected: Any) -> None:
    assert lc._extract_json_array(raw) == expected


def test_wrapped_findings_are_parsed_not_dropped() -> None:
    out = lc._parse_findings_json('{"findings": [{"title": "Bug", "severity": "high"}]}', _unit("x = 1\n"))
    assert out is not None and [f.title for f in out] == ["Bug"]


def test_hardcoded_secret_evidence_is_redacted() -> None:
    secret = "sk-live-1234567890abcdef"
    unit = _unit(f'def f():\n    API_KEY = "{secret}"\n    return API_KEY\n')
    found = [f for f in lc._heuristic_findings(unit) if f.title == "Potential hardcoded secret"]
    assert len(found) == 1
    assert secret not in found[0].evidence and found[0].evidence == 'API_KEY = "***"'
    assert found[0].line == 11


def test_secret_masking_never_keeps_a_value_captured_by_group_one(monkeypatch) -> None:
    """pack-ai-code-auditor-6e7dcb8749: masking kept text up to group 1's end, so a rule whose group 1 is the
    value itself (no `secret` group) copied the whole secret into the stored evidence."""
    import re

    secret = "AKIA" + "ABCDEFGHIJKLMNOP"  # split so secret scanners don't flag this fake fixture key
    monkeypatch.setattr(lc, "_HEURISTIC_RULES", [
        ("hardcoded_secret", "HIGH", "Potential hardcoded secret", re.compile(r"(AKIA[0-9A-Z]{16})"))])
    found = lc._heuristic_findings(_unit(f"def f():\n    return {secret}\n"))
    assert len(found) == 1 and secret not in found[0].evidence and "***" in found[0].evidence


def test_whitespace_segment_keeps_its_breakpoint_on_the_block_before() -> None:
    blocks = lc.prompt_blocks([("a", False), ("\n\n", True), ("b", False)])
    assert [b["text"] for b in blocks] == ["a\n\n", "b"]
    assert blocks[0].get("cache_control") == {"type": "ephemeral"} and "cache_control" not in blocks[1]


def test_all_whitespace_segments_give_no_blocks() -> None:
    assert lc.prompt_blocks([("\n", True), ("  ", False)]) == []


def test_null_openai_content_is_an_empty_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    c = lc.LLMClient(provider_config=ModelProviderConfig(provider="openai-compatible", model="m",
                                                         endpoint="http://x/v1/chat/completions"))
    resp = SimpleNamespace(raise_for_status=lambda: None,
                           json=lambda: {"choices": [{"message": {"role": "assistant", "content": None}}]})
    monkeypatch.setattr(lc.requests, "post", lambda *a, **k: resp)
    assert c._do_generate({}, {}) == ""


def test_null_ollama_response_is_an_empty_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    c = lc.LLMClient(provider_config=ModelProviderConfig(provider="ollama", model="m",
                                                         endpoint="http://x/api/generate"))
    resp = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"response": None, "done": True})
    monkeypatch.setattr(lc.requests, "post", lambda *a, **k: resp)
    assert c._do_generate({}, {}) == ""


def test_anthropic_sdk_uses_the_configured_key_and_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    # The key and endpoint health_check vouches for are the ones the SDK client is built with,
    # not ANTHROPIC_API_KEY and the SDK's default host. No real API call: the SDK is faked.
    built: dict[str, Any] = {}

    class FakeAnthropic:
        def __init__(self, **kw: Any) -> None:
            built.update(kw)
            usage = SimpleNamespace(input_tokens=1, output_tokens=1)
            msg = SimpleNamespace(usage=usage, stop_reason="end_turn",
                                  content=[SimpleNamespace(type="text", text="[]")])
            self.messages = SimpleNamespace(create=lambda **p: msg)

    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=FakeAnthropic))
    monkeypatch.setenv("GATEWAY_KEY", "k-test")
    ledger = SimpleNamespace(check=lambda *a: None, hold=lambda *a, **k: contextlib.nullcontext(), record_usage=lambda *a, **k: 0.0,
                             record_usage_or_refuse=lambda *a, **k: 0.0)
    monkeypatch.setattr(lc, "get_ledger", lambda: ledger)
    c = lc.LLMClient(provider_config=ModelProviderConfig(
        provider="anthropic", model="claude-x", endpoint="https://gateway.example/v1/messages",
        api_key_env="GATEWAY_KEY"))
    assert c._anthropic_generate("hi") == "[]"
    assert built["api_key"] == "k-test"
    assert built["base_url"] == "https://gateway.example"


@pytest.mark.parametrize(("endpoint", "expected"), [
    ("https://api.anthropic.com/v1/messages", "https://api.anthropic.com"),
    ("https://proxy.example/anthropic/v1/messages/", "https://proxy.example/anthropic"),
    ("https://proxy.example/anthropic", "https://proxy.example/anthropic"),
    ("", None),
])
def test_anthropic_base_url_drops_the_messages_path(endpoint: str, expected: str | None) -> None:
    assert lc._anthropic_base_url(endpoint) == expected
