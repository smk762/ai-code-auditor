"""Tests for auditor.task_routing: proving-ground ladder, PUBLIC_ONLY failover, and downward-only circuit breakers."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from auditor import hash_deal, pre_escalation
from auditor.providers import provider_of
from auditor.task_routing import (
    CIRCUIT_STATE_NAME,
    CONFIG_PATH,
    MIN_HUMAN_RESET_REASON_LEN,
    ROUTING_CONFIG_ENV,
    ROUTING_TIERS,
    TASK_TYPES,
    CircuitBreakerStore,
    CircuitState,
    CircuitThresholds,
    NoEligibleModelError,
    RoutingConfigError,
    RoutingStateError,
    classify_task_type,
    default_config_path,
    evaluate_and_trip,
    get_circuit_state,
    human_reset_breaker,
    is_circuit_tripped,
    is_public_only_model,
    list_tripped_circuits,
    load_routing_config,
    parse_routing_config,
    route_pinned,
    route_task,
)


def _base_config() -> dict[str, Any]:
    return {
        "version": 1,
        "defaults": {
            "standby_pct": {"LOW": 15, "MEDIUM": 15, "HIGH": 10, "CRITICAL": 0},
            "circuit_breaker": {
                "max_consecutive_failures": 3,
                "min_sample_for_rate": 10,
                "min_resolve_rate": 0.25,
                "trip_on_harm": True,
            },
        },
        "tasks": {
            "bug_security": {
                "LOW": {
                    "salt": "bug-low-v1",
                    "standby_pct": 15,
                    "regular_share": [
                        {"agent": "fix-loop:gpt-5.6-luna", "model": "openrouter/openai/gpt-5.6-luna", "share_pct": 80},
                        {"agent": "claude-code:claude-haiku-5.5", "model": "claude-haiku-5-5", "share_pct": 20},
                    ],
                    "standby": [
                        {"agent": "fix-loop:gemini-3.5-flash-lite", "model": "gemini/gemini-3.5-flash-lite", "weight": 3},
                        {"agent": "fix-loop:grok-4.7", "model": "xai/grok-4.7", "weight": 1},
                    ],
                },
                "MEDIUM": {
                    "salt": "bug-med-v1",
                    "standby_pct": 15,
                    "regular_share": [
                        {"agent": "claude-code:claude-sonnet-5.5", "model": "claude-sonnet-5-5", "share_pct": 50},
                        {"agent": "fix-loop:gemini-4-hydrogen", "model": "gemini/gemini-4-hydrogen", "share_pct": 50},
                    ],
                    "standby": [
                        {"agent": "fix-loop:grok-4.7", "model": "xai/grok-4.7", "weight": 1},
                    ],
                },
                "HIGH": {
                    "salt": "bug-high-v1",
                    "standby_pct": 10,
                    "regular_share": [
                        {"agent": "claude-code:claude-opus-5.6", "model": "claude-opus-5-6", "share_pct": 60},
                        {"agent": "fix-loop:gemini-4-carbon", "model": "gemini/gemini-4-carbon", "share_pct": 40},
                    ],
                    "standby": [
                        {"agent": "fix-loop:gemini-4-neon", "model": "gemini/gemini-4-neon", "weight": 1},
                    ],
                },
                "CRITICAL": {
                    "salt": "bug-crit-v1",
                    "standby_pct": 0,
                    "regular_share": [
                        {"agent": "claude-code:claude-opus-5.6", "model": "claude-opus-5-6", "share_pct": 100},
                    ],
                    "standby": [],
                },
            },
            "architecture": {
                "HIGH": {
                    "salt": "arch-high-v1",
                    "standby_pct": 10,
                    "regular_share": [
                        {"agent": "claude-code:claude-opus-5.6", "model": "claude-opus-5-6", "share_pct": 100},
                    ],
                    "standby": [],
                },
            },
            "module_cycle": {
                "MEDIUM": {
                    "salt": "cycle-med-v1",
                    "standby_pct": 15,
                    "regular_share": [
                        {"agent": "claude-code:claude-sonnet-5.5", "model": "claude-sonnet-5-5", "share_pct": 100},
                    ],
                    "standby": [],
                },
            },
            "cortex_dedupe": {
                "LOW": {
                    "salt": "dedupe-low-v1",
                    "standby_pct": 15,
                    "regular_share": [
                        {"agent": "fix-loop:free-challenger", "model": "openrouter/meta/llama-4:free", "share_pct": 100},
                    ],
                    "standby": [],
                },
            },
        },
        "trials": [
            {
                "name": "sample-trial-1",
                "task_type": "bug_security",
                "tier": "LOW",
                "start": "2026-12-26",
                "stop": "2027-01-10",
                "pack_ids": ["pack-trial-001", "pack-trial-002", "pack-trial-003", "pack-trial-004"],
                "arms": [
                    {"agent": "claude-code:claude-haiku-5.5", "model": "claude-haiku-5-5"},
                    {"agent": "fix-loop:gpt-5.6-luna", "model": "openrouter/openai/gpt-5.6-luna"},
                ],
            },
        ],
        "pinned": {
            "chancellor": {"agent": "claude-code:claude-opus-5.6", "model": "claude-opus-5-6", "effort": "high"},
            "chancellor_prescreen": {
                "agent": "claude-code:claude-haiku-5.5",
                "model": "claude-haiku-5-5",
                "effort": "low",
            },
        },
    }


def _find_item_in_band(salt: str, lo: int, hi: int, *, prefix: str = "pack-item") -> str:
    for i in range(50000):
        cand = f"{prefix}-{i}"
        pt = hash_deal.hash_int(salt, cand) % hash_deal.BAND_POINTS
        if lo <= pt < hi:
            return cand
    raise AssertionError(f"could not find item for salt={salt!r} in [{lo}, {hi})")


# ── Classification & Scope ───────────────────────────────────────────────────

@pytest.mark.parametrize(("kind", "finding_class", "expected"), [
    ("structure", "", "module_cycle"),
    ("module_cycle", "", "module_cycle"),
    ("private_import", "", "module_cycle"),
    ("architecture", "module_cycle", "module_cycle"),
    ("bughunt", "private_import", "module_cycle"),
    ("extraction", "", "cortex_dedupe"),
    ("nightly", "cortex_copy", "cortex_dedupe"),
    ("bughunt", "shared_helper", "cortex_dedupe"),
    ("architecture", "duplicate_logic", "cortex_dedupe"),
    ("architecture", "", "architecture"),
    ("security", "ssrf", "bug_security"),
    ("bughunt", "null_deref", "bug_security"),
    ("", "", "bug_security"),
])
def test_classify_task_type(kind: str, finding_class: str, expected: str) -> None:
    assert classify_task_type(kind=kind, finding_class=finding_class) == expected
    assert expected in TASK_TYPES


def test_is_public_only_model() -> None:
    assert is_public_only_model("openrouter/openai/gpt-5.6-luna")
    assert is_public_only_model("openrouter/openrouter/free")
    assert is_public_only_model("gemini/gemini-3.5-flash-lite:free")
    assert not is_public_only_model("claude-haiku-5-5")
    assert not is_public_only_model("gemini/gemini-3.5-flash-lite")
    assert not is_public_only_model("xai/grok-4.7")


# ── Config Loading & Validation ──────────────────────────────────────────────

def test_load_routing_config_from_yaml_and_sample_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    samples_dir = tmp_path / "samples"
    samples_dir.mkdir()
    (samples_dir / "low-openrouter-1.json").write_text(
        json.dumps({"arms": {"claude-code:claude-haiku-5.5": ["pack-s1", "pack-s2"]}}),
        encoding="utf-8",
    )
    yaml_text = """
