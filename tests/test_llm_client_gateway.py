"""Gateway helpers in auditor/llm_client.py and the callers moved onto them (#760)."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from auditor import llm_client as lc
from auditor.spend_ledger import BudgetExceeded, SpendLedger, cost_usd
from tests.test_repo_readiness_packs import _load as load_repo_readiness


def _fake_stream_client(sent: list[dict[str, Any]], text: str = "{}") -> Any:
    class _Stream:
        def __init__(self, **kw: Any) -> None:
            sent.append(kw)

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *a: object) -> bool:
            return False

        def get_final_message(self) -> Any:
            usage = SimpleNamespace(
                input_tokens=100, output_tokens=50,
                cache_read_input_tokens=0, cache_creation_input_tokens=0,
            )
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text=text)],
                stop_reason="end_turn",
                usage=usage,
            )

    return SimpleNamespace(messages=SimpleNamespace(stream=_Stream))


def test_probe_anthropic_model_ok_and_error(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    class _OkClient:
        def __init__(self, **kw: Any) -> None:
            calls.append(kw)
            self.messages = SimpleNamespace(count_tokens=lambda **p: calls.append(p))

    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=_OkClient))
    assert lc.probe_anthropic_model("claude-opus-5-5", timeout=7.0) == ""
    assert calls[0] == {"max_retries": 1, "timeout": 7.0}
    assert calls[1]["model"] == "claude-opus-5-5"

    class _FailClient:
        def __init__(self, **kw: Any) -> None:
            self.messages = SimpleNamespace(count_tokens=lambda **p: (_ for _ in ()).throw(RuntimeError("bad key")))

    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=_FailClient))
    err = lc.probe_anthropic_model("claude-opus-5-5")
    assert err == "RuntimeError: bad key"


def test_anthropic_stream_checks_cap_before_sending_and_records_usage(
    tmp_path: Path, set_limits,
) -> None:
    ledger = SpendLedger(tmp_path / "spend.db")
    set_limits({"spend": {"lanes": {"wiki_usd": 0}}})
    sent: list[dict[str, Any]] = []
    client = _fake_stream_client(sent)

    with pytest.raises(BudgetExceeded):
        lc.anthropic_stream(
            "wiki", "claude-sonnet-5-5", note="test", client=client, ledger=ledger,
            max_tokens=100, messages=[{"role": "user", "content": "hi"}],
        )
    assert sent == []

    set_limits({"spend": {"lanes": {"wiki_usd": 10}}})
    msg, usd = lc.anthropic_stream(
        "wiki", "claude-sonnet-5-5", note="test", client=client, ledger=ledger,
        max_tokens=100, messages=[{"role": "user", "content": "hi"}],
    )
    assert len(sent) == 1
    assert msg.stop_reason == "end_turn"
    assert usd > 0
    assert ledger.spent("wiki") == pytest.approx(usd)


@pytest.mark.parametrize("arrived", [True, False])
def test_a_stream_that_fails_part_way_is_still_charged(tmp_path: Path, set_limits, arrived: bool) -> None:
    set_limits({"spend": {"lanes": {"wiki_usd": 10}}})
    ledger = SpendLedger(tmp_path / "spend.db")
    usage = SimpleNamespace(input_tokens=1_000_000, output_tokens=1, cache_read_input_tokens=0,
                            cache_creation_input_tokens=0)

    class _Cut:
        def __init__(self, **kw: Any) -> None:
            pass

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *a: object) -> bool:
            return False

        @property
        def current_message_snapshot(self) -> Any:
            assert arrived  # as the SDK does before the first event
            return SimpleNamespace(usage=usage)

        def get_final_message(self) -> Any:
            raise ConnectionError("dropped")

    with pytest.raises(ConnectionError, match="dropped"):
        lc.anthropic_stream("wiki", "claude-sonnet-5-5", client=SimpleNamespace(messages=SimpleNamespace(stream=_Cut)),
                            ledger=ledger, max_tokens=100, messages=[{"role": "user", "content": "hi"}])
    want = cost_usd("claude-sonnet-5-5", 1_000_000, 1) if arrived else 0
    assert ledger.spent("wiki") == pytest.approx(want)


def test_repo_readiness_llm_review_respects_wiki_lane_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, set_limits,
) -> None:
    rr = load_repo_readiness(monkeypatch)
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    set_limits({"spend": {"lanes": {"wiki_usd": 0}}})
    sent: list[dict[str, Any]] = []
    client = _fake_stream_client(sent)
    pre = {k: [] for k in ("undocumented_env", "undocumented_routes", "undocumented_entry_points",
                           "undocumented_subcommands")}

    with pytest.raises(BudgetExceeded):
        rr.llm_review(client, tmp_path, pre)
    assert sent == []


def test_wiki_eval_call_respects_wiki_lane_cap(we, set_limits) -> None:
    set_limits({"spend": {"lanes": {"wiki_usd": 0}}})
    sent: list[dict[str, Any]] = []
    client = _fake_stream_client(sent, text="ok")

    with pytest.raises(BudgetExceeded):
        we.call(client, "claude-haiku-5-5", "low", content="hi", max_tokens=100)
    assert sent == []


def test_anthropic_create_checks_cap_and_records_usage(tmp_path: Path, set_limits) -> None:
    ledger = SpendLedger(tmp_path / "spend.db")
    set_limits({"spend": {"lanes": {"prose_rules_usd": 0}}})
    sent: list[dict[str, Any]] = []
    usage = SimpleNamespace(input_tokens=100, output_tokens=50,
                            cache_read_input_tokens=0, cache_creation_input_tokens=0)

    def _create(**kw: Any) -> Any:
        sent.append(kw)
        return SimpleNamespace(
            model="claude-haiku-5-5",
            content=[SimpleNamespace(type="text", text="ok")],
            stop_reason="end_turn",
            usage=usage,
        )

    client = SimpleNamespace(messages=SimpleNamespace(create=_create))

    with pytest.raises(BudgetExceeded):
        lc.anthropic_create(
            "prose_rules", "claude-haiku-5-5", note="test", client=client, ledger=ledger,
            max_tokens=100, messages=[{"role": "user", "content": "hi"}],
        )
    assert sent == []

    set_limits({"spend": {"lanes": {"prose_rules_usd": 5}}})
    msg, usd = lc.anthropic_create(
        "prose_rules", "claude-haiku-5-5", note="test", client=client, ledger=ledger,
        max_tokens=100, messages=[{"role": "user", "content": "hi"}],
    )
    assert len(sent) == 1
    assert msg.stop_reason == "end_turn"
    assert usd > 0
    assert ledger.spent("prose_rules") == pytest.approx(usd)

