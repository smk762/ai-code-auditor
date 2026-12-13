"""Who hosts a model and who made it are two questions (#571): a hosting prefix (``vertex_ai/``, ``bedrock/``…) is
its host's for scope and spend, an unknown prefix is no provider at all, and agents are grouped by the model."""
from __future__ import annotations

import pytest

import conductor.llm as cl
from auditor import limits, provider_credit
from auditor.providers import (
    is_outside,
    is_outside_maker,
    model_name_of,
    model_vendor_of,
    provider_of,
)
from auditor.spend_ledger import (
    BudgetExceeded,
    cost_usd,
    get_ledger,
    is_priced,
    stored_model,
)
from auditor.trailers import agent_for, canonical_model

VERTEX_CLAUDE = "vertex_ai/claude-opus-5-5"
BEDROCK_CLAUDE = "bedrock/us.anthropic.claude-opus-5-5-v1:0"
UNKNOWN_HOST = "somehost/claude-opus-5-5"


@pytest.mark.parametrize("model,host", [
    (VERTEX_CLAUDE, "vertex"), ("vertex_ai_beta/claude-opus-5-5", "vertex"), ("vertex/gemini-2.5-flash", "vertex"),
    ("vertex_ai/claude-opus-5-5@20251101", "vertex"), (BEDROCK_CLAUDE, "bedrock"),
    ("us.anthropic.claude-opus-5-5-v1:0", "bedrock"), ("anthropic.claude-haiku-5-5-v1:0", "bedrock"),
    ("bedrock/anthropic.claude-haiku-5-5-v1:0", "bedrock"), ("azure/gpt-4o", "azure"), ("azure_ai/grok-4", "azure"),
    ("openrouter/anthropic/claude-opus-5-5", "openrouter"), ("openrouter/x-ai/grok-4", "openrouter"),
    (UNKNOWN_HOST, ""), ("local/claude-opus-5-5", ""), ("custom_openai/gpt-4o", ""), ("/claude-opus-5-5", ""),
])
def test_a_hosting_prefix_is_its_hosts_and_an_unknown_one_is_nobodys(model: str, host: str) -> None:
    assert provider_of(model) == host
    assert is_outside(model)  # never Anthropic's or local, whatever model follows


@pytest.mark.parametrize("model,provider", [
    ("anthropic/claude-opus-5-5", "anthropic"), ("claude-sonnet-5-5", "anthropic"), ("xai/grok-4.7", "xai"),
    ("xai/some-new-model", "xai"), ("gemini/gemini-4-neon", "gemini"), ("openai/gpt-4o", "openai"),
    ("ollama/qwen2.5-coder:32b", "local"), ("ollama_chat/qwen", "local"), ("manual", "manual"),
    ("mystery", ""), ("text-embedding-3-small", ""),
])
def test_every_configured_model_id_keeps_its_provider(model: str, provider: str) -> None:
    assert provider_of(model) == provider


@pytest.mark.parametrize("model,maker", [
    (VERTEX_CLAUDE, "anthropic"), (BEDROCK_CLAUDE, "anthropic"), ("openrouter/anthropic/claude-opus-5-5", "anthropic"),
    ("vertex_ai/gemini-2.5-flash", "gemini"), ("azure/gpt-4o", "openai"), ("openrouter/x-ai/grok-4", "xai"),
    ("xai/some-new-model", "xai"), ("claude-opus-5-5", "anthropic"), ("ollama/qwen", "local"), ("mystery", ""),
    ("azure/my-deployment", ""),
])
def test_the_maker_is_the_models_whoever_hosts_it(model: str, maker: str) -> None:
    assert model_vendor_of(model) == maker


def test_a_conductor_fallback_hosted_outside_anthropic_is_refused() -> None:
    fallbacks = [VERTEX_CLAUDE, BEDROCK_CLAUDE, UNKNOWN_HOST, "anthropic/claude-opus-5-5", "ollama/local"]
    assert cl.fallbacks_allowed(fallbacks) == ["anthropic/claude-opus-5-5", "ollama/local"]


@pytest.mark.parametrize("model", ["claude-opus-5-5", "anthropic/claude-opus-5-5", VERTEX_CLAUDE,
                                   "vertex_ai/claude-opus-5-5@20251101", "openrouter/anthropic/claude-opus-5-5",
                                   "bedrock/anthropic.claude-opus-5-5-v1:0", BEDROCK_CLAUDE])
