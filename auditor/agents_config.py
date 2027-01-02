"""Centralized agent registry (``config/agents.yaml``) and germline routing policy (``config/routing.yaml``) (#2265).

Both YAML files and this loader sit behind the Weismann Barrier (``autonomy.POLICY_PATHS`` and
``pr_labeller.HARNESS_PATHS``): any PR changing them requires human review and may never auto-merge.

* :func:`load_agents_config` loads and validates ``config/agents.yaml``, including each agent's canonical execution
  archetype (:data:`ARCHETYPES`), six-part standing-agent contract, optional legacy underscore aliases, and optional
  runtime settings.
* :func:`canonical_agent_id` and :func:`legacy_bot_id` bridge canonical hyphenated IDs (e.g. ``red-ci-bot``) and
  legacy underscore cleanup-crew names (e.g. ``red_ci_bot``) bidirectionally.
* :func:`load_routing_config` loads and validates ``config/routing.yaml`` (``version: 1`` defaults, circuit-breaker
  thresholds, per-task/tier regular and standby shares, fixed-sample trials, and pinned chancellor models).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import yaml

from auditor import limits, profile, risk, yamlio

ARCHETYPES: tuple[str, ...] = (
    "deterministic_sweeper",
    "pr_lifecycle_worker",
    "pack_worker",
    "meta_agent",
)
TASK_TYPES: tuple[str, ...] = (
    "bug_security",
    "architecture",
    "module_cycle",
    "cortex_dedupe",
)
ROUTING_TIERS: tuple[str, ...] = ("LOW", "MEDIUM", "HIGH")
ALL_TIERS: tuple[str, ...] = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
COMMIT_POLICIES: tuple[str, ...] = ("in_family", "same_model", "none")
OVERSIGHT_MODES: tuple[str, ...] = ("same_model", "external_allowed")
EFFORTS: tuple[str, ...] = ("low", "medium", "high")
REQUIRED_PINNED: tuple[str, ...] = ("chancellor", "chancellor_prescreen")

AGENTS_CONFIG_PATH: Path | None = None  # tests point it elsewhere
ROUTING_CONFIG_PATH: Path | None = None  # tests point it elsewhere

_CANONICAL_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,59}$")
_ALIAS_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,59}$")
_CONTRACT_PARTS: dict[str, tuple[str, ...]] = {
    "responsibility": (),
    "operations": ("look_at", "ask_first"),
    "cadence": ("every_hours", "when"),
    "key_result": ("done_when", "checked_by"),
    "engagement": (),
    "term": ("until", "stop_after_failures", "spend_cap_usd"),
}
_CONTRACT_OPTIONAL: dict[str, tuple[str, ...]] = {"cadence": ("grace_hours",)}
_AGENT_KEYS = frozenset({"started", "archetype", "aliases", "runtime", *_CONTRACT_PARTS})
_RUNTIME_KEYS = frozenset({
    "enabled",
    "retry_minutes",
    "max_sessions",
    "commit_policy",
    "oversight",
    "model",
    "comment",
    "min_merged_prs",
    "recheck_days",
    "stale_days",
})
_DEFAULT_GRACE_HOURS = 6.0
_ROUTING_TOP_KEYS = frozenset({"version", "defaults", "tasks", "trials", "pinned", "last_resort"})
_DEFAULTS_KEYS = frozenset({"standby_pct", "circuit_breaker"})
_BREAKER_KEYS = frozenset({"max_consecutive_failures", "min_sample_for_rate", "min_resolve_rate", "trip_on_harm"})
_TIER_POLICY_KEYS = frozenset({"salt", "standby_pct", "regular_share", "standby"})
_TRIAL_KEYS = frozenset({"name", "tier", "sample", "start", "note", "arms"})
_ARM_KEYS = frozenset({"agent", "model", "share_pct", "stop"})
_PINNED_KEYS = frozenset({"agent", "model", "effort"})


class AgentsConfigError(ValueError):
    """Raised when ``config/agents.yaml`` or ``config/routing.yaml`` is missing, unreadable, or invalid."""


@dataclass(frozen=True, slots=True)
class AgentRuntime:
    enabled: bool = True
    retry_minutes: int | None = None
    max_sessions: int | None = None
    commit_policy: str = ""
    oversight: str = ""
    model: str = ""
    comment: bool | None = None
    min_merged_prs: int | None = None
    recheck_days: int | None = None
    stale_days: int | None = None


@dataclass(frozen=True, slots=True)
class AgentEntry:
    id: str
    archetype: str
    started: datetime
    responsibility: str
    look_at: str
    ask_first: str
    every_hours: float
    when: str
    grace_hours: float
    done_when: str
    checked_by: str
    engagement: str
    until: date
    stop_after_failures: int
    spend_cap_usd: float
    aliases: tuple[str, ...] = ()
    runtime: AgentRuntime | None = None

    @property
    def ends(self) -> datetime:
        """The end of the agent's last day, UTC."""
        return datetime.combine(self.until + timedelta(days=1), time(), UTC)


