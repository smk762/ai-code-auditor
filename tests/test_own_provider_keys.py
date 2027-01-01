"""The auditor's own provider keys (2026-12-13): the suite's GEMINI_API_KEY / XAI_API_KEY / OPENAI_API_KEY are shared
by every suite service, so the auditor reads AI_AUDIT_<name> first, falls back to the shared key with a warning,
and never hands an outside provider's key to git or a Claude session."""
from __future__ import annotations

import logging

import pytest

from auditor import pack_loop, provider_credit, providers, watchdog

OUTSIDE = ("GEMINI_API_KEY", "XAI_API_KEY", "OPENAI_API_KEY")


@pytest.fixture(autouse=True)
def _no_keys(monkeypatch):
    for v in (*OUTSIDE, *(f"AI_AUDIT_{v}" for v in OUTSIDE)):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(providers, "_warned", set())


def test_the_own_key_comes_first_and_the_shared_one_is_the_fallback(monkeypatch, caplog):
    assert providers.BY_ID["gemini"].own_env == "AI_AUDIT_GEMINI_API_KEY"
    assert (providers.key_source("gemini"), providers.key_var("gemini"), providers.api_key("gemini")) == (
        "", "AI_AUDIT_GEMINI_API_KEY", "")  # none set: the message names the key to set
    monkeypatch.setenv("GEMINI_API_KEY", "shared")
    with caplog.at_level(logging.WARNING, logger="auditor.providers"):
        assert providers.api_key("gemini") == "shared" and providers.api_key("gemini") == "shared"
    assert (providers.key_source("gemini"), providers.key_var("gemini")) == ("shared", "GEMINI_API_KEY")
    warned = [r for r in caplog.records if "AI_AUDIT_GEMINI_API_KEY" in r.getMessage()]
    assert len(warned) == 1  # once a process, not once a call
    monkeypatch.setenv("AI_AUDIT_GEMINI_API_KEY", "mine")
    assert (providers.key_source("gemini"), providers.key_var("gemini"), providers.api_key("gemini")) == (
        "own", "AI_AUDIT_GEMINI_API_KEY", "mine")
    assert providers.key_set("gemini")


def test_anthropic_and_the_hosted_platforms_keep_their_one_name(monkeypatch):
    """Claude Code and LiteLLM read ANTHROPIC_API_KEY themselves: an own name there would be read by nothing."""
    for pid in ("anthropic", "vertex", "bedrock", "azure", "openrouter"):
        assert providers.BY_ID[pid].own_env == "", pid
        assert providers.key_var(pid) == providers.BY_ID[pid].key_env
    assert {p.id for p in providers.PROVIDERS if p.own_env} == {"gemini", "xai", "openai"}


def test_a_claude_session_never_gets_an_outside_providers_key():
    base = {"PATH": "/bin", "ANTHROPIC_API_KEY": "sk-x", **{v: "k" for v in OUTSIDE},
            **{f"AI_AUDIT_{v}": "k" for v in OUTSIDE}, "OPENROUTER_API_KEY": "k"}
    env = pack_loop.session_env(base)
    assert not set(env) & providers.outside_key_vars()
    assert providers.outside_key_vars() == {*OUTSIDE, *(f"AI_AUDIT_{v}" for v in OUTSIDE), "OPENROUTER_API_KEY"}
    assert env["ANTHROPIC_API_KEY"] == "sk-x"  # an API-billed session still bills its key


def test_git_in_the_fix_loop_never_gets_a_provider_key(monkeypatch):
    from auditor import fix_loop

    for v in (*OUTSIDE, *(f"AI_AUDIT_{v}" for v in OUTSIDE)):
        monkeypatch.setenv(v, "k")
    assert not set(fix_loop._commit_env()) & providers.outside_key_vars()


def test_budget_and_the_watchdog_flag_a_shared_key_and_say_what_to_set(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "shared")
    monkeypatch.setenv("AI_AUDIT_XAI_API_KEY", "mine")
    note = provider_credit.key_note("gemini")
    assert "WARNING key shared with the suite (GEMINI_API_KEY)" in note and "set AI_AUDIT_GEMINI_API_KEY" in note
    assert provider_credit.key_note("xai") == " · own key"
    assert provider_credit.key_note("openai") == provider_credit.key_note("anthropic") == ""
    checks = {c.name: c for c in watchdog.check_keys()}
    assert checks["keys:gemini"].status == "warn" and checks["keys:gemini"].alert_key == "shared"
    assert "AI_AUDIT_GEMINI_API_KEY" in checks["keys:gemini"].next_step
    assert checks["keys:xai"].status == "ok" and "keys:openai" not in checks
    assert "keys" in watchdog.CHECKS and watchdog.RUNNERS["keys"] is watchdog.check_keys