version: 1
defaults:
  standby_pct: {LOW: 15, MEDIUM: 15, HIGH: 10, CRITICAL: 0}
  circuit_breaker:
    max_consecutive_failures: 3
    min_sample_for_rate: 10
    min_resolve_rate: 0.25
    trip_on_harm: true
tasks:
  bug_security:
    LOW:
      salt: bug-low-v1
      regular_share:
        - {agent: "claude-code:claude-haiku-5.5", model: "claude-haiku-5-5", share_pct: 100}
trials:
  - name: yaml-trial
    task_type: bug_security
    tier: LOW
    start: "2026-12-26"
    sample: samples/low-openrouter-1.json
    arms:
      - {agent: "claude-code:claude-haiku-5.5", model: "claude-haiku-5-5"}
pinned:
  chancellor: {agent: "claude-code:claude-opus-5.6", model: "claude-opus-5-6", effort: "high"}
"""
    cfg_path = tmp_path / "routing.yaml"
    cfg_path.write_text(yaml_text, encoding="utf-8")

    monkeypatch.setenv(ROUTING_CONFIG_ENV, str(cfg_path))
    assert default_config_path() == cfg_path
    cfg = load_routing_config()
    assert cfg.version == 1
    assert cfg.tasks["bug_security"]["LOW"].standby_pct == 15.0
    assert cfg.trials[0].sample_ids == frozenset({"pack-s1", "pack-s2"})
    assert CONFIG_PATH == "config/routing.yaml"
    assert ROUTING_TIERS == ("LOW", "MEDIUM", "HIGH", "CRITICAL")

    route = route_task(cfg, item_id="pack-s1", task_type="bug_security", tier="LOW", today=date(2026, 12, 26))
    assert route.pool == "trial"
    assert route.agent == "claude-code:claude-haiku-5.5"


def test_parse_routing_config_validation_errors() -> None:
    bad_critical = _base_config()
    bad_critical["defaults"]["standby_pct"]["CRITICAL"] = 5
    with pytest.raises(RoutingConfigError, match="CRITICAL"):
        parse_routing_config(bad_critical)

    bad_version = _base_config()
    bad_version["version"] = 2
    with pytest.raises(RoutingConfigError, match="version"):
        parse_routing_config(bad_version)

    bad_share = _base_config()
    bad_share["tasks"]["bug_security"]["LOW"]["regular_share"][0]["share_pct"] = 90
    with pytest.raises(RoutingConfigError, match="exceeding 100%"):
        parse_routing_config(bad_share)

    oversized_number = _base_config()
    oversized_number["defaults"]["circuit_breaker"]["min_resolve_rate"] = 10**400
    with pytest.raises(RoutingConfigError, match="defaults.circuit_breaker.min_resolve_rate: number must be finite"):
        parse_routing_config(oversized_number)

    bad_trial_tier = _base_config()
    bad_trial_tier["trials"][0]["tier"] = "CRITICAL"
    with pytest.raises(RoutingConfigError, match="expected LOW, MEDIUM, or HIGH"):
        parse_routing_config(bad_trial_tier)


def test_parse_routing_config_rejects_non_string_agent_and_model() -> None:
    """A YAML/JSON list, dict or number where a name belongs must fail at load time, not be str()'d."""
    for bogus in (["claude-code:claude-opus-5.6"], {"name": "claude"}, 42, True):
        bad_agent = _base_config()
        bad_agent["tasks"]["bug_security"]["LOW"]["regular_share"][0]["agent"] = bogus
        with pytest.raises(RoutingConfigError, match="regular_share\\[0\\]\\.agent: must be a non-empty string"):
            parse_routing_config(bad_agent)

        bad_model = _base_config()
        bad_model["tasks"]["bug_security"]["LOW"]["regular_share"][0]["model"] = bogus
        with pytest.raises(RoutingConfigError, match="regular_share\\[0\\]\\.model: must be a non-empty string"):
            parse_routing_config(bad_model)

        bad_pinned = _base_config()
        bad_pinned["pinned"]["chancellor"]["model"] = bogus
        with pytest.raises(RoutingConfigError, match="pinned\\[chancellor\\]\\.model: must be a non-empty string"):
            parse_routing_config(bad_pinned)

        bad_trial_name = _base_config()
        bad_trial_name["trials"][0]["name"] = bogus
        with pytest.raises(RoutingConfigError, match="trials\\[0\\]\\.name: must be a non-empty string"):
            parse_routing_config(bad_trial_name)

    bad_role = _base_config()
    bad_role["pinned"] = {42: {"agent": "claude-code:claude-opus-5.6", "model": "claude-opus-5-6"}}
    with pytest.raises(RoutingConfigError, match="pinned role: must be a non-empty string"):
        parse_routing_config(bad_role)


