"""The audit model's endpoint and health (2026-12-03..05: an Ollama endpoint left in AI_AUDIT_LLM_ENDPOINT after the
provider moved to Anthropic made every Haiku call 404, and every merge refresh in 28 repos went unaudited)."""
from __future__ import annotations

import json
import logging
from pathlib import Path


from auditor import config, llm_client
from auditor import merge_hook

REAL_MODEL_UNHEALTHY = merge_hook.model_unhealthy  # taken before conftest stubs it


def _cfg(monkeypatch, provider: str, endpoint: str = "") -> config.ModelProviderConfig:
    monkeypatch.setenv("AI_AUDIT_LLM_PROVIDER", provider)
    if endpoint:
        monkeypatch.setenv("AI_AUDIT_LLM_ENDPOINT", endpoint)
    else:
        monkeypatch.delenv("AI_AUDIT_LLM_ENDPOINT", raising=False)
    return config.load_model_provider_config()


def test_an_ollama_endpoint_is_ignored_for_a_hosted_provider_and_says_so(monkeypatch, caplog) -> None:
    with caplog.at_level(logging.WARNING):
        cfg = _cfg(monkeypatch, "anthropic", "http://192.0.2.9:11434/api/generate")
    assert cfg.endpoint == "https://api.anthropic.com/v1/messages"
    assert llm_client._anthropic_base_url(cfg.endpoint) == "https://api.anthropic.com"
    assert "Ollama route" in caplog.text
    assert _cfg(monkeypatch, "openai", "http://192.0.2.9:11434/api/chat").endpoint.startswith("https://api.openai.com")


def test_an_endpoint_the_provider_speaks_is_kept(monkeypatch) -> None:
    assert _cfg(monkeypatch, "ollama", "http://192.0.2.9:11434/api/generate").endpoint == "http://192.0.2.9:11434/api/generate"
    proxy = "https://gateway.example/v1/messages"
    assert _cfg(monkeypatch, "anthropic", proxy).endpoint == proxy


def test_the_anthropic_health_check_probes_the_endpoint_for_free(monkeypatch) -> None:
    """A key alone used to pass ("endpoint not probed"); now the token count goes through the same base URL."""
    import anthropic

    seen = {}

    class FakeMessages:
        def count_tokens(self, **kw):
            if "wrong" in str(seen["base_url"]):
                raise RuntimeError("404 page not found")  # what a wrong base URL returns
            return type("N", (), {"input_tokens": 3})()

    class FakeClient:
        def __init__(self, api_key=None, base_url=None, **kw):
            seen["base_url"] = base_url
            self.messages = FakeMessages()

    monkeypatch.setattr(anthropic, "Anthropic", FakeClient)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    cfg = _cfg(monkeypatch, "anthropic")
    ok, why = llm_client.LLMClient(cfg).health_check()
    assert ok and "probed" in why and seen["base_url"] == "https://api.anthropic.com"
    cfg.endpoint = "https://wrong.example/v1/messages"  # an endpoint the config can't judge: the probe catches it
    ok, why = llm_client.LLMClient(cfg).health_check()
    assert not ok and "wrong.example" in why


def test_a_sick_model_is_alerted_once_per_reason_and_the_merge_says_why(tmp_path: Path, monkeypatch) -> None:
    sent: list[dict] = []
    monkeypatch.setattr(llm_client.LLMClient, "health_check", lambda self: (False, "404 page not found"))
    monkeypatch.setattr(llm_client.LLMClient, "__init__", lambda self, *a, **k: None)
    for _ in range(3):
        assert REAL_MODEL_UNHEALTHY(tmp_path, notify=sent.append) == "404 page not found"
    assert len(sent) == 1 and sent[0]["type"] == "llm_unhealthy" and "Merge audits are failing" in sent[0]["summary"]
    monkeypatch.setattr(llm_client.LLMClient, "health_check", lambda self: (False, "key revoked"))
    REAL_MODEL_UNHEALTHY(tmp_path, notify=sent.append)
    assert len(sent) == 2  # a new reason is news
    assert json.loads((tmp_path / merge_hook.LLM_ALERT_NAME).read_text())["reason"] == "key revoked"
    monkeypatch.setattr(llm_client.LLMClient, "health_check", lambda self: (True, "ok"))
    assert REAL_MODEL_UNHEALTHY(tmp_path, notify=sent.append) == "" and len(sent) == 2