@dataclass(frozen=True, slots=True)
class AgentsConfig:
    agents: dict[str, AgentEntry]
    aliases: dict[str, str]
    canonical_to_legacy: dict[str, str]

    def resolve(self, name: str) -> AgentEntry:
        """Look up an agent by canonical hyphenated ID or legacy alias."""
        canonical = self.aliases.get(name, name)
        if canonical not in self.agents:
            raise KeyError(f"unknown agent {name!r} (have: {', '.join(self.agents) or 'none'})")
        return self.agents[canonical]

    def by_archetype(self, archetype: str) -> dict[str, AgentEntry]:
        """Return all agents matching canonical execution *archetype*."""
        if archetype not in ARCHETYPES:
            raise ValueError(f"unknown archetype {archetype!r}; expected one of {', '.join(ARCHETYPES)}")
        return {aid: entry for aid, entry in self.agents.items() if entry.archetype == archetype}


@dataclass(frozen=True, slots=True)
class CircuitBreakerConfig:
    max_consecutive_failures: int
    min_sample_for_rate: int
    min_resolve_rate: float
    trip_on_harm: bool


@dataclass(frozen=True, slots=True)
class RoutingDefaults:
    standby_pct: dict[str, float]
    circuit_breaker: CircuitBreakerConfig


@dataclass(frozen=True, slots=True)
class RoutingArm:
    agent: str
    model: str
    share_pct: float | None = None
    stop: date | None = None


@dataclass(frozen=True, slots=True)
class TierRoutingPolicy:
    salt: str
    standby_pct: float
    regular_share: tuple[RoutingArm, ...]
    standby: tuple[RoutingArm, ...]


@dataclass(frozen=True, slots=True)
class TrialConfig:
    name: str
    tier: str
    sample: str
    arms: tuple[RoutingArm, ...]
    start: date | None = None
    note: str = ""


@dataclass(frozen=True, slots=True)
class PinnedModel:
    agent: str
    model: str
    effort: str


@dataclass(frozen=True, slots=True)
class RoutingConfig:
    version: int
    defaults: RoutingDefaults
    tasks: dict[str, dict[str, TierRoutingPolicy]]
    trials: tuple[TrialConfig, ...]
    pinned: dict[str, PinnedModel]
    last_resort: tuple[RoutingArm, ...] = ()  # HIGH packs only, and last in line for one a lower model failed
    bug_security_subclasses: dict[str, dict[str, TierRoutingPolicy]] = field(default_factory=dict)

    def policy_for(self, task_type: str, tier: str, *, subclass: str = "") -> TierRoutingPolicy:
        """Return the routing policy for (*task_type*, *tier*), preferring an optional ``bug_security`` *subclass* cell."""
        if task_type not in self.tasks:
            raise KeyError(f"unknown task_type {task_type!r}; expected one of {', '.join(self.tasks)}")
        if task_type == "bug_security" and subclass:
            sub_tiers = self.bug_security_subclasses.get(subclass)
            if sub_tiers and tier in sub_tiers:
                return sub_tiers[tier]
        tiers = self.tasks[task_type]
        if tier not in tiers:
            raise KeyError(f"unknown routing tier {tier!r} for {task_type!r}; expected one of {', '.join(tiers)}")
        return tiers[tier]


# ── path resolution ──────────────────────────────────────────────────────────