# ── Trials, Standby Slice Allocation & Empty-Pool Rollback ───────────────────

def test_trial_dealing_and_dates() -> None:
    cfg = parse_routing_config(_base_config())
    # Before start date -> trial is inactive, falls through to standby/regular_share.
    before = route_task(cfg, item_id="pack-trial-001", task_type="bug_security", tier="LOW", today=date(2026, 12, 25))
    assert before.pool != "trial"

    # During active window -> dealt deterministically across trial arms.
    active_routes = [
        route_task(cfg, item_id=pid, task_type="bug_security", tier="LOW", today=date(2026, 12, 26))
        for pid in ("pack-trial-001", "pack-trial-002", "pack-trial-003", "pack-trial-004")
    ]
    assert all(r.pool == "trial" for r in active_routes)
    # Deterministic replay yields identical arm.
    again = route_task(cfg, item_id="pack-trial-001", task_type="bug_security", tier="LOW", today=date(2026, 12, 26))
    assert again == active_routes[0]

    # On or after stop date -> trial inactive.
    after = route_task(cfg, item_id="pack-trial-001", task_type="bug_security", tier="LOW", today=date(2027, 1, 10))
    assert after.pool != "trial"


def test_standby_slice_proportions_low_high_critical() -> None:
    cfg = parse_routing_config(_base_config())
    day = date(2026, 12, 26)
    n = 2000

    low_standby = sum(
        1 for i in range(n)
        if route_task(cfg, item_id=f"pack-stat-{i}", task_type="bug_security", tier="LOW", today=day).pool == "standby"
    )
    high_standby = sum(
        1 for i in range(n)
        if route_task(cfg, item_id=f"pack-stat-{i}", task_type="bug_security", tier="HIGH", today=day).pool == "standby"
    )
    crit_standby = sum(
        1 for i in range(n)
        if route_task(
            cfg, item_id=f"pack-stat-{i}", task_type="bug_security", raw_severity="CRITICAL", today=day
        ).pool == "standby"
    )

    assert 0.12 <= low_standby / n <= 0.18
    assert 0.07 <= high_standby / n <= 0.13
    assert crit_standby == 0


def test_standby_empty_pool_and_all_held_rollback_to_regular_share(tmp_path: Path) -> None:
    # Case 1: configured standby list is empty -> rolls back to regular_share.
    raw = _base_config()
    raw["tasks"]["bug_security"]["LOW"]["standby"] = []
    cfg = parse_routing_config(raw)
    standby_item = _find_item_in_band("bug-low-v1", 0, 1500)
    r_empty = route_task(cfg, item_id=standby_item, task_type="bug_security", tier="LOW", today=date(2026, 12, 26))
    assert r_empty.pool == "regular_share"
    assert r_empty.deal["standby_rollback"] is True
    assert r_empty.deal["standby_rollback_reason"] == "empty_standby_pool"

    # Case 2: all standby challengers are circuit-broken -> rolls back cleanly to regular_share.
    cfg_full = parse_routing_config(_base_config())
    store = CircuitBreakerStore(tmp_path)
    for agent in ("fix-loop:gemini-3.5-flash-lite", "fix-loop:grok-4.7"):
        store.evaluate_and_trip(
            task_type="bug_security", tier="LOW", agent=agent,
            consecutive_failures=3, n_completed=3, n_resolved=0,
        )
    r_held = route_task(
        cfg_full, item_id=standby_item, task_type="bug_security", tier="LOW",
        circuit_store=store, today=date(2026, 12, 26),
    )
    assert r_held.pool == "regular_share"
    assert r_held.deal["standby_rollback"] is True
    assert r_held.deal["standby_rollback_reason"] == "all_standby_ineligible"


