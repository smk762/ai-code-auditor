"""Centralized agent registry (config/agents.yaml), germline routing policy (config/routing.yaml),
bidirectional alias bridging, and Weismann Barrier enforcement (#2265)."""
from __future__ import annotations

import copy
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest
import yaml

from auditor import (
    agents_config,
    autonomy,
    issues_audit,
    limits,
    pack_loop,
    pr_labeller,
    pr_labels,
    pr_scanner,
    profile,
    standing_agents,
)
from auditor.agents_config import (
    ALL_TIERS,
    ARCHETYPES,
    COMMIT_POLICIES,
    EFFORTS,
    OVERSIGHT_MODES,
    REQUIRED_PINNED,
    ROUTING_TIERS,
    TASK_TYPES,
    AgentsConfigError,
    canonical_agent_id,
    legacy_bot_id,
    load_agents_config,
    load_routing_config,
)

_ZONE = re.compile(r"\b(?:UTC|GMT|[A-Za-z_]+/[A-Za-z0-9_+-]+)\b")


def _names_a_zone(when: str) -> bool:
    for name in _ZONE.findall(when):
        if name in ("UTC", "GMT"):
            return True
        try:
            ZoneInfo(name)
        except ZoneInfoNotFoundError:
            continue
        else:
            return True
    return False


def _minimal_agent(archetype: str = "meta_agent") -> dict:
    return {
        "started": "2026-12-26",
        "archetype": archetype,
        "responsibility": "Own one clear outcome.",
        "operations": {"look_at": "Read reports.", "ask_first": "Editing germline configs."},
        "cadence": {"every_hours": 24, "when": "daily at 09:00 UTC"},
        "key_result": {"done_when": "Outcome verified.", "checked_by": "pytest"},
        "engagement": "Quiet unless action is needed.",
        "term": {"until": "2027-01-31", "stop_after_failures": 3, "spend_cap_usd": 5},
    }


def test_a_checked_in_spend_cap_is_the_default_or_zero() -> None:
    """The repo is public: what a host lets an agent spend goes in its own file outside git."""
    own = {a: e.spend_cap_usd for a, e in load_agents_config().agents.items()
           if e.spend_cap_usd not in (0.0, limits.AGENT_CAP_DEFAULT)}
    assert own == {}, f"set these in {limits.LOCAL_DEFAULT.replace('limits.yaml', limits.AGENT_CAPS_FILE)} instead"


def _host_caps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setenv(limits.LOCAL_ENV, str(tmp_path / "limits.yaml"))
    (tmp_path / limits.AGENT_CAPS_FILE).write_text(text, encoding="utf-8")


def test_a_hosts_own_cap_reaches_both_loaders_and_no_line_keeps_the_default(tmp_path, monkeypatch, caplog) -> None:
    _host_caps(tmp_path, monkeypatch, "red-ci-bot: 77\nno-such-bot: 5\nmerge-bot: 0\n")
    for agents in (load_agents_config().agents, standing_agents.load()):
        assert agents["red-ci-bot"].spend_cap_usd == 77.0
        assert agents["review-bot"].spend_cap_usd == limits.AGENT_CAP_DEFAULT  # never uncapped
        assert agents["merge-bot"].spend_cap_usd == 0.0
    assert caplog.text.count("no standing agent 'no-such-bot'") == 1


@pytest.mark.parametrize("text, says", [
    ("merge-bot: 5\n", "may make no paid call"), ("red-ci-bot: .inf\n", "0 or more"), ("red-ci-bot: -1\n", "0 or more"),
    ("red-ci-bot: true\n", "0 or more"), ("red-ci-bot:\n", "0 or more"), ("- 5\n", "must be a mapping"),
    ("red-ci-bot: 5\nred-ci-bot: 500\n", "can't read"), ("red-ci-bot: [\n", "can't read"),
])
def test_a_bad_cap_file_is_refused_by_both_loaders(tmp_path, monkeypatch, text: str, says: str) -> None:
    _host_caps(tmp_path, monkeypatch, text)
    for load, error in ((load_agents_config, AgentsConfigError), (standing_agents.load, ValueError)):
        with pytest.raises(error, match=says):
            load()