def agents_config_file() -> Path:
    """This checkout's ``config/agents.yaml``, or the active profile's override when present."""
    if AGENTS_CONFIG_PATH is not None:
        return AGENTS_CONFIG_PATH
    return profile.config_path("agents.yaml", profile.REPO_ROOT / "config" / "agents.yaml")


def routing_config_file() -> Path:
    """This checkout's ``config/routing.yaml``, or the active profile's override when present."""
    if ROUTING_CONFIG_PATH is not None:
        return ROUTING_CONFIG_PATH
    return profile.config_path("routing.yaml", profile.REPO_ROOT / "config" / "routing.yaml")


# ── shared scalar validators ─────────────────────────────────────────────────

def _read_yaml(cfg: Path) -> Any:
    try:
        text = cfg.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise AgentsConfigError(f"{cfg}: file not found") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise AgentsConfigError(f"{cfg.name} can't be read: {exc}") from exc
    try:
        return yamlio.safe_load_unique(text)
    except yaml.YAMLError as exc:
        raise AgentsConfigError(f"{cfg.name} can't be parsed: {exc}") from exc


def _moment(value: Any, what: str) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError as exc:
            raise AgentsConfigError(f"{what} must be a date: {exc}") from exc
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime.combine(value, time(), UTC)
    raise AgentsConfigError(f"{what} must be a date, not {value!r}")


