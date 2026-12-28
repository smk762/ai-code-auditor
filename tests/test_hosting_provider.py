"""Who hosts a model and who made it are two questions (#571): a hosting prefix (``vertex_ai/``, ``bedrock/``…) is
its host's for scope and spend, an unknown prefix is no provider at all, and agents are grouped by the model."""
from __future__ import annotations

import pytest

import conductor.llm as cl
from auditor import limits, provider_credit
from auditor.providers import (
    LOCAL,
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
from auditor.trailers import (
    agent_for,
    canonical_model,
    harness_for,
    parse_agent,
    session_agent,
)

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


@pytest.mark.parametrize("model", ["openrouter/deepseek/deepseek-v4-pro", "openrouter/z-ai/glm-5.3",
                                   "openrouter/openai/gpt-5.6-luna", "openrouter/moonshotai/kimi-k3.1-pro",
                                   "kimi-k3.1-pro", "particle-1", "somehost/particle-1"])
def test_a_model_whose_maker_is_unknown_is_never_claude_codes(model: str) -> None:
    """Named without its harness, by its full id or the bare name a row may keep. A Claude model's old row stays Claude
    Code's whoever hosts it (test_trust_groups_agents_by_model_not_host), and so does a row that names no model."""
    assert agent_for(model) == f"fix-loop:{model.rsplit('/', 1)[-1]}"
    assert agent_for("ollama/qwen") == "claude-code:qwen" and agent_for("") == "claude-code"


def test_the_tool_part_is_the_harness_that_ran_the_session() -> None:
    """An agent id follows the harness that ran (owner's decision 2026-12-13): a Claude model run in the fix loop is
    the fix loop's agent, never Claude Code's track record. The model part still ignores the host."""
    assert agent_for(VERTEX_CLAUDE, "fix-loop") == "fix-loop:claude-opus-5.5"
    assert agent_for("claude-opus-5-5", "claude-code") == "claude-code:claude-opus-5.5"
    assert agent_for("xai/grok-4.7", "fix-loop") == agent_for("xai/grok-4.7") == "fix-loop:grok-4.7"
    assert agent_for(VERTEX_CLAUDE, "fix-loop") == agent_for("anthropic/claude-opus-5-5", "fix-loop") \
        == agent_for(BEDROCK_CLAUDE, "fix-loop")
    # the pack loop runs a hosted Claude in the fix loop (the host decides the harness), so it signs as the fix loop
    assert harness_for(VERTEX_CLAUDE) == harness_for(UNKNOWN_HOST) == "fix-loop"
    assert session_agent(VERTEX_CLAUDE) == session_agent(UNKNOWN_HOST) == "fix-loop:claude-opus-5.5"
    assert harness_for("claude-opus-5-5") == harness_for("anthropic/claude-opus-5-5") == "claude-code"
    assert session_agent("anthropic/claude-opus-5-5") == "claude-code:claude-opus-5.5"


# The agent ids in reports/trust.json on 2026-12-13 (read-only snapshot): ids with a trust history. Each pack-loop
# one maps to the model it is configured to run on.
TRUST_IDS_2026_12_13 = {
    "claude-code:claude-fable-5.2": "claude-fable-5-2", "claude-code:claude-haiku-5.5": "claude-haiku-5-5",
    "claude-code:claude-opus-5.5": "claude-opus-5-5", "claude-code:claude-sonnet-5.5": "claude-sonnet-5-5",
    "fix-loop:gemini-4-neon": "gemini/gemini-4-neon", "fix-loop:grok-4.7": "xai/grok-4.7",
    "cursor": "", "cursor:grok-4.7": "",  # not pack-loop agents: read from trailers and tokens, unchanged
}


def test_no_configured_agent_id_changes_when_the_harness_names_the_tool() -> None:
    """Every id the pack loop is configured to run as, or that has a trust history, is the same whether the tool is
    named by the harness that runs the session or inferred from the model's maker: no id or its history moves."""
    from auditor import comparisons, pack_loop

    configured = {(a.agent, a.model) for c in comparisons.load() for a in c.arms}
    configured |= {(agent_for(m), m) for m in (pack_loop.MODEL, pack_loop.SONNET, pack_loop.HAIKU,
                                                *pack_loop.TIER_MODEL.values())}
    configured |= {(aid, m) for aid, m in TRUST_IDS_2026_12_13.items() if m}
    assert {m for _a, m in configured} >= {"xai/grok-4.7", "gemini/gemini-4-neon", "claude-sonnet-5-5"}
    for aid, model in configured:
        assert session_agent(model) == aid, model
        if provider_of(model) != LOCAL:  # none ran before the harness was named, so no old row's id is inferred
            assert agent_for(model) == aid, model
    for aid in TRUST_IDS_2026_12_13:
        assert parse_agent(aid) == aid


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


def test_a_cloud_platform_runs_no_pack_loop_session() -> None:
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
    """A bare Bedrock id is that provider's spend, and its cap of nothing is what refuses the call.

    ``spent_by_provider()["total"]`` is everything that is not an outside provider (Anthropic, manual entries, an
    unknown host): the figure the total cap counts. Bedrock is an outside provider, so a recorded bare id is absent
    from ``total`` and present under ``bedrock`` at the cost ``record`` charged. ``total == 0`` alone cannot tell
    that from spend dropped entirely.
    """
    led = get_ledger()
    model = "us.anthropic.claude-opus-5-5-v1:0"
    cost = led.record("conductor", model, 1000, 1000)
    by = led.spent_by_provider()
    assert cost > 0
    assert by["bedrock"] == pytest.approx(cost)
    # total counts only non-outside spend; this call is Bedrock's, so it does not move the total
    assert by["total"] == 0
    # the refusal is Bedrock's provider cap of nothing, not a spent lane or the Anthropic total
    assert led.provider_caps()["bedrock"] == 0.0
    assert led.remaining("conductor", model) <= 0
    led.check("conductor", "anthropic/claude-opus-5-5")
    with pytest.raises(BudgetExceeded):
        led.check("conductor", model)


def test_free_tier_normalises_the_provider_argument(monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor.providers import free_tier

    monkeypatch.setenv("AI_AUDIT_FREE_TIER_PROVIDERS", "gemini, OpenAI ")
    assert free_tier("gemini")
    assert free_tier(" Gemini ")
    assert free_tier("OPENAI")
    assert free_tier("  openai\t")
    assert not free_tier("xai")
    assert not free_tier("   ")
    assert not free_tier("")