def test_configs_and_the_conductor_read_the_own_key_through_the_shared_name(monkeypatch):
    """A config names the shared variable (api_key_env: XAI_API_KEY) and the conductor reads OPENAI/XAI: both get
    the own key first, and LiteLLM is handed it instead of reading the shared variable itself."""
    import sys
    from types import SimpleNamespace

    import conductor.llm as cl
    from auditor.config import get_secret_from_env

    monkeypatch.setenv("XAI_API_KEY", "shared")
    monkeypatch.setenv("AI_AUDIT_XAI_API_KEY", "mine")
    assert get_secret_from_env("XAI_API_KEY") == providers.key_for_env("XAI_API_KEY") == "mine"
    monkeypatch.setenv("SOME_TOKEN", "t")
    assert get_secret_from_env("SOME_TOKEN") == "t"  # any other name reads as before
    assert providers.litellm_key("xai/grok-4.7") == {"api_key": "mine"}
    assert providers.litellm_key("claude-opus-5-5") == {} and providers.litellm_key("ollama/x") == {}
    monkeypatch.delenv("AI_AUDIT_XAI_API_KEY")
    assert providers.litellm_key("xai/grok-4.7") == {"api_key": "shared"}  # warned fallback
    seen = {}

    def completion(**kw):
        seen.update(kw)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))], usage=None)

    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(completion=completion))
    monkeypatch.setattr(cl, "get_ledger", lambda: SimpleNamespace(check=lambda *a, **k: None,
                                                                  record_usage_or_refuse=lambda *a, **k: 0.0))
    monkeypatch.setenv("AI_AUDIT_XAI_API_KEY", "mine")
    monkeypatch.setattr(cl.model_scope, "check", lambda *a, **k: None)  # scope is its own test's
    cl.completion([{"role": "user", "content": "hi"}], model="xai/grok-4.7", lane="conductor",
                  use_fallbacks=False)
    assert seen["api_key"] == "mine"


def test_the_scan_clients_health_check_accepts_the_own_key_and_names_it(monkeypatch):
    from auditor.config import ModelProviderConfig
    from auditor.llm_client import LLMClient

    cfg = ModelProviderConfig(provider="xai", model="grok-4.7", endpoint="https://api.x.ai/v1",
                              api_key_env="XAI_API_KEY")
    ok, why = LLMClient(provider_config=cfg).health_check()
    assert not ok and why == "AI_AUDIT_XAI_API_KEY is not set (nor the shared XAI_API_KEY)"
    monkeypatch.setenv("AI_AUDIT_XAI_API_KEY", "mine")
    assert LLMClient(provider_config=cfg).api_key == "mine"


def test_the_session_settings_file_blanks_the_outside_keys(tmp_path, monkeypatch):
    import json

    from auditor import agent_tokens

    monkeypatch.setattr(agent_tokens, "session_token", lambda agent, **kw: "tok")
    monkeypatch.setenv("AI_AUDIT_AGENT_SESSION_TOKENS", str(tmp_path / "s.yaml"))
    _, path = pack_loop.session_settings("claude-code:claude-opus-5.5")
    env = json.loads(path.read_text())["env"]
    assert {v: env.get(v) for v in providers.outside_key_vars()} == dict.fromkeys(providers.outside_key_vars(), "")


def test_every_fix_loop_git_call_runs_without_provider_keys(tmp_path, monkeypatch):
    import subprocess

    from auditor import fix_loop

    monkeypatch.setenv("AI_AUDIT_GEMINI_API_KEY", "k")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    seen = {}
    monkeypatch.setattr(fix_loop.subprocess, "run", lambda cmd, **kw: (seen.update(kw),
                        subprocess.CompletedProcess(cmd, 0, b"", b""))[1])
    fix_loop._git(tmp_path, "status")
    assert not set(seen["env"]) & providers.outside_key_vars()