def _date(value: Any, what: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise AgentsConfigError(f"{what} must be a YYYY-MM-DD date, not {value!r}") from exc
    raise AgentsConfigError(f"{what} must be a date, not {value!r}")


def _non_empty_str(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AgentsConfigError(f"{what} must be a non-empty string")
    return value.strip()


def _number(value: Any, what: str, *, lo: float = 0.0, hi: float | None = None, strict_lo: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise AgentsConfigError(f"{what} must be a finite number, not {value!r}")
    out = float(value)
    if (out <= lo if strict_lo else out < lo) or (hi is not None and out > hi):
        bound = f"above {lo:g}" if strict_lo else f"of {lo:g} or more"
        if hi is not None:
            bound = f"between {lo:g} and {hi:g}"
        raise AgentsConfigError(f"{what} must be a number {bound}, not {value!r}")
    return out


def _whole_int(value: Any, what: str, *, lo: int = 0, hi: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < lo or (hi is not None and value > hi):
        bound = f"{lo}..{hi}" if hi is not None else f">= {lo}"
        raise AgentsConfigError(f"{what} must be an integer ({bound}), not {value!r}")
    return value


def _check_unknown(mapping: dict[Any, Any], allowed: frozenset[str], where: str) -> None:
    unknown = sorted(str(k) for k in set(mapping) - allowed)
    if unknown:
        raise AgentsConfigError(f"{where}: unknown key(s): {', '.join(unknown)}")


# ── config/agents.yaml parsing ───────────────────────────────────────────────

def _parse_runtime(raw: Any, aid: str) -> AgentRuntime | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise AgentsConfigError(f"{aid}.runtime must be a mapping")
    _check_unknown(raw, _RUNTIME_KEYS, f"{aid}.runtime")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise AgentsConfigError(f"{aid}.runtime.enabled must be true or false, not {enabled!r}")
    retry_minutes = (
        _whole_int(raw["retry_minutes"], f"{aid}.runtime.retry_minutes", lo=1)
        if "retry_minutes" in raw and raw["retry_minutes"] is not None
        else None
    )
    max_sessions = (
        _whole_int(raw["max_sessions"], f"{aid}.runtime.max_sessions", lo=1)
        if "max_sessions" in raw and raw["max_sessions"] is not None
        else None
    )
    commit_policy = ""
    if "commit_policy" in raw and raw["commit_policy"] is not None:
        commit_policy = _non_empty_str(raw["commit_policy"], f"{aid}.runtime.commit_policy")
        if commit_policy not in COMMIT_POLICIES:
            raise AgentsConfigError(
                f"{aid}.runtime.commit_policy must be one of {', '.join(COMMIT_POLICIES)}, not {commit_policy!r}"
            )
    oversight = ""
    if "oversight" in raw and raw["oversight"] is not None:
        oversight = _non_empty_str(raw["oversight"], f"{aid}.runtime.oversight")
        if oversight not in OVERSIGHT_MODES:
            raise AgentsConfigError(
                f"{aid}.runtime.oversight must be one of {', '.join(OVERSIGHT_MODES)}, not {oversight!r}"
            )
    model = (
        _non_empty_str(raw["model"], f"{aid}.runtime.model")
        if "model" in raw and raw["model"] is not None
        else ""
    )
    comment = raw.get("comment")
    if comment is not None and not isinstance(comment, bool):
        raise AgentsConfigError(f"{aid}.runtime.comment must be true or false, not {comment!r}")
    min_merged_prs = (
        _whole_int(raw["min_merged_prs"], f"{aid}.runtime.min_merged_prs", lo=0)
        if "min_merged_prs" in raw and raw["min_merged_prs"] is not None
        else None
    )
    stale_days = (
        _whole_int(raw["stale_days"], f"{aid}.runtime.stale_days", lo=1)
        if "stale_days" in raw and raw["stale_days"] is not None
        else None
    )
    recheck_days = (
        _whole_int(raw["recheck_days"], f"{aid}.runtime.recheck_days", lo=1)
        if "recheck_days" in raw and raw["recheck_days"] is not None
        else None
    )
    return AgentRuntime(
        enabled=enabled,
        retry_minutes=retry_minutes,
        max_sessions=max_sessions,
        commit_policy=commit_policy,
        oversight=oversight,
        model=model,
        comment=comment,
        min_merged_prs=min_merged_prs,
        recheck_days=recheck_days,
        stale_days=stale_days,
    )


def _parse_aliases(raw: Any, aid: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise AgentsConfigError(f"{aid}.aliases must be a list of strings")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not _ALIAS_ID.fullmatch(item):
            raise AgentsConfigError(f"{aid}.aliases contains invalid alias {item!r}")
        if item == aid:
            raise AgentsConfigError(f"{aid}.aliases must not repeat canonical id {aid!r}")
        if item in out:
            raise AgentsConfigError(f"{aid}.aliases duplicates {item!r}")
        out.append(item)
    return tuple(out)


def _parse_agent(aid: Any, raw: Any) -> AgentEntry:
    if not isinstance(aid, str) or not _CANONICAL_ID.fullmatch(aid):
        raise AgentsConfigError(f"agent id {aid!r} must be lowercase letters, digits and dashes")
    if not isinstance(raw, dict):
        raise AgentsConfigError(f"{aid}: entry must be a mapping")
    _check_unknown(raw, _AGENT_KEYS, aid)

    archetype = _non_empty_str(raw.get("archetype"), f"{aid}.archetype")
    if archetype not in ARCHETYPES:
        raise AgentsConfigError(f"{aid}.archetype must be one of {', '.join(ARCHETYPES)}, not {archetype!r}")

    flat: dict[str, Any] = {}
    for part, keys in _CONTRACT_PARTS.items():
        val = raw.get(part)
        if not keys:
            flat[part] = val
            continue
        if not isinstance(val, dict):
            raise AgentsConfigError(f"{aid}.{part} must be a mapping with {', '.join(keys)}")
        _check_unknown(val, frozenset(keys) | frozenset(_CONTRACT_OPTIONAL.get(part, ())), f"{aid}.{part}")
        for key in keys:
            flat[key] = val.get(key)

    for key in ("responsibility", "look_at", "ask_first", "when", "done_when", "checked_by", "engagement"):
        flat[key] = _non_empty_str(flat[key], f"{aid}.{key}")

    started = _moment(raw.get("started"), f"{aid}.started")
    until = _moment(flat["until"], f"{aid}.term.until").date()
    every_hours = _number(flat["every_hours"], f"{aid}.cadence.every_hours", lo=0.0, strict_lo=True)
    grace_raw = raw["cadence"].get("grace_hours", _DEFAULT_GRACE_HOURS)
    grace_hours = _number(grace_raw, f"{aid}.cadence.grace_hours", lo=0.0)
    spend_cap_usd = _number(flat["spend_cap_usd"], f"{aid}.term.spend_cap_usd", lo=0.0)
    stop_after_failures = _whole_int(flat["stop_after_failures"], f"{aid}.term.stop_after_failures", lo=1)

    entry = AgentEntry(
        id=aid,
        archetype=archetype,
        started=started,
        responsibility=flat["responsibility"],
        look_at=flat["look_at"],
        ask_first=flat["ask_first"],
        every_hours=every_hours,
        when=flat["when"],
        grace_hours=grace_hours,
        done_when=flat["done_when"],
        checked_by=flat["checked_by"],
        engagement=flat["engagement"],
        until=until,
        stop_after_failures=stop_after_failures,
        spend_cap_usd=spend_cap_usd,
        aliases=_parse_aliases(raw.get("aliases"), aid),
        runtime=_parse_runtime(raw.get("runtime"), aid),
    )
    if entry.ends <= entry.started:
        raise AgentsConfigError(f"{aid}: term.until is before started")
    return entry


def load_agents_config(path: str | Path | None = None) -> AgentsConfig:
    """Load and validate ``config/agents.yaml``, with this host's own spend caps over its
    (:func:`limits.agent_spend_caps`)."""
    cfg = Path(path) if path is not None else agents_config_file()
    raw = _read_yaml(cfg)
    if not isinstance(raw, dict):
        raise AgentsConfigError(f"{cfg.name}: expected a top-level mapping")
    _check_unknown(raw, frozenset({"agents"}), cfg.name)
    raw_agents = raw.get("agents")
    if not isinstance(raw_agents, dict) or not raw_agents:
        raise AgentsConfigError(f"{cfg.name}: needs a non-empty mapping under `agents`")

    agents: dict[str, AgentEntry] = {}
    aliases: dict[str, str] = {}
    canonical_to_legacy: dict[str, str] = {}
    for aid, body in raw_agents.items():
        entry = _parse_agent(aid, body)
        agents[entry.id] = entry
    try:
        caps = limits.agent_spend_caps({aid: a.spend_cap_usd for aid, a in agents.items()})
    except limits.LimitsError as exc:
        raise AgentsConfigError(str(exc)) from exc
    agents = {aid: replace(a, spend_cap_usd=caps[aid]) for aid, a in agents.items()}

    for entry in agents.values():
        for alias in entry.aliases:
            if alias in agents:
                raise AgentsConfigError(f"{cfg.name}: alias {alias!r} on {entry.id!r} collides with canonical agent id")
            if alias in aliases:
                raise AgentsConfigError(
                    f"{cfg.name}: alias {alias!r} is claimed by both {aliases[alias]!r} and {entry.id!r}"
                )
            aliases[alias] = entry.id
        if entry.aliases:
            canonical_to_legacy[entry.id] = entry.aliases[0]
    return AgentsConfig(agents=agents, aliases=aliases, canonical_to_legacy=canonical_to_legacy)


def _try_load_agents(path: str | Path | None = None) -> AgentsConfig | None:
    cfg = Path(path) if path is not None else agents_config_file()
    if not cfg.exists():
        return None
    return load_agents_config(cfg)


def canonical_agent_id(name: str, *, path: str | Path | None = None) -> str:
    """Resolve *name* (canonical hyphenated ID or legacy underscore alias) to its canonical hyphenated ID."""
    text = name.strip()
    if not text:
        raise ValueError("agent name must be non-empty")
    loaded = _try_load_agents(path)
    if loaded is not None:
        if text in loaded.agents:
            return text
        if text in loaded.aliases:
            return loaded.aliases[text]
    return text.replace("_", "-")


def legacy_bot_id(name: str, *, path: str | Path | None = None) -> str:
    """Resolve *name* (canonical hyphenated ID or legacy underscore alias) to its legacy underscore bot ID."""
    text = name.strip()
    if not text:
        raise ValueError("agent name must be non-empty")
    loaded = _try_load_agents(path)
    if loaded is not None:
        if text in loaded.aliases:
            return text
        if text in loaded.canonical_to_legacy:
            return loaded.canonical_to_legacy[text]
    return text.replace("-", "_")


# ── config/routing.yaml parsing ──────────────────────────────────────────────

def _parse_arm(raw: Any, where: str, *, require_share: bool) -> RoutingArm:
    if not isinstance(raw, dict):
        raise AgentsConfigError(f"{where}: arm must be a mapping")
    _check_unknown(raw, _ARM_KEYS, where)
    agent = _non_empty_str(raw.get("agent"), f"{where}.agent")
    model = _non_empty_str(raw.get("model"), f"{where}.model")
    share_pct: float | None = None
    if require_share:
        if "share_pct" not in raw:
            raise AgentsConfigError(f"{where}: missing share_pct")
        share_pct = _number(raw["share_pct"], f"{where}.share_pct", lo=0.0, hi=100.0, strict_lo=True)
    elif "share_pct" in raw and raw["share_pct"] is not None:
        share_pct = _number(raw["share_pct"], f"{where}.share_pct", lo=0.0, hi=100.0, strict_lo=True)
    stop = _date(raw["stop"], f"{where}.stop") if "stop" in raw and raw["stop"] is not None else None
    return RoutingArm(agent=agent, model=model, share_pct=share_pct, stop=stop)


def _parse_arm_pool(raw: Any, where: str, *, allow_empty: bool) -> tuple[RoutingArm, ...]:
    if not isinstance(raw, list):
        raise AgentsConfigError(f"{where}: must be a list of arms")
    if not raw:
        if allow_empty:
            return ()
        raise AgentsConfigError(f"{where}: must contain at least one arm")
    arms = tuple(_parse_arm(item, f"{where}[{idx}]", require_share=True) for idx, item in enumerate(raw))
    seen: set[tuple[str, str]] = set()
    for arm in arms:
        pair = (arm.agent, arm.model)
        if pair in seen:
            raise AgentsConfigError(f"{where}: duplicate arm ({arm.agent}, {arm.model})")
        seen.add(pair)
    total = sum(arm.share_pct or 0.0 for arm in arms)
    if not math.isclose(total, 100.0, abs_tol=1e-6):
        raise AgentsConfigError(f"{where}: share_pct values must sum to 100, got {total:g}")
    return arms


def _parse_defaults(raw: Any) -> RoutingDefaults:
    if not isinstance(raw, dict):
        raise AgentsConfigError("defaults: must be a mapping")
    _check_unknown(raw, _DEFAULTS_KEYS, "defaults")

    standby_raw = raw.get("standby_pct")
    if not isinstance(standby_raw, dict):
        raise AgentsConfigError("defaults.standby_pct: must be a mapping")
    _check_unknown(standby_raw, frozenset(ALL_TIERS), "defaults.standby_pct")
    standby_pct: dict[str, float] = {}
    for tier in ALL_TIERS:
        if tier not in standby_raw:
            raise AgentsConfigError(f"defaults.standby_pct: missing tier {tier}")
        standby_pct[tier] = _number(standby_raw[tier], f"defaults.standby_pct.{tier}", lo=0.0, hi=100.0)
    if standby_pct["CRITICAL"] != 0.0:
        raise AgentsConfigError("defaults.standby_pct.CRITICAL must be 0")

    cb_raw = raw.get("circuit_breaker")
    if not isinstance(cb_raw, dict):
        raise AgentsConfigError("defaults.circuit_breaker: must be a mapping")
    _check_unknown(cb_raw, _BREAKER_KEYS, "defaults.circuit_breaker")
    trip_on_harm = cb_raw.get("trip_on_harm")
    if not isinstance(trip_on_harm, bool):
        raise AgentsConfigError(f"defaults.circuit_breaker.trip_on_harm must be true or false, not {trip_on_harm!r}")
    breaker = CircuitBreakerConfig(
        max_consecutive_failures=_whole_int(
            cb_raw.get("max_consecutive_failures"), "defaults.circuit_breaker.max_consecutive_failures", lo=1
        ),
        min_sample_for_rate=_whole_int(
            cb_raw.get("min_sample_for_rate"), "defaults.circuit_breaker.min_sample_for_rate", lo=1
        ),
        min_resolve_rate=_number(
            cb_raw.get("min_resolve_rate"), "defaults.circuit_breaker.min_resolve_rate", lo=0.0, hi=1.0
        ),
        trip_on_harm=trip_on_harm,
    )
    return RoutingDefaults(standby_pct=standby_pct, circuit_breaker=breaker)


def _parse_tier_policy(raw: Any, where: str) -> TierRoutingPolicy:
    if not isinstance(raw, dict):
        raise AgentsConfigError(f"{where}: must be a mapping")
    _check_unknown(raw, _TIER_POLICY_KEYS, where)
    salt = _non_empty_str(raw.get("salt"), f"{where}.salt")
    standby_pct = _number(raw.get("standby_pct"), f"{where}.standby_pct", lo=0.0, hi=100.0)
    regular_share = _parse_arm_pool(raw.get("regular_share"), f"{where}.regular_share", allow_empty=False)
    standby = _parse_arm_pool(raw.get("standby"), f"{where}.standby", allow_empty=(standby_pct == 0.0))
    return TierRoutingPolicy(salt=salt, standby_pct=standby_pct, regular_share=regular_share, standby=standby)


def _parse_bug_security_subclasses(raw: Any) -> dict[str, dict[str, TierRoutingPolicy]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise AgentsConfigError("tasks.bug_security.subclasses: must be a mapping")
    _check_unknown(raw, frozenset(risk.BUG_SECURITY_SUBCLASSES), "tasks.bug_security.subclasses")
    out: dict[str, dict[str, TierRoutingPolicy]] = {}
    for sub_name, sub_tiers in raw.items():
        where = f"tasks.bug_security.subclasses.{sub_name}"
        if not isinstance(sub_tiers, dict) or not sub_tiers:
            raise AgentsConfigError(f"{where}: must be a non-empty mapping of tiers")
        _check_unknown(sub_tiers, frozenset(ROUTING_TIERS), where)
        out[str(sub_name)] = {
            tier: _parse_tier_policy(sub_tiers[tier], f"{where}.{tier}")
            for tier in ROUTING_TIERS
            if tier in sub_tiers
        }
    return out


def _parse_tasks(raw: Any) -> tuple[dict[str, dict[str, TierRoutingPolicy]], dict[str, dict[str, TierRoutingPolicy]]]:
    if not isinstance(raw, dict) or not raw:
        raise AgentsConfigError("tasks: must be a non-empty mapping")
    _check_unknown(raw, frozenset(TASK_TYPES), "tasks")
    out: dict[str, dict[str, TierRoutingPolicy]] = {}
    subclasses: dict[str, dict[str, TierRoutingPolicy]] = {}
    for task_type in TASK_TYPES:
        if task_type not in raw:
            raise AgentsConfigError(f"tasks: missing canonical task_type {task_type!r}")
        tiers_raw = raw[task_type]
        if not isinstance(tiers_raw, dict):
            raise AgentsConfigError(f"tasks.{task_type}: must be a mapping of tiers")
        allowed_keys = frozenset((*ROUTING_TIERS, "subclasses")) if task_type == "bug_security" else frozenset(ROUTING_TIERS)
        _check_unknown(tiers_raw, allowed_keys, f"tasks.{task_type}")
        tier_map: dict[str, TierRoutingPolicy] = {}
        for tier in ROUTING_TIERS:
            if tier not in tiers_raw:
                raise AgentsConfigError(f"tasks.{task_type}: missing tier {tier}")
            tier_map[tier] = _parse_tier_policy(tiers_raw[tier], f"tasks.{task_type}.{tier}")
        out[task_type] = tier_map
        if task_type == "bug_security" and "subclasses" in tiers_raw:
            subclasses = _parse_bug_security_subclasses(tiers_raw["subclasses"])
    return out, subclasses


def _parse_trials(raw: Any) -> tuple[TrialConfig, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise AgentsConfigError("trials: must be a list")
    out: list[TrialConfig] = []
    seen_names: set[str] = set()
    for idx, item in enumerate(raw):
        where = f"trials[{idx}]"
        if not isinstance(item, dict):
            raise AgentsConfigError(f"{where}: must be a mapping")
        _check_unknown(item, _TRIAL_KEYS, where)
        name = _non_empty_str(item.get("name"), f"{where}.name")
        if not _CANONICAL_ID.fullmatch(name):
            raise AgentsConfigError(f"{where}.name {name!r} must be lowercase letters, digits and dashes")
        if name in seen_names:
            raise AgentsConfigError(f"{where}: duplicate trial name {name!r}")
        seen_names.add(name)
        tier = _non_empty_str(item.get("tier"), f"{where}.tier")
        if tier not in ROUTING_TIERS:
            raise AgentsConfigError(f"{where}.tier must be one of {', '.join(ROUTING_TIERS)}, not {tier!r}")
        sample = _non_empty_str(item.get("sample"), f"{where}.sample")
        if not sample.startswith("samples/") or not sample.endswith(".json") or ".." in Path(sample).parts:
            raise AgentsConfigError(f"{where}.sample must be a relative samples/*.json path, not {sample!r}")
        start = _date(item["start"], f"{where}.start") if "start" in item and item["start"] is not None else None
        note = str(item.get("note") or "").strip()
        arms_raw = item.get("arms")
        if not isinstance(arms_raw, list) or len(arms_raw) < 2:
            raise AgentsConfigError(f"{where}.arms: must be a list of at least 2 arms")
        arms = tuple(_parse_arm(a, f"{where}.arms[{i}]", require_share=False) for i, a in enumerate(arms_raw))
        out.append(TrialConfig(name=name, tier=tier, sample=sample, arms=arms, start=start, note=note))
    return tuple(out)


def _parse_pinned(raw: Any) -> dict[str, PinnedModel]:
    if not isinstance(raw, dict) or not raw:
        raise AgentsConfigError("pinned: must be a non-empty mapping")
    out: dict[str, PinnedModel] = {}
    for role, item in raw.items():
        role_name = _non_empty_str(role, "pinned role")
        if not isinstance(item, dict):
            raise AgentsConfigError(f"pinned.{role_name}: must be a mapping")
        _check_unknown(item, _PINNED_KEYS, f"pinned.{role_name}")
        effort = _non_empty_str(item.get("effort"), f"pinned.{role_name}.effort")
        if effort not in EFFORTS:
            raise AgentsConfigError(
                f"pinned.{role_name}.effort must be one of {', '.join(EFFORTS)}, not {effort!r}"
            )
        out[role_name] = PinnedModel(
            agent=_non_empty_str(item.get("agent"), f"pinned.{role_name}.agent"),
            model=_non_empty_str(item.get("model"), f"pinned.{role_name}.model"),
            effort=effort,
        )
    for req in REQUIRED_PINNED:
        if req not in out:
            raise AgentsConfigError(f"pinned: missing required role {req!r}")
    return out


def load_routing_config(path: str | Path | None = None) -> RoutingConfig:
    """Load and validate ``config/routing.yaml``."""
    cfg = Path(path) if path is not None else routing_config_file()
    raw = _read_yaml(cfg)
    if not isinstance(raw, dict):
        raise AgentsConfigError(f"{cfg.name}: expected a top-level mapping")
    _check_unknown(raw, _ROUTING_TOP_KEYS, cfg.name)
    version = raw.get("version")
    if isinstance(version, bool) or version != 1:
        raise AgentsConfigError(f"{cfg.name}: version must be 1, not {version!r}")
    last_raw = raw.get("last_resort") or []
    if not isinstance(last_raw, list):
        raise AgentsConfigError("last_resort: must be a list of arms")
    last_resort = tuple(_parse_arm(a, f"last_resort[{i}]", require_share=False) for i, a in enumerate(last_raw))
    tasks, subclasses = _parse_tasks(raw.get("tasks"))
    top_models = {a.model for a in last_resort}
    if top_models:
        below_arms = [
            (f"tasks.{t}.{tier}", arm.model)
            for t, tiers in tasks.items()
            for tier, pol in tiers.items()
            if tier in ("LOW", "MEDIUM")
            for arm in (*pol.regular_share, *pol.standby)
        ] + [
            (f"tasks.bug_security.subclasses.{sub}.{tier}", arm.model)
            for sub, sub_tiers in subclasses.items()
            for tier, pol in sub_tiers.items()
            if tier in ("LOW", "MEDIUM")
            for arm in (*pol.regular_share, *pol.standby)
        ]
        if bad := [f"{m} in {w}" for w, m in below_arms if m in top_models]:
            raise AgentsConfigError(f"last_resort models work HIGH packs only: {', '.join(bad)}")
    return RoutingConfig(
        version=1,
        defaults=_parse_defaults(raw.get("defaults")),
        tasks=tasks,
        trials=_parse_trials(raw.get("trials")),
        pinned=_parse_pinned(raw.get("pinned")),
        last_resort=last_resort,
        bug_security_subclasses=subclasses,
    )