# ── Step A: CRITICAL & sensitive=True Guard ──────────────────────────────────

def test_critical_and_sensitive_force_standby_pct_zero_and_skip_trials() -> None:
    cfg = parse_routing_config(_base_config())
    standby_item = _find_item_in_band("bug-high-v1", 0, 1000)

    # Normal HIGH item lands in standby.
    normal = route_task(cfg, item_id=standby_item, task_type="bug_security", raw_severity="HIGH", today=date(2026, 12, 26))
    assert normal.pool == "standby"

    # Same item with sensitive=True MUST NOT hit standby!
    sens = route_task(
        cfg, item_id=standby_item, task_type="bug_security", raw_severity="HIGH",
        sensitive=True, today=date(2026, 12, 26),
    )
    assert sens.pool == "regular_share"
    assert sens.deal["standby_pct"] == 0.0
    assert sens.deal["guarded"] is True

    # Trial item with sensitive=True MUST NOT enter trial either!
    sens_trial = route_task(
        cfg, item_id="pack-trial-001", task_type="bug_security", tier="LOW",
        sensitive=True, today=date(2026, 12, 26),
    )
    assert sens_trial.pool == "regular_share"
    assert sens_trial.deal["standby_pct"] == 0.0

    # raw_severity="CRITICAL" on a task_type without an explicit CRITICAL cell falls back to HIGH cell with standby=0.
    arch_standby_item = _find_item_in_band("arch-high-v1", 0, 1000)
    crit_arch = route_task(
        cfg, item_id=arch_standby_item, kind="architecture", raw_severity="CRITICAL", today=date(2026, 12, 26),
    )
    assert crit_arch.pool == "regular_share"
    assert crit_arch.deal["standby_pct"] == 0.0
    assert crit_arch.agent == "claude-code:claude-opus-5.6"


def test_sensitive_cell_with_no_eligible_regular_falls_back_to_highest_tier_non_public_only() -> None:
    cfg = parse_routing_config(_base_config())
    # cortex_dedupe LOW only has a :free openrouter model. On a private repo (or when guarded/ineligible),
    # it must climb to the highest-tier approved non-PUBLIC_ONLY regular_share model (CRITICAL Opus 5.6).
    route = route_task(
        cfg,
        item_id="pack-dedupe-1",
        kind="extraction",
        raw_severity="LOW",
        sensitive=True,
        public_repo=False,
        today=date(2026, 12, 26),
    )
    assert route.pool == "regular_share"
    assert not is_public_only_model(route.model)
    assert route.model == "claude-opus-5-6"
    assert route.fallback_from == "openrouter/meta/llama-4:free"
    assert route.deal["cross_tier_fallback"]["to_tier"] == "CRITICAL"


# ── PUBLIC_ONLY & allow_outside_models Privacy Failover ──────────────────────

def test_private_repo_blocks_openrouter_and_free_models_and_fails_over() -> None:
    cfg = parse_routing_config(_base_config())
    # Find an item in regular_share whose primary arm is Luna (openrouter/*, 80% share).
    luna_item = ""
    for i in range(1000):
        cand = f"pack-priv-{i}"
        sp = hash_deal.hash_int("bug-low-v1", cand) % hash_deal.BAND_POINTS
        rp = hash_deal.point("bug-low-v1:regular", cand)
        if sp >= 1500 and rp < 80.0:
            luna_item = cand
            break
    assert luna_item

    pub = route_task(cfg, item_id=luna_item, task_type="bug_security", tier="LOW", public_repo=True, today=date(2026, 12, 26))
    assert pub.model == "openrouter/openai/gpt-5.6-luna"
    assert pub.fallback_from == ""

    priv = route_task(cfg, item_id=luna_item, task_type="bug_security", tier="LOW", public_repo=False, today=date(2026, 12, 26))
    assert priv.pool == "regular_share"
    assert priv.model == "claude-haiku-5-5"
    assert priv.fallback_from == "openrouter/openai/gpt-5.6-luna"
    assert priv.deal["excluded_regular"]["fix-loop:gpt-5.6-luna"] == "public_only"

    # Also test allow_outside_models=False blocks Gemini/xAI/OpenRouter and routes to Anthropic.
    no_out = route_task(
        cfg, item_id=luna_item, task_type="bug_security", tier="LOW",
        public_repo=True, allow_outside_models=False, today=date(2026, 12, 26),
    )
    assert no_out.model == "claude-haiku-5-5"
    assert no_out.deal["excluded_regular"]["fix-loop:gpt-5.6-luna"] == "outside_not_opted_in"


def test_private_repo_skips_openrouter_trial_arm() -> None:
    cfg = parse_routing_config(_base_config())
    # Find a trial pack whose dealt arm is OpenRouter Luna.
    or_pack = next(
        pid for pid in ("pack-trial-001", "pack-trial-002", "pack-trial-003", "pack-trial-004")
        if hash_deal.hash_int("sample-trial-1", pid) % 2 == 1
    )
    pub = route_task(cfg, item_id=or_pack, task_type="bug_security", tier="LOW", public_repo=True, today=date(2026, 12, 26))
    assert pub.pool == "trial"
    assert pub.model == "openrouter/openai/gpt-5.6-luna"

    priv = route_task(cfg, item_id=or_pack, task_type="bug_security", tier="LOW", public_repo=False, today=date(2026, 12, 26))
    assert priv.pool != "trial"
    assert not is_public_only_model(priv.model)
    assert priv.deal["trial_holds"][0]["reason"] == "public_only"