def test_a_cap_file_that_is_a_broken_link_is_refused(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(limits.LOCAL_ENV, str(tmp_path / "limits.yaml"))
    (tmp_path / limits.AGENT_CAPS_FILE).symlink_to(tmp_path / "gone.yaml")
    with pytest.raises(AgentsConfigError, match="links to a file"):
        load_agents_config()


def test_checked_in_agents_yaml_loads_and_resolves_aliases() -> None:
    cfg = load_agents_config()
    assert agents_config.agents_config_file() == profile.REPO_ROOT / "config" / "agents.yaml"

    expected_archetypes = {
        "agent-box-trial": "meta_agent",
        "conflict-resolution-bot": "pr_lifecycle_worker",
        "red-ci-bot": "pr_lifecycle_worker",
        "review-bot": "pr_lifecycle_worker",
        "merge-bot": "deterministic_sweeper",
        "issues-audit-bot": "meta_agent",
        "memory-audit": "meta_agent",
        "evidence-sweeper": "deterministic_sweeper",
        "dependency-sweeper": "deterministic_sweeper",
        "pack-loop": "pack_worker",
        "eval-bot": "meta_agent",
        "chancellor": "meta_agent",
        "dragonhound-seo": "meta_agent",
    }
    assert set(expected_archetypes) <= set(cfg.agents)
    for aid, want_archetype in expected_archetypes.items():
        entry = cfg.agents[aid]
        assert entry.archetype == want_archetype
        assert entry.ends > entry.started
        assert _names_a_zone(entry.when), f"{aid}.cadence.when lacks a timezone: {entry.when!r}"

    for sweeper_id in ("merge-bot", "evidence-sweeper", "dependency-sweeper"):
        assert cfg.agents[sweeper_id].spend_cap_usd == 0.0

    # Verify PR lifecycle worker runtime policies and review-bot oversight.
    for worker_id in ("conflict-resolution-bot", "red-ci-bot", "review-bot"):
        rt = cfg.agents[worker_id].runtime
        assert rt is not None
        assert rt.commit_policy == "in_family"
        assert rt.retry_minutes == 30 and rt.max_sessions == 2
    assert cfg.agents["review-bot"].runtime is not None
    assert cfg.agents["review-bot"].runtime.oversight == "external_allowed"

    # Verify issues-audit-bot runtime fields.
    ia_rt = cfg.agents["issues-audit-bot"].runtime
    assert ia_rt is not None
    assert (ia_rt.model, ia_rt.comment, ia_rt.min_merged_prs, ia_rt.recheck_days) == (
        "claude-sonnet-5-5",
        False,
        10,
        7,
    )

    # Verify bidirectional alias resolution for all 5 legacy underscore bots.
    pairs = [
        ("conflict-resolution-bot", "conflict_resolution_bot"),
        ("red-ci-bot", "red_ci_bot"),
        ("review-bot", "review_bot"),
        ("merge-bot", "merge_bot"),
        ("issues-audit-bot", "issues_audit_bot"),
    ]
    for canonical, legacy in pairs:
        assert canonical_agent_id(legacy) == canonical
        assert canonical_agent_id(canonical) == canonical
        assert legacy_bot_id(canonical) == legacy
        assert legacy_bot_id(legacy) == legacy
        assert cfg.resolve(legacy).id == canonical
        assert cfg.resolve(canonical).id == canonical

    # Unlisted names normalize cleanly.
    assert canonical_agent_id("custom_worker") == "custom-worker"
    assert legacy_bot_id("custom-worker") == "custom_worker"

    # Archetype queries cover all 4 canonical archetypes.
    for archetype in ARCHETYPES:
        grouped = cfg.by_archetype(archetype)
        assert grouped and all(e.archetype == archetype for e in grouped.values())

    # Bridge verification: standing_agents.load() reads config/agents.yaml seamlessly.
    assert standing_agents.config_file() == profile.REPO_ROOT / "config" / "agents.yaml"
    loaded_standing = standing_agents.load()
    assert set(expected_archetypes) <= set(loaded_standing)

    # Bridge verification: pr_scanner.bot() accepts both underscore and hyphenated IDs.
    for canonical, legacy in pairs:
        b_legacy = pr_scanner.bot(legacy)
        b_canon = pr_scanner.bot(canonical)
        assert b_legacy == b_canon
        assert b_legacy.name == legacy
        assert b_legacy.agent_id == canonical
        assert b_legacy.retry >= timedelta(minutes=15)


def test_checked_in_routing_yaml_loads_and_validates() -> None:
    cfg = load_routing_config()
    assert agents_config.routing_config_file() == profile.REPO_ROOT / "config" / "routing.yaml"
    assert cfg.version == 1
    assert cfg.defaults.standby_pct == {"LOW": 15.0, "MEDIUM": 15.0, "HIGH": 10.0, "CRITICAL": 0.0}
    assert set(cfg.defaults.standby_pct) == set(ALL_TIERS)
    cb = cfg.defaults.circuit_breaker
    assert (cb.max_consecutive_failures, cb.min_sample_for_rate, cb.min_resolve_rate, cb.trip_on_harm) == (
        3,
        10,
        0.25,
        True,
    )

    assert set(cfg.tasks) == set(TASK_TYPES)
    for task_type in TASK_TYPES:
        assert set(cfg.tasks[task_type]) == set(ROUTING_TIERS)
        for tier in ROUTING_TIERS:
            policy = cfg.policy_for(task_type, tier)
            assert policy.salt
            assert policy.standby_pct == cfg.defaults.standby_pct[tier]
            assert sum(a.share_pct or 0.0 for a in policy.regular_share) == pytest.approx(100.0)
            assert sum(a.share_pct or 0.0 for a in policy.standby) == pytest.approx(100.0)

    # Fixed-sample trials point to real sample files beside config/routing.yaml.
    assert len(cfg.trials) >= 3
    for trial in cfg.trials:
        assert trial.tier in ROUTING_TIERS
        assert (profile.REPO_ROOT / "config" / trial.sample).is_file()
        assert len(trial.arms) >= 2
        if trial.start is not None:
            assert isinstance(trial.start, date)

    # Pinned chancellor models.
    assert set(REQUIRED_PINNED) <= set(cfg.pinned)
    assert cfg.pinned["chancellor"].agent == "claude-code:claude-opus-5.6"
    assert cfg.pinned["chancellor"].model == "claude-opus-5-6"
    assert cfg.pinned["chancellor"].effort == "high"
    assert cfg.pinned["chancellor_prescreen"].agent == "claude-code:claude-haiku-5.5"
    assert cfg.pinned["chancellor_prescreen"].model == "claude-haiku-5-5"
    assert cfg.pinned["chancellor_prescreen"].effort == "low"
    assert all(m.effort in EFFORTS for m in cfg.pinned.values())


@pytest.mark.parametrize(
    "path",
    [
        "agents.yaml",
        "config/agents.yaml",
        "profiles/acme/agents.yaml",
        "routing.yaml",
        "config/routing.yaml",
        "profiles/acme/routing.yaml",
        "auditor/agents_config.py",
    ],
)
def test_weismann_barrier_protects_germline_configs_and_loader(path: str) -> None:
    """Any PR touching config/agents.yaml, config/routing.yaml, or auditor/agents_config.py is merge policy
    and carries the touches-harness label."""
    reason = autonomy.policy_reason([path])
    assert reason, f"{path} must be protected by autonomy.POLICY_PATHS"
    labels = pr_labeller.sensitive([path], "chore: adjust routing")
    assert pr_labels.TOUCHES_HARNESS in labels, f"{path} must earn {pr_labels.TOUCHES_HARNESS}"


@pytest.mark.parametrize("rel", ["config/agents.yaml", "config/routing.yaml", "auditor/agents_config.py"])
def test_weismann_barrier_blocks_pack_loop_autonomous_edits(rel: str) -> None:
    """pack_loop.person_only() refuses packs targeting germline configs or their loader."""
    assert pack_loop.person_only({"file_path": f"/host/r/{rel}"}), f"{rel} must be blocked by person_packs.HARNESS_PATHS"


def test_agents_config_rejects_invalid_entries(tmp_path: Path) -> None:
    assert COMMIT_POLICIES and OVERSIGHT_MODES
    with pytest.raises(AgentsConfigError, match="file not found"):
        load_agents_config(tmp_path / "missing.yaml")

    bad_dup = tmp_path / "dup.yaml"
    bad_dup.write_text("agents:\n  a: {}\n  a: {}\n", encoding="utf-8")
    with pytest.raises(AgentsConfigError, match="twice"):
        load_agents_config(bad_dup)

    def write_agents(agents: dict) -> Path:
        p = tmp_path / "agents.yaml"
        p.write_text(yaml.safe_dump({"agents": agents}), encoding="utf-8")
        return p

    # Unknown archetype.
    bad_arch = _minimal_agent("not_an_archetype")
    with pytest.raises(AgentsConfigError, match="archetype"):
        load_agents_config(write_agents({"demo-bot": bad_arch}))

    # Unknown runtime commit_policy / oversight / key.
    bad_cp = {**_minimal_agent("pr_lifecycle_worker"), "runtime": {"commit_policy": "yolo"}}
    with pytest.raises(AgentsConfigError, match="commit_policy"):
        load_agents_config(write_agents({"demo-bot": bad_cp}))

    bad_ov = {**_minimal_agent("pr_lifecycle_worker"), "runtime": {"oversight": "anyone"}}
    with pytest.raises(AgentsConfigError, match="oversight"):
        load_agents_config(write_agents({"demo-bot": bad_ov}))

    bad_rt_key = {**_minimal_agent("pr_lifecycle_worker"), "runtime": {"mystery": 1}}
    with pytest.raises(AgentsConfigError, match="unknown key"):
        load_agents_config(write_agents({"demo-bot": bad_rt_key}))

    # Alias colliding with another canonical agent ID or claimed twice.
    with pytest.raises(AgentsConfigError, match="collides"):
        load_agents_config(
            write_agents(
                {
                    "alpha-bot": {**_minimal_agent(), "aliases": ["beta-bot"]},
                    "beta-bot": _minimal_agent(),
                }
            )
        )
    with pytest.raises(AgentsConfigError, match="claimed by both"):
        load_agents_config(
            write_agents(
                {
                    "alpha-bot": {**_minimal_agent(), "aliases": ["shared_bot"]},
                    "beta-bot": {**_minimal_agent(), "aliases": ["shared_bot"]},
                }
            )
        )

    # Term ending before started.
    bad_term = _minimal_agent()
    bad_term["term"]["until"] = "2026-12-01"
    with pytest.raises(AgentsConfigError, match="before started"):
        load_agents_config(write_agents({"demo-bot": bad_term}))

    # Runtime validation errors for helper lookups.
    cfg = load_agents_config()
    with pytest.raises(KeyError, match="unknown agent"):
        cfg.resolve("does-not-exist")
    with pytest.raises(ValueError, match="unknown archetype"):
        cfg.by_archetype("nope")
    with pytest.raises(ValueError, match="non-empty"):
        canonical_agent_id("   ")
    with pytest.raises(ValueError, match="non-empty"):
        legacy_bot_id("")


def test_routing_config_rejects_invalid_entries(tmp_path: Path) -> None:
    with pytest.raises(AgentsConfigError, match="file not found"):
        load_routing_config(tmp_path / "missing-routing.yaml")

    base = yaml.safe_load((profile.REPO_ROOT / "config" / "routing.yaml").read_text(encoding="utf-8"))

    def write_routing(doc: dict) -> Path:
        p = tmp_path / "routing.yaml"
        p.write_text(yaml.safe_dump(doc), encoding="utf-8")
        return p

    # Bad version.
    bad_ver = copy.deepcopy(base)
    bad_ver["version"] = 2
    with pytest.raises(AgentsConfigError, match="version must be 1"):
        load_routing_config(write_routing(bad_ver))

    # Non-zero CRITICAL standby_pct.
    bad_crit = copy.deepcopy(base)
    bad_crit["defaults"]["standby_pct"]["CRITICAL"] = 5
    with pytest.raises(AgentsConfigError, match="CRITICAL must be 0"):
        load_routing_config(write_routing(bad_crit))

    # Share_pct not summing to 100.
    bad_sum = copy.deepcopy(base)
    bad_sum["tasks"]["bug_security"]["LOW"]["regular_share"][0]["share_pct"] = 50
    with pytest.raises(AgentsConfigError, match="sum to 100"):
        load_routing_config(write_routing(bad_sum))

    # Empty standby pool when standby_pct > 0.
    bad_standby = copy.deepcopy(base)
    bad_standby["tasks"]["bug_security"]["LOW"]["standby"] = []
    with pytest.raises(AgentsConfigError, match="at least one arm"):
        load_routing_config(write_routing(bad_standby))

    # Path traversal in trial sample.
    bad_sample = copy.deepcopy(base)
    bad_sample["trials"][0]["sample"] = "samples/../escape.json"
    with pytest.raises(AgentsConfigError, match=r"samples/\*\.json"):
        load_routing_config(write_routing(bad_sample))

    # Missing required pinned role.
    bad_pinned = copy.deepcopy(base)
    del bad_pinned["pinned"]["chancellor"]
    with pytest.raises(AgentsConfigError, match="missing required role 'chancellor'"):
        load_routing_config(write_routing(bad_pinned))

    # Duplicate key rejected by safe_load_unique.
    dup = tmp_path / "dup-routing.yaml"
    dup.write_text("version: 1\nversion: 1\n", encoding="utf-8")
    with pytest.raises(AgentsConfigError, match="twice"):
        load_routing_config(dup)

    # policy_for rejects unknown task_type and tier.
    loaded = load_routing_config()
    with pytest.raises(KeyError, match="unknown task_type"):
        loaded.policy_for("unknown_task", "LOW")
    with pytest.raises(KeyError, match="unknown routing tier"):
        loaded.policy_for("bug_security", "CRITICAL")


def test_profile_isolation_and_pr_scanner_agents_yaml_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "agents.yaml" in profile.REPO_SET_FILES

    # A profile without agents.yaml gets zero jobs and never leaks suite config/agents.yaml.
    prof_dir = tmp_path / "profile-empty"
    prof_dir.mkdir()
    monkeypatch.setattr(profile, "active", lambda: SimpleNamespace(dir=prof_dir))
    assert agents_config.agents_config_file() == prof_dir / "agents.yaml"
    with pytest.raises(AgentsConfigError, match="file not found"):
        load_agents_config()
    assert standing_agents.config_file() == prof_dir / "agents.yaml"
    assert standing_agents.load() == {}

    # A profile with its own agents.yaml reads only its own jobs.
    own_agents = prof_dir / "agents.yaml"
    own_agents.write_text(yaml.safe_dump({"agents": {"prof-bot": _minimal_agent()}}), encoding="utf-8")
    assert agents_config.agents_config_file() == own_agents
    assert list(load_agents_config().agents) == ["prof-bot"]
    assert standing_agents.config_file() == own_agents
    assert list(standing_agents.load()) == ["prof-bot"]

    # pr_scanner.bot() also reads an explicit agents.yaml path cleanly and rejects missing runtime blocks.
    monkeypatch.undo()
    custom_agents = tmp_path / "custom-agents.yaml"
    red_entry = {
        **_minimal_agent("pr_lifecycle_worker"),
        "aliases": ["red_ci_bot"],
        "runtime": {"enabled": False, "retry_minutes": 45, "max_sessions": 1, "commit_policy": "in_family"},
    }
    custom_agents.write_text(yaml.safe_dump({"agents": {"red-ci-bot": red_entry}}), encoding="utf-8")
    parsed = pr_scanner.bot("red_ci_bot", custom_agents)
    assert (parsed.name, parsed.enabled, parsed.retry, parsed.max_sessions) == (
        "red_ci_bot",
        False,
        timedelta(minutes=45),
        1,
    )
    assert pr_scanner.bot("red-ci-bot", custom_agents) == parsed

    # Monkeypatching AGENTS_CONFIG_PATH and ROUTING_CONFIG_PATH redirects the default loaders.
    monkeypatch.setattr(agents_config, "AGENTS_CONFIG_PATH", custom_agents)
    assert agents_config.agents_config_file() == custom_agents
    assert load_agents_config().agents["red-ci-bot"].runtime is not None

    custom_routing = tmp_path / "custom-routing.yaml"
    custom_routing.write_text((profile.REPO_ROOT / "config" / "routing.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(agents_config, "ROUTING_CONFIG_PATH", custom_routing)
    assert agents_config.routing_config_file() == custom_routing
    assert load_routing_config().version == 1
    assert datetime(2026, 12, 26, tzinfo=UTC) < load_agents_config().agents["red-ci-bot"].ends


def test_issues_audit_settings_reads_agents_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Default call reads config/agents.yaml.
    shipped = issues_audit.settings()
    assert (shipped.model, shipped.comment, shipped.min_merged_prs, shipped.recheck) == (
        "claude-sonnet-5-5",
        False,
        10,
        timedelta(days=7),
    )

    # Custom agents.yaml overrides issues_audit.settings().
    custom_agents = tmp_path / "agents.yaml"
    ia_entry = {
        **_minimal_agent("meta_agent"),
        "aliases": ["issues_audit_bot"],
        "runtime": {
            "enabled": True,
            "retry_minutes": 1200,
            "max_sessions": 1,
            "model": "claude-opus-5-6",
            "comment": True,
            "min_merged_prs": 4,
            "recheck_days": 3,
        },
    }
    custom_agents.write_text(yaml.safe_dump({"agents": {"issues-audit-bot": ia_entry}}), encoding="utf-8")
    from_path = issues_audit.settings(custom_agents)
    assert (from_path.model, from_path.comment, from_path.min_merged_prs, from_path.recheck) == (
        "claude-opus-5-6",
        True,
        4,
        timedelta(days=3),
    )
    monkeypatch.setattr(agents_config, "AGENTS_CONFIG_PATH", custom_agents)
    assert issues_audit.settings() == from_path

    # Without the file there are no settings: nothing else is read in its place.
    monkeypatch.setattr(agents_config, "AGENTS_CONFIG_PATH", tmp_path / "missing-agents.yaml")
    with pytest.raises(ValueError, match="file not found"):
        issues_audit.settings()
    with pytest.raises(ValueError, match="file not found"):
        pr_scanner.bot("red_ci_bot")


@pytest.mark.parametrize("bad_retry", [None, 0, -5, 1.5, "5", True])
def test_pr_scanner_bot_rejects_invalid_retry_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_retry: object
) -> None:
    custom_agents = tmp_path / "custom-agents.yaml"
    red_entry = {
        **_minimal_agent("pr_lifecycle_worker"),
        "aliases": ["red_ci_bot"],
        "runtime": {"enabled": True, "retry_minutes": 10, "max_sessions": 1, "commit_policy": "in_family"},
    }
    custom_agents.write_text(yaml.safe_dump({"agents": {"red-ci-bot": red_entry}}), encoding="utf-8")
    bad_entry = SimpleNamespace(runtime=SimpleNamespace(enabled=True, retry_minutes=bad_retry, max_sessions=1))

    class _FakeCfg:
        def resolve(self, _name: str) -> object:
            return bad_entry

    monkeypatch.setattr(agents_config, "load_agents_config", lambda _path: _FakeCfg())
    with pytest.raises(ValueError, match="retry_minutes must be a whole number from 1"):
        pr_scanner.bot("red_ci_bot", custom_agents)


def test_nothing_names_the_two_files_agents_yaml_replaced() -> None:
    """``enabled: false`` in either did nothing once ``config/agents.yaml`` existed, while messages still sent people
    there. CHANGELOG.md keeps its history."""
    root, old = profile.REPO_ROOT, re.compile(r"cleanup_crew\.yaml|standing_agents\.yaml")
    assert not [p.name for p in (root / "config").iterdir() if old.fullmatch(p.name)]
    files = [root / "cli.py", root / "INVARIANTS.md", root / "README.md"]
    for top in ("auditor", "conductor", "pipelines", "config", "docs", "contrib", "scripts", "web/src"):
        files += [p for p in (root / top).rglob("*") if p.suffix in {".py", ".md", ".yaml", ".sh", ".service", ".timer",
                                                                      ".ts", ".tsx"}]
    assert len(files) > 100
    assert [str(p.relative_to(root)) for p in files if old.search(p.read_text(encoding="utf-8"))] == []
