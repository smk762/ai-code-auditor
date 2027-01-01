"""The scan's outside calls (#501, a CLAUDE.md known gap until now): an OpenAI or xAI call through LLMClient lands one
ledger row in the client's lane, under its provider, with the reply's tokens and cost; a provider over its cap is
refused before the HTTP request; a replayed reply id is charged once. No real HTTP: requests.post is mocked."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import auditor.config as config_mod
import auditor.llm_client as lc
from auditor.config import ModelProviderConfig
from auditor.llm_client import LLMClient
from auditor.providers import provider_of
from auditor.spend_ledger import cost_usd, get_ledger

REPO = "argus-open"


class _Resp:
    def __init__(self, body: dict[str, Any]):
        self._body = body

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._body


@pytest.fixture(autouse=True)
def opted_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "ecosystem.yaml"
    p.write_text(f"repos:\n  - name: {REPO}\n    path: {tmp_path / 'r'}\n    allow_outside_models: true\n",
                 encoding="utf-8")
    monkeypatch.setattr(config_mod, "config_path", lambda name, *a, **kw: p)
    monkeypatch.delenv("AI_AUDIT_FREE_TIER_PROVIDERS", raising=False)
    monkeypatch.delenv("AI_AUDIT_SPEND_LANE", raising=False)


def _posts(monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    def post(url: str, json: dict[str, Any], headers: dict[str, str], timeout: float) -> _Resp:
        sent.append(json)
        return _Resp(body)

    monkeypatch.setattr(lc.requests, "post", post)
    return sent


def _client(provider: str, model: str, endpoint: str, lane: str = "audit") -> LLMClient:
    return LLMClient(provider_config=ModelProviderConfig(provider=provider, model=model, endpoint=endpoint), lane=lane)


def _reply(rid: str = "chatcmpl-1", tin: int = 1200, tout: int = 300, total: int | None = None) -> dict[str, Any]:
    usage = {"prompt_tokens": tin, "completion_tokens": tout}
    if total is not None:
        usage["total_tokens"] = total
    return {"id": rid, "choices": [{"message": {"content": "[]"}}], "usage": usage}


@pytest.mark.parametrize(("provider", "model", "endpoint", "stored", "pid"), [
    ("xai", "grok-4.3", "https://api.x.ai/v1/chat/completions", "grok-4.3", "xai"),
    ("openai", "gpt-5", "https://api.openai.com/v1/chat/completions", "gpt-5", "openai"),
    # a name no prefix maps keeps its provider, so it counts toward xAI's cap and not the Anthropic total
    ("xai", "beta-model", "https://api.x.ai/v1/chat/completions", "xai/beta-model", "xai"),
])
def test_an_outside_scan_call_lands_one_ledger_row_with_its_provider_tokens_and_cost(
    monkeypatch: pytest.MonkeyPatch, set_limits, provider: str, model: str, endpoint: str, stored: str, pid: str,
) -> None:
    set_limits({"spend.providers.xai_usd": 30, "spend.providers.openai_usd": 10})
    sent = _posts(monkeypatch, _reply(tin=1200, tout=300, total=1700))  # 200 reasoning tokens bill as output
    c = _client(provider, model, endpoint, lane="hunter_loop")
    c._note = REPO
    assert c.generate("review this", repo=REPO) == "[]"
    assert len(sent) == 1
    rows = get_ledger().rows_since(0)
    assert [(r[1], r[2], r[3], r[4], r[5]) for r in rows] == [("hunter_loop", stored, REPO, 1200, 500)]
    assert provider_of(rows[0][2]) == pid
    assert rows[0][7] == pytest.approx(cost_usd(c.ledger_model, 1200, 500)) and rows[0][7] > 0
    assert get_ledger().spent_by_provider()[pid] == pytest.approx(rows[0][7])
    assert get_ledger().spent_toward_total() == 0.0


def test_a_provider_over_its_cap_is_refused_before_the_request(monkeypatch: pytest.MonkeyPatch, set_limits) -> None:
    set_limits({"spend.providers.xai_usd": 1.0})
    get_ledger().record("audit", "grok-4.3", 1_000_000, 0)  # $1.25: xAI's cap is spent
    sent = _posts(monkeypatch, _reply())
    c = _client("xai", "grok-4.3", "https://api.x.ai/v1/chat/completions")
    assert c.generate("review this", repo=REPO) == ""
    assert sent == []
    assert len(get_ledger().rows_since(0)) == 1
    assert c.breaker.consecutive == 0  # a refused budget isn't a backend failure


def test_a_spent_anthropic_total_does_not_stop_an_outside_provider(monkeypatch: pytest.MonkeyPatch,
                                                                   set_limits) -> None:
    set_limits({"spend.total_usd": 1.0, "spend.providers.xai_usd": 30})
    get_ledger().record("audit", "claude-opus-5-5", 1_000_000, 0)  # $4 > the $1 total
    sent = _posts(monkeypatch, _reply())
    assert _client("xai", "grok-4.3", "https://api.x.ai/v1/chat/completions").generate("x", repo=REPO) == "[]"
    assert len(sent) == 1


def test_a_replayed_reply_id_is_charged_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _posts(monkeypatch, _reply(rid="chatcmpl-same"))
    c = _client("xai", "grok-4.3", "https://api.x.ai/v1/chat/completions")
    c.generate("one", repo=REPO)
    c.generate("two", repo=REPO)
    assert len(get_ledger().rows_since(0)) == 1


def test_a_reply_without_an_id_is_still_recorded_every_time(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _reply()
    del body["id"]
    _posts(monkeypatch, body)
    c = _client("openai", "gpt-5", "https://api.openai.com/v1/chat/completions")
    c.generate("one", repo=REPO)
    c.generate("two", repo=REPO)
    assert len(get_ledger().rows_since(0)) == 2


def test_a_local_openai_compatible_server_is_not_metered(monkeypatch: pytest.MonkeyPatch, set_limits) -> None:
    set_limits({"spend.total_usd": 0})  # would refuse any metered call
    sent = _posts(monkeypatch, _reply())
    c = _client("openai-compatible", "qwen-coder", "http://127.0.0.1:8000/v1/chat/completions")
    assert c.generate("x", repo=REPO) == "[]"
    assert len(sent) == 1 and get_ledger().rows_since(0) == []


def test_a_free_tier_provider_is_recorded_at_zero_and_not_capped(monkeypatch: pytest.MonkeyPatch,
                                                                 set_limits) -> None:
    set_limits({"spend.providers.xai_usd": 0})
    monkeypatch.setenv("AI_AUDIT_FREE_TIER_PROVIDERS", "xai")
    sent = _posts(monkeypatch, _reply())
    assert _client("xai", "grok-4.3", "https://api.x.ai/v1/chat/completions").generate("x", repo=REPO) == "[]"
    assert len(sent) == 1
    [row] = get_ledger().rows_since(0)
    assert (row[4], row[5], row[7]) == (1200, 300, 0.0)


def test_an_outside_scan_call_that_cannot_be_recorded_stops_the_next(monkeypatch: pytest.MonkeyPatch) -> None:
    def record(*_: object, **__: object) -> float:
        raise OSError("disk full")

    monkeypatch.setattr(type(get_ledger()), "record", record)
    sent = _posts(monkeypatch, _reply())
    c = _client("xai", "grok-4.3", "https://api.x.ai/v1/chat/completions")
    assert c.generate("one", repo=REPO) == "[]"
    assert c.generate("two", repo=REPO) == ""
    assert len(sent) == 1


@pytest.mark.parametrize("cap, sent", [(5.0, 1), (0.01, 0)])
def test_an_anthropic_scan_call_holds_its_worst_case_while_it_runs(
    monkeypatch: pytest.MonkeyPatch, set_limits, cap: float, sent: int,
) -> None:
    """Two processes could each pass the check and then both spend the last of the cap."""
    set_limits({"spend.total_usd": cap})
    held: list[float] = []

    def create(**params: Any) -> Any:
        held.append(get_ledger().reserved("audit"))
        return SimpleNamespace(usage=SimpleNamespace(input_tokens=10, output_tokens=5), stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text="[]")])

    c = _client("anthropic", "claude-opus-5-5", "")
    monkeypatch.setattr(c, "anthropic_client", lambda: SimpleNamespace(messages=SimpleNamespace(create=create)))
    if sent:
        assert c.generate("review this") == "[]"
        assert held[0] >= cost_usd("claude-opus-5-5", 0, 8192)
        assert get_ledger().reserved("audit") == 0  # freed once the real cost is in
        assert 0 < get_ledger().spent("audit") < held[0]
    else:
        assert c.generate("review this") == "" and not held  # refused before anything is sent, as at the cap