# ── Correlated Provider Outage Failover ──────────────────────────────────────

def test_correlated_anthropic_outage_failover_records_fallback_from() -> None:
    cfg = parse_routing_config(_base_config())
    anthropic_down = lambda model: provider_of(model) != "anthropic"

    # Find a MEDIUM item whose primary hashed arm is Claude Sonnet 5.5 (first 50% band).
    claude_item = ""
    for i in range(1000):
        cand = f"pack-med-{i}"
        sp = hash_deal.hash_int("bug-med-v1", cand) % hash_deal.BAND_POINTS
        rp = hash_deal.point("bug-med-v1:regular", cand)
        if sp >= 1500 and rp < 50.0:
            claude_item = cand
            break
    assert claude_item

    healthy = route_task(cfg, item_id=claude_item, task_type="bug_security", tier="MEDIUM", today=date(2026, 12, 26))
    assert healthy.model == "claude-sonnet-5-5"
    assert healthy.fallback_from == ""

    failed_over = route_task(
        cfg,
        item_id=claude_item,
        task_type="bug_security",
        tier="MEDIUM",
        provider_usable=anthropic_down,
        today=date(2026, 12, 26),
    )
    assert failed_over.pool == "regular_share"
    assert failed_over.model == "gemini/gemini-4-hydrogen"
    assert failed_over.fallback_from == "claude-sonnet-5-5"
    assert failed_over.deal["failover_reason"] == "provider_unavailable"

    # On CRITICAL (Anthropic-only cell), Anthropic outage must climb to highest-tier cross-provider non-PUBLIC_ONLY model.
    crit_outage = route_task(
        cfg,
        item_id="pack-crit-1",
        task_type="bug_security",
        raw_severity="CRITICAL",
        provider_usable=anthropic_down,
        today=date(2026, 12, 26),
    )
    assert crit_outage.pool == "regular_share"
    assert crit_outage.model == "gemini/gemini-4-carbon"
    assert crit_outage.fallback_from == "claude-opus-5-6"

    # When every provider is down, fail closed with NoEligibleModelError.
    with pytest.raises(NoEligibleModelError):
        route_task(
            cfg,
            item_id="pack-crit-1",
            task_type="bug_security",
            raw_severity="CRITICAL",
            provider_usable=lambda _m: False,
            today=date(2026, 12, 26),
        )


def test_route_pinned_roles_and_health_checks() -> None:
    cfg = parse_routing_config(_base_config())
    chancellor = route_pinned(cfg, "chancellor")
    assert chancellor.pool == "pinned"
    assert chancellor.agent == "claude-code:claude-opus-5.6"
    assert chancellor.deal["effort"] == "high"

    prescreen = route_pinned(cfg, "chancellor_prescreen")
    assert prescreen.model == "claude-haiku-5-5"
    assert prescreen.deal["effort"] == "low"

    with pytest.raises(RoutingConfigError, match="unknown pinned role"):
        route_pinned(cfg, "nonexistent")

    with pytest.raises(NoEligibleModelError, match="provider_unavailable"):
        route_pinned(cfg, "chancellor", provider_usable=lambda _m: False)


# ── Soma-Safe Downward-Only Circuit Breakers ─────────────────────────────────

def test_circuit_breaker_trips_on_failures_rate_and_harm_and_never_self_resets(tmp_path: Path) -> None:
    # 1) Below threshold -> stays closed.
    s0 = evaluate_and_trip(
        tmp_path, task_type="bug_security", tier="LOW", agent="fix-loop:grok-4.7",
        consecutive_failures=2, n_completed=9, n_resolved=1, harm=False,
    )
    assert s0.tripped is False
    assert s0.status == "closed"
    assert (tmp_path / CIRCUIT_STATE_NAME).exists()

    # 2) Trips on 3 consecutive failures.
    s1 = evaluate_and_trip(
        tmp_path, task_type="bug_security", tier="LOW", agent="fix-loop:grok-4.7",
        consecutive_failures=3, n_completed=3, n_resolved=0, harm=False,
    )
    assert s1.tripped is True
    assert s1.status == "tripped"
    assert s1.tripped_at
    assert "consecutive_failures=3 >= 3" in s1.reason
    assert is_circuit_tripped(tmp_path, task_type="bug_security", tier="LOW", agent="fix-loop:grok-4.7")

    # 3) Strict Weismann invariant: subsequent healthy metrics NEVER untrip it!
    s2 = evaluate_and_trip(
        tmp_path, task_type="bug_security", tier="LOW", agent="fix-loop:grok-4.7",
        consecutive_failures=0, n_completed=50, n_resolved=50, harm=False,
    )
    assert s2.tripped is True
    assert s2.status == "tripped"
    assert s2.tripped_at == s1.tripped_at
    assert s2.reason == s1.reason

    # 4) Trips on resolve rate < 25% once n_completed >= 10.
    s_rate = evaluate_and_trip(
        tmp_path, task_type="bug_security", tier="MEDIUM", agent="fix-loop:gemini-4-hydrogen",
        consecutive_failures=0, n_completed=10, n_resolved=2, harm=False,
        thresholds=CircuitThresholds(max_consecutive_failures=3, min_sample_for_rate=10, min_resolve_rate=0.25),
    )
    assert s_rate.tripped is True
    assert "resolve_rate=2/10" in s_rate.reason

    # 5) Trips immediately on harm=True.
    s_harm = evaluate_and_trip(
        tmp_path, task_type="bug_security", tier="HIGH", agent="fix-loop:gemini-4-neon",
        consecutive_failures=0, n_completed=1, n_resolved=1, harm=True,
    )
    assert s_harm.tripped is True
    assert "harm_detected" in s_harm.reason

    tripped = list_tripped_circuits(tmp_path)
    assert len(tripped) == 3

    # 6) Human reset requires a non-empty reason >= MIN_HUMAN_RESET_REASON_LEN chars.
    with pytest.raises(ValueError, match=str(MIN_HUMAN_RESET_REASON_LEN)):
        human_reset_breaker(
            tmp_path, task_type="bug_security", tier="LOW", agent="fix-loop:grok-4.7", actor_reason="too short",
        )

    cleared = human_reset_breaker(
        tmp_path,
        task_type="bug_security",
        tier="LOW",
        agent="fix-loop:grok-4.7",
        actor_reason="Root cause fixed in prompt template #2266",
        actor="smk",
    )
    assert cleared.tripped is False
    assert cleared.status == "closed"
    assert len(cleared.reset_history) == 1
    assert cleared.reset_history[0]["actor"] == "smk"
    assert get_circuit_state(tmp_path, task_type="bug_security", tier="LOW", agent="fix-loop:grok-4.7").tripped is False

    # Store class methods exercise same persistence cleanly.
    store = CircuitBreakerStore(tmp_path)
    assert len(store.tripped_entries()) == 2
    assert store.get(task_type="bug_security", tier="HIGH", agent="fix-loop:gemini-4-neon").tripped is True
    store.human_reset(
        task_type="bug_security", tier="HIGH", agent="fix-loop:gemini-4-neon",
        actor_reason="Verified false positive harm label on review",
    )
    assert store.is_tripped(task_type="bug_security", tier="HIGH", agent="fix-loop:gemini-4-neon") is False