def test_trust_groups_agents_by_model_not_host(model: str) -> None:
    assert agent_for(model) == "claude-code:claude-opus-5.5"
    assert canonical_model(model) == "claude-opus-5.5"
    assert not is_outside_maker(model)


def test_an_outside_makers_model_is_one_agent_wherever_it_is_hosted() -> None:
    assert agent_for("vertex_ai/gemini-4-neon") == agent_for("gemini/gemini-4-neon") == "fix-loop:gemini-4-neon"
    assert agent_for("xai/grok-4.7") == "fix-loop:grok-4.7"


def test_model_names_keep_their_own_dots_and_suffixes() -> None:
    assert model_name_of("xai/grok-4.7") == "grok-4.7"
    assert model_name_of("ollama/qwen2.5-coder:32b") == "qwen2.5-coder:32b"
    assert model_name_of("claude-sonnet-4-20250514") == "claude-sonnet-4-20250514"


def test_a_hosted_models_spend_is_its_hosts_not_anthropics() -> None:
    led = get_ledger()
    led.record("conductor", VERTEX_CLAUDE, 1000, 1000)
    led.record("conductor", BEDROCK_CLAUDE, 1000, 1000)
    led.record("conductor", "anthropic/claude-opus-5-5", 1000, 1000)
    models = {m for m, *_ in led.totals_by_model(0)}
    # a bare Bedrock id is still Bedrock's, so that row may drop its prefix
    assert models == {VERTEX_CLAUDE, "us.anthropic.claude-opus-5-5-v1:0", "claude-opus-5-5"}
    by = led.spent_by_provider()
    assert by["vertex"] > 0 and by["bedrock"] > 0
    # the Anthropic total counts only the Anthropic-hosted call
    assert by["total"] == pytest.approx(cost_usd("anthropic/claude-opus-5-5", 1000, 1000))
    assert provider_credit.account_of(VERTEX_CLAUDE) == "vertex"
    assert provider_credit.account_of("claude-opus-5-5") == "anthropic"


def test_an_unknown_hosts_row_keeps_its_prefix() -> None:
    assert stored_model(UNKNOWN_HOST) == UNKNOWN_HOST
    assert stored_model("anthropic/claude-opus-5-5") == "claude-opus-5-5"
    assert stored_model("xai/grok-4.7") == "grok-4.7"
    assert stored_model("ollama/qwen") == "qwen"


def test_a_hosted_platform_is_capped_at_nothing_until_a_person_sets_a_cap() -> None:
    caps = limits.provider_caps()
    assert {caps[h] for h in ("vertex", "bedrock", "azure", "openrouter")} == {0.0}
    with pytest.raises(BudgetExceeded):
        get_ledger().check("conductor", VERTEX_CLAUDE)
    get_ledger().check("conductor", "anthropic/claude-opus-5-5")  # the Anthropic total still has room


def test_a_hosted_platform_runs_no_pack_loop_session() -> None:
    assert "vertex" not in limits.pack_loop_night_usd()
    from auditor.pack_loop import Pick, arm_hold

    pick = Pick(id="p1", repo="ai-code-auditor", severity="LOW", score=1.0, status="open", checkout="")
    assert arm_hold(VERTEX_CLAUDE, pick, runtime=False)
    assert arm_hold(UNKNOWN_HOST, pick, runtime=False)


@pytest.mark.parametrize("model", [VERTEX_CLAUDE, "vertex_ai/claude-opus-5-5@20251101", BEDROCK_CLAUDE,
                                   "us.anthropic.claude-opus-5-5-v1:0", "openrouter/anthropic/claude-opus-5-5"])
def test_a_hosted_model_is_priced_as_the_model_it_serves(model: str) -> None:
    assert is_priced(model)
    assert cost_usd(model, 1000, 1000) == pytest.approx(cost_usd("claude-opus-5-5", 1000, 1000))


def test_a_bare_bedrock_id_is_bedrocks_spend_and_capped_at_nothing() -> None:
    led = get_ledger()
    led.record("conductor", "us.anthropic.claude-opus-5-5-v1:0", 1000, 1000)
    assert led.spent_by_provider()["total"] == 0
    with pytest.raises(BudgetExceeded):
        led.check("conductor", "us.anthropic.claude-opus-5-5-v1:0")