def test_the_same_reason_after_a_recovery_alerts_again(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-2cbe1c4c1a: a second outage within a day, for the same reason, went out to nobody."""
    sent: list[dict] = []
    monkeypatch.setattr(llm_client.LLMClient, "__init__", lambda self, *a, **k: None)
    for ok, reason in ((False, "404 page not found"), (True, "ok"), (False, "404 page not found")):
        monkeypatch.setattr(llm_client.LLMClient, "health_check", lambda self, r=(ok, reason): r)
        REAL_MODEL_UNHEALTHY(tmp_path, notify=sent.append)
    assert len(sent) == 2


def test_an_alert_state_that_cant_be_written_still_returns_the_reason(tmp_path: Path, monkeypatch) -> None:
    # pack-ai-code-auditor-24522f8aa8: the alert state write sat outside any try, so an output dir that is missing
    # (or full, or read-only) raised out of model_unhealthy and aborted the refresh instead of marking it not audited.
    sent: list[dict] = []
    monkeypatch.setattr(llm_client.LLMClient, "health_check", lambda self: (False, "404 page not found"))
    monkeypatch.setattr(llm_client.LLMClient, "__init__", lambda self, *a, **k: None)
    assert REAL_MODEL_UNHEALTHY(tmp_path / "missing", notify=sent.append) == "404 page not found"
    assert len(sent) == 1
    (tmp_path / merge_hook.LLM_ALERT_NAME).write_text("[]")  # a state that is JSON but not an object
    assert REAL_MODEL_UNHEALTHY(tmp_path, notify=sent.append) == "404 page not found"
    assert len(sent) == 2


def test_a_malformed_alert_timestamp_still_sends_the_alert(tmp_path: Path, monkeypatch) -> None:
    sent: list[dict] = []
    monkeypatch.setattr(llm_client.LLMClient, "health_check", lambda self: (False, "404 page not found"))
    monkeypatch.setattr(llm_client.LLMClient, "__init__", lambda self, *a, **k: None)
    (tmp_path / merge_hook.LLM_ALERT_NAME).write_text(json.dumps({"reason": "404 page not found", "at": "not-a-timestamp"}))

    assert REAL_MODEL_UNHEALTHY(tmp_path, notify=sent.append) == "404 page not found"
    assert len(sent) == 1


def test_an_alert_that_was_not_delivered_is_not_recorded_as_sent(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-d880651fa7: a webhook that is down (raises, or reports no target sent) leaves no alert
    record, so the next refresh alerts again instead of keeping quiet for a day."""
    monkeypatch.setattr(llm_client.LLMClient, "health_check", lambda self: (False, "404 page not found"))
    monkeypatch.setattr(llm_client.LLMClient, "__init__", lambda self, *a, **k: None)
    calls: list[dict] = []

    def down(status):
        calls.append(status)
        raise OSError("webhook unreachable")

    REAL_MODEL_UNHEALTHY(tmp_path, notify=down)
    assert not (tmp_path / merge_hook.LLM_ALERT_NAME).exists()
    REAL_MODEL_UNHEALTHY(tmp_path, notify=lambda st: (calls.append(st), [{"name": "ops", "sent": False}])[1])
    assert not (tmp_path / merge_hook.LLM_ALERT_NAME).exists()
    REAL_MODEL_UNHEALTHY(tmp_path, notify=lambda st: (calls.append(st), [{"name": "ops", "sent": True}])[1])
    assert len(calls) == 3 and (tmp_path / merge_hook.LLM_ALERT_NAME).exists()
    REAL_MODEL_UNHEALTHY(tmp_path, notify=lambda st: calls.append(st))
    assert len(calls) == 3  # delivered: held for a day