def test_corrupt_circuit_file_fails_closed(tmp_path: Path) -> None:
    (tmp_path / CIRCUIT_STATE_NAME).write_text("{not valid json", encoding="utf-8")
    with pytest.raises(RoutingStateError, match="corrupt"):
        get_circuit_state(tmp_path, task_type="bug_security", tier="LOW", agent="fix-loop:grok-4.7")


def test_critical_circuit_breaker_not_bypassed_by_cross_tier_fallback(tmp_path: Path) -> None:
    cfg = parse_routing_config(_base_config())
    store = CircuitBreakerStore(tmp_path)
    store.evaluate_and_trip(
        task_type="bug_security",
        tier="CRITICAL",
        agent="claude-code:claude-opus-5.6",
        consecutive_failures=0,
        n_completed=1,
        n_resolved=0,
        harm=True,
    )

    # Opus is tripped on (bug_security, CRITICAL); fallback must NOT re-select Opus from bug_security.HIGH!
    route = route_task(
        cfg,
        item_id="pack-crit-harm-1",
        task_type="bug_security",
        raw_severity="CRITICAL",
        circuit_store=store,
        today=date(2026, 12, 26),
    )
    assert route.pool == "regular_share"
    assert route.agent == "fix-loop:gemini-4-carbon"
    assert route.model == "gemini/gemini-4-carbon"
    assert route.fallback_from == "claude-opus-5-6"
    assert route.deal["cross_tier_fallback"]["to_tier"] == "HIGH"


def test_explicit_high_tier_with_critical_raw_severity_escalates_to_critical_cell_and_breakers(tmp_path: Path) -> None:
    cfg = parse_routing_config(_base_config())
    store = CircuitBreakerStore(tmp_path)

    # Without tripped breaker: tier="HIGH" + raw_severity="CRITICAL" must escalate to the CRITICAL cell.
    normal = route_task(
        cfg,
        item_id="pack-crit-escalate-1",
        task_type="bug_security",
        tier="HIGH",
        raw_severity="CRITICAL",
        circuit_store=store,
        today=date(2026, 12, 26),
    )
    assert normal.tier == "CRITICAL"
    assert normal.agent == "claude-code:claude-opus-5.6"
    assert normal.deal["standby_pct"] == 0.0
    assert normal.deal["requested_tier"] == "CRITICAL"

    # Tripping CRITICAL breaker must be enforced even when caller also passed tier="HIGH".
    store.evaluate_and_trip(
        task_type="bug_security",
        tier="CRITICAL",
        agent="claude-code:claude-opus-5.6",
        consecutive_failures=3,
        n_completed=3,
        n_resolved=0,
    )
    tripped_route = route_task(
        cfg,
        item_id="pack-crit-escalate-1",
        task_type="bug_security",
        tier="HIGH",
        raw_severity="CRITICAL",
        circuit_store=store,
        today=date(2026, 12, 26),
    )
    assert tripped_route.tier == "CRITICAL"
    assert tripped_route.agent == "fix-loop:gemini-4-carbon"
    assert tripped_route.fallback_from == "claude-opus-5-6"

    # Invalid explicit tier still fails validation even when raw_severity="CRITICAL".
    with pytest.raises(RoutingConfigError, match="unknown tier"):
        route_task(cfg, item_id="pack-crit-escalate-1", task_type="bug_security", tier="BOGUS", raw_severity="CRITICAL")


