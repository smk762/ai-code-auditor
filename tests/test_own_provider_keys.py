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
            **{f"AI_AUDIT_{v}": "k" for v in OUTSIDE}}
    env = pack_loop.session_env(base)
    assert not set(env) & providers.outside_key_vars()
    assert providers.outside_key_vars() == {*OUTSIDE, *(f"AI_AUDIT_{v}" for v in OUTSIDE)}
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