def _record_floor(output_dir: Path, pack_id: str, min_severity: str) -> None:
    pre_escalation.record_pack_escalation(
        output_dir,
        pre_escalation.PackEscalation(
            pack_id=pack_id,
            escalated_from_agent="fix-loop:gpt-5.6-luna",
            escalated_from_model="openrouter/openai/gpt-5.6-luna",
            closed_pr_url="https://example.test/pr/1",
            reason="still red after fix attempts",
            min_severity=min_severity,
        ),
    )


@pytest.mark.parametrize(
    ("item_id", "tier", "raw_severity", "floor", "expected"),
    [
        # A lower floor must not pull a higher request into the cheaper LOW trial cell.
        ("pack-trial-001", "HIGH", "HIGH", "LOW", "HIGH"),
        ("pack-trial-001", "MEDIUM", "MEDIUM", "LOW", "MEDIUM"),
        ("pack-trial-001", "HIGH", "HIGH", "MEDIUM", "HIGH"),
        # Same floor applied from raw_severity when the caller does not pass an explicit tier.
        ("pack-raw-high", "", "HIGH", "LOW", "HIGH"),
        # The floor still raises a lower request, and never lowers CRITICAL.
        ("pack-raise-low", "LOW", "LOW", "HIGH", "HIGH"),
        ("pack-crit-floor", "HIGH", "CRITICAL", "LOW", "CRITICAL"),
    ],
)
def test_escalation_min_severity_is_a_floor_and_does_not_downgrade_requested_tier(
    tmp_path: Path,
    item_id: str,
    tier: str,
    raw_severity: str,
    floor: str,
    expected: str,
) -> None:
    """Escalation min_severity raises the routed tier and must not replace a higher one.

    ``pack-trial-001`` is in the active LOW trial sample. Downgrading HIGH/MEDIUM to that
    floor would deal the LOW trial instead of the requested cell.
    """
    cfg = parse_routing_config(_base_config())
    _record_floor(tmp_path, item_id, floor)
    route = route_task(
        cfg,
        item_id=item_id,
        task_type="bug_security",
        tier=tier,
        raw_severity=raw_severity,
        output_dir=tmp_path,
        today=date(2026, 12, 26),
    )
    assert route.tier == expected
    assert route.deal["requested_tier"] == expected
    assert route.deal["tier"] == expected
    assert route.deal["escalated_min_severity"] == floor
    if expected != "LOW":
        assert route.pool != "trial"
        assert route.model != "claude-haiku-5-5"


def test_circuit_state_is_hashable_with_mutable_diagnostic_fields() -> None:
    state = CircuitState(
        task_type="bug_security",
        tier="LOW",
        agent="fix-loop:test",
        status="closed",
        tripped=False,
        metrics={"consecutive_failures": 0},
        reset_history=({"actor": "human"},),
    )

    initial_hash = hash(state)
    state.metrics["n_completed"] = 1

    assert hash(state) == initial_hash
    assert {state} == {state}


CARBON, FABLE = "gemini/gemini-4-carbon", "claude-fable-5-2"
LAST_RESORT = [{"agent": "fix-loop:gemini-4-carbon", "model": CARBON},
               {"agent": "claude-code:claude-fable-5.2", "model": FABLE}]


def _failed_by_luna(out: Path, pack: str) -> None:
    from auditor import pre_escalation

    pre_escalation.record_pack_escalation(out, pre_escalation.PackEscalation(
        pack_id=pack, escalated_from_agent="fix-loop:gpt-5.6-luna", escalated_from_model="openrouter/openai/gpt-5.6-luna",
        closed_pr_url="https://github.com/a/b/pull/1", reason="still red", min_severity="HIGH"))


def test_a_last_resort_model_works_high_and_is_last_in_line_for_what_a_lower_model_failed(tmp_path: Path) -> None:
    cfg = parse_routing_config({**_base_config(), "last_resort": LAST_RESORT})

    def models(tier: str, *, failed: bool, down: frozenset[str] = frozenset()) -> set[str]:
        got = set()
        for n in range(60):
            pack = f"pack-{tier}-{failed}-{n}"
            if failed:
                _failed_by_luna(tmp_path, pack)
            got.add(route_task(cfg, item_id=pack, task_type="bug_security", tier=tier, raw_severity=tier,
                               provider_usable=lambda m: m not in down, circuit_store=tmp_path).model)
        return got

    opus, neon = "claude-opus-5-6", "gemini/gemini-4-neon"
    assert CARBON in models("HIGH", failed=False)  # its share of HIGH stands
    # a failed pack arrives raised to HIGH: the others first, then Carbon, then Fable
    assert models("HIGH", failed=True) == {opus, neon}
    assert models("HIGH", failed=True, down=frozenset({opus, neon})) == {CARBON}
    assert models("HIGH", failed=True, down=frozenset({opus, neon, CARBON})) == {FABLE}
    # a LOW pack nobody failed never climbs to either, whatever is down
    everyone_low = {a["model"] for pool in ("regular_share", "standby")
                    for a in _base_config()["tasks"]["bug_security"]["LOW"][pool]}
    assert models("LOW", failed=False, down=frozenset(everyone_low | {opus})).isdisjoint({CARBON, FABLE})


def test_a_failed_pack_goes_to_a_standby_model_before_the_last_resort(tmp_path: Path) -> None:
    cfg = parse_routing_config({**_base_config(), "last_resort": LAST_RESORT})
    for n in range(60):  # most of them outside the 10% standby slice
        _failed_by_luna(tmp_path, f"pack-{n}")
        got = route_task(cfg, item_id=f"pack-{n}", task_type="bug_security", tier="HIGH", raw_severity="HIGH",
                         provider_usable=lambda m: m != "claude-opus-5-6", circuit_store=tmp_path)
        assert (got.model, got.pool) == ("gemini/gemini-4-neon", "standby")


@pytest.mark.parametrize("tier", ["LOW", "MEDIUM"])
@pytest.mark.parametrize("pool", ["regular_share", "standby"])
def test_a_last_resort_model_may_not_be_dealt_low_or_medium(tier: str, pool: str) -> None:
    raw = {**_base_config(), "last_resort": LAST_RESORT}
    raw["tasks"]["bug_security"][tier][pool][0]["model"] = CARBON
    with pytest.raises(RoutingConfigError, match="last_resort models work HIGH packs only"):
        parse_routing_config(raw)


def test_the_checked_in_config_keeps_carbon_and_fable_to_high(tmp_path: Path) -> None:
    from auditor import agents_config, pack_loop

    path = Path(__file__).resolve().parents[1] / "config" / "routing.yaml"
    assert [a.model for a in agents_config.load_routing_config(path).last_resort] == [CARBON, FABLE]
    # the router reads the same file, and refuses one that deals either of them a LOW or MEDIUM pack
    raw = path.read_text(encoding="utf-8")
    pick = pack_loop.Pick(id="pack-x", repo="demo", severity="LOW", score=0.3, status="open", checkout="/x",
                          title="Off by one in the page count", kind="diff_audit")
    assert pack_loop.route(pick, routing_cfg=path).model not in {CARBON, FABLE}
    (tmp_path / "samples").symlink_to(path.parent / "samples")
    bad = tmp_path / "routing.yaml"
    bad.write_text(raw.replace("gemini/gemini-4-hydrogen", CARBON), encoding="utf-8")
    with pytest.raises(RoutingConfigError, match="last_resort models work HIGH packs only"):
        pack_loop.route(pick, routing_cfg=bad)


def test_a_failed_pack_never_drops_to_a_lower_tier_without_a_last_resort(tmp_path: Path) -> None:
    _failed_by_luna(tmp_path, "pack-1")
    with pytest.raises(NoEligibleModelError):
        route_task(parse_routing_config(_base_config()), item_id="pack-1", task_type="bug_security", tier="HIGH",
                   raw_severity="HIGH", circuit_store=tmp_path,
                   provider_usable=lambda m: m not in {"claude-opus-5-6", "gemini/gemini-4-neon", CARBON})


def test_guarded_work_never_routes_to_public_only_models() -> None:
    from dataclasses import replace

    from auditor.task_routing import ShareArm, TaskCell

    base = parse_routing_config(_base_config())
    cfg = replace(
        base,
        tasks={
            "bug_security": {
                "HIGH": TaskCell(
                    task_type="bug_security",
                    tier="HIGH",
                    salt="guarded-pub",
                    standby_pct=0.0,
                    standby=(),
                    regular_share=(
                        ShareArm(agent="free-arm", model="openrouter/demo:free", share_pct=99.0),
                        ShareArm(agent="paid-arm", model="claude-opus-5-6", share_pct=1.0),
                    ),
                ),
            },
        },
        trials=(),
        pinned={},
        last_resort=(),
    )
    for item in (f"pack-{i}" for i in range(20)):
        tr_sens = route_task(cfg, item_id=item, task_type="bug_security", tier="HIGH", sensitive=True, public_repo=True)
        assert tr_sens.model == "claude-opus-5-6"
        tr_crit = route_task(cfg, item_id=item, task_type="bug_security", tier="CRITICAL", raw_severity="CRITICAL", public_repo=True)
        assert tr_crit.model == "claude-opus-5-6"


def test_zero_weights_do_not_raise_zero_division() -> None:
    from dataclasses import replace

    from auditor.task_routing import ShareArm, TaskCell

    base = parse_routing_config(_base_config())
    cfg = replace(
        base,
        tasks={
            "bug_security": {
                "HIGH": TaskCell(
                    task_type="bug_security",
                    tier="HIGH",
                    salt="zero-w",
                    standby_pct=0.0,
                    standby=(),
                    regular_share=(
                        ShareArm(agent="arm-a", model="claude-opus-5-6", share_pct=0.0),
                        ShareArm(agent="arm-b", model="claude-sonnet-5-6", share_pct=0.0),
                    ),
                ),
            },
        },
        trials=(),
        pinned={},
        last_resort=(),
    )
    tr = route_task(cfg, item_id="pack-zero", task_type="bug_security", tier="HIGH")
    assert tr.model in {"claude-opus-5-6", "claude-sonnet-5-6"}


@pytest.mark.parametrize("twice", ["tier", "task"])
def test_a_cell_given_twice_under_two_spellings_is_refused(twice: str) -> None:
    raw = _base_config()
    tasks = raw["tasks"]
    if twice == "tier":
        tasks["bug_security"]["low"] = tasks["bug_security"]["LOW"]
    else:
        tasks["bug_security "] = tasks["bug_security"]
    with pytest.raises(RoutingConfigError, match="is given twice"):
        parse_routing_config(raw)
