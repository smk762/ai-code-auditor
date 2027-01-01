"""Proving-ground ``task_type x severity`` router, ``PUBLIC_ONLY``-safe failover, and downward-only circuit breakers.

Routes pack work through a deterministic four-step ladder declared in ``config/routing.yaml`` (or a caller-supplied
mapping / path):

1. **Sensitive / ``CRITICAL`` guard** — ``raw_severity == "CRITICAL"`` or ``sensitive=True`` forces ``standby_pct = 0``
   and skips trials so unproven standby challengers never receive critical or sensitive work. If the requested cell's
   ``regular_share`` has no eligible candidate, failover climbs to the highest-tier approved non-``PUBLIC_ONLY``
   regular-share model.
2. **Fixed-sample ``trial`` check** — active trials matching ``(task_type, tier)`` whose sample contains ``item_id``
   deal deterministically by ``sha256("<salt>:<item_id>") mod len(arms)``. If the dealt arm is held (stopped,
   ``PUBLIC_ONLY`` on a private repo, outside model without opt-in, tripped circuit breaker, or provider unavailable),
   the item falls through to the proving-ground / regular-share split.
3. **Eligibility filter** — enforces ``auditor.model_scope`` (``PUBLIC_ONLY`` / ``:free`` blocked when
   ``public_repo=False``; outside models blocked when ``allow_outside_models=False``), arm ``stop`` dates, tripped
   circuit breakers, and live ``provider_usable(model)`` health checks.
4. **Proving-ground (``standby``) vs ``regular_share`` split** — ``sha256("<salt>:<item_id>") mod 10000`` places the
   item in ``[0, 10000)``. Points below ``standby_pct * 100`` deal across eligible ``standby`` challengers by
   ``weight``; if no standby challenger is eligible, the item rolls back to ``regular_share`` so 0% capacity is wasted.
   ``regular_share`` deals proportionally by ``share_pct`` and renormalizes across remaining eligible providers when
   the primary hashed model is unavailable or ineligible, recording ``fallback_from``.

Circuit breakers (:class:`CircuitBreakerStore`) persist atomically to ``<output_dir>/routing_circuit.json`` under an
exclusive file lock and enforce a strict Weismann (downward-only) invariant: automated evaluation may trip a breaker,
never untrip one. Only :func:`human_reset_breaker` with an explicit human reason (>= 10 characters) clears a trip.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from argus_cortex.fs import safe_join
from argus_cortex.timestamps import utc_now_iso

from auditor import hash_deal, model_scope, pre_escalation, risk, yamlio
from auditor.fsutil import atomic_write_text
from auditor.providers import is_free_variant, provider_of

CONFIG_PATH = "config/routing.yaml"
ROUTING_CONFIG_ENV = "AI_AUDIT_ROUTING_CONFIG"
CIRCUIT_STATE_NAME = "routing_circuit.json"
MIN_HUMAN_RESET_REASON_LEN = 10

TASK_TYPES: tuple[str, ...] = ("bug_security", "architecture", "module_cycle", "cortex_dedupe")
BUG_SECURITY_SUBCLASSES: tuple[str, ...] = risk.BUG_SECURITY_SUBCLASSES
classify_bug_security_subclass = risk.classify_bug_security_subclass
ROUTING_TIERS: tuple[str, ...] = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
_FALLBACK_TIER_ORDER: tuple[str, ...] = ("CRITICAL", "HIGH", "MEDIUM", "LOW")

_MODULE_CYCLE_TOKENS = frozenset({"module_cycle", "private_import", "structure"})
_CORTEX_DEDUPE_TOKENS = frozenset({"extraction", "cortex_copy", "shared_helper", "duplicate_logic"})
_ARCHITECTURE_TOKENS = frozenset({"architecture"})

_DEFAULT_STANDBY_PCT: dict[str, float] = {"LOW": 15.0, "MEDIUM": 15.0, "HIGH": 10.0, "CRITICAL": 0.0}

PoolName = Literal["trial", "standby", "regular_share", "pinned"]
CircuitStatus = Literal["closed", "tripped"]


BELOW_HIGH_TIERS = ("MEDIUM", "LOW")


class RoutingConfigError(ValueError):
    """``config/routing.yaml`` (or a routing mapping) failed schema validation."""


class RoutingStateError(RuntimeError):
    """Persisted routing circuit state is unreadable or corrupt (fail closed)."""


class NoEligibleModelError(RuntimeError):
    """No eligible model remained after privacy, opt-in, circuit-breaker, and provider-health filtering."""


@dataclass(frozen=True)
class CircuitThresholds:
    max_consecutive_failures: int = 3
    min_sample_for_rate: int = 10
    min_resolve_rate: float = 0.25
    trip_on_harm: bool = True


@dataclass(frozen=True)
class ShareArm:
    agent: str
    model: str
    share_pct: float
    stop: date | None = None

    def stopped(self, today: date) -> bool:
        return self.stop is not None and today >= self.stop


@dataclass(frozen=True)
class StandbyArm:
    agent: str
    model: str
    weight: float = 1.0
    stop: date | None = None

    def stopped(self, today: date) -> bool:
        return self.stop is not None and today >= self.stop


@dataclass(frozen=True)
class TrialArm:
    agent: str
    model: str
    stop: date | None = None

    def stopped(self, today: date) -> bool:
        return self.stop is not None and today >= self.stop


@dataclass(frozen=True)
class TaskCell:
    task_type: str
    tier: str
    salt: str
    standby_pct: float
    regular_share: tuple[ShareArm, ...]
    standby: tuple[StandbyArm, ...] = ()
    subclass: str = ""


@dataclass(frozen=True)
class TrialSpec:
    name: str
    task_type: str
    tier: str
    salt: str
    arms: tuple[TrialArm, ...]
    start: date | None = None
    stop: date | None = None
    sample: str = ""
    sample_ids: frozenset[str] = frozenset()

    def active(self, today: date) -> bool:
        if self.start is not None and today < self.start:
            return False
        return not (self.stop is not None and today >= self.stop)


@dataclass(frozen=True)
class PinnedTarget:
    role: str
    agent: str
    model: str
    effort: str = ""


@dataclass(frozen=True)
class RoutingConfig:
    version: int
    default_standby_pct: dict[str, float]
    circuit_breaker: CircuitThresholds
    tasks: dict[str, dict[str, TaskCell]]
    trials: tuple[TrialSpec, ...] = ()
    pinned: dict[str, PinnedTarget] = field(default_factory=dict)
    source: str = CONFIG_PATH
    # HIGH work only, and the packs a lower model failed once no other model of their cell may have them, in this order
    last_resort: tuple[ShareArm, ...] = ()
    bug_security_subclasses: dict[str, dict[str, TaskCell]] = field(default_factory=dict)


@dataclass(frozen=True)
class TaskRoute:
    agent: str
    model: str
    pool: PoolName
    task_type: str
    tier: str
    why: str
    fallback_from: str = ""
    deal: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CircuitState:
    task_type: str
    tier: str
    agent: str
    status: CircuitStatus
    tripped: bool
    tripped_at: str = ""
    reason: str = ""
    metrics: dict[str, Any] = field(default_factory=dict, hash=False)
    reset_history: tuple[dict[str, Any], ...] = field(default=(), hash=False)


# ── Canonical task & scope classification ────────────────────────────────────

def _norm_token(value: str) -> str:
    return str(value or "").strip().lower().replace("-", "_")


def classify_task_type(*, kind: str = "", finding_class: str = "") -> str:
    """Map a pack's ``kind`` and ``finding_class`` onto one of :data:`TASK_TYPES`."""
    tokens = {_norm_token(finding_class), _norm_token(kind)} - {""}
    if tokens & _MODULE_CYCLE_TOKENS:
        return "module_cycle"
    if tokens & _CORTEX_DEDUPE_TOKENS:
        return "cortex_dedupe"
    if tokens & _ARCHITECTURE_TOKENS:
        return "architecture"
    return "bug_security"


def is_public_only_model(model: str) -> bool:
    """Whether *model* may only see public repos (``model_scope.PUBLIC_ONLY`` providers or ``:free`` variants)."""
    name = str(model or "").strip().lower()
    return (
        name in model_scope.PUBLIC_ONLY
        or provider_of(name) in model_scope.PUBLIC_ONLY
        or is_free_variant(name)
    )


def _is_outside_model(model: str) -> bool:
    return model_scope.provider_class(model) == model_scope.OUTSIDE


# ── Config parsing & loading ─────────────────────────────────────────────────

def _parse_date(raw: Any, where: str, key: str) -> date | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw).strip())
    except ValueError:
        raise RoutingConfigError(f"{where}: {key} must be YYYY-MM-DD, got {raw!r}") from None


def _parse_number(raw: Any, where: str, *, lo: float, hi: float | None = None, strict_lo: bool = False) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise RoutingConfigError(f"{where}: expected number, got {raw!r}")
    try:
        val = float(raw)
    except (OverflowError, ValueError):
        raise RoutingConfigError(f"{where}: number must be finite, got {raw!r}") from None
    if not math.isfinite(val):
        raise RoutingConfigError(f"{where}: number must be finite, got {raw!r}")
    if (strict_lo and val <= lo) or (not strict_lo and val < lo):
        cmp = ">" if strict_lo else ">="
        raise RoutingConfigError(f"{where}: must be {cmp} {lo:g}, got {raw!r}")
    if hi is not None and val > hi:
        raise RoutingConfigError(f"{where}: must be <= {hi:g}, got {raw!r}")
    return val


def _parse_int(raw: Any, where: str, *, lo: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise RoutingConfigError(f"{where}: expected integer, got {raw!r}")
    if raw < lo:
        raise RoutingConfigError(f"{where}: must be >= {lo}, got {raw!r}")
    return raw


def _parse_nonempty_str(raw: Any, where: str) -> str:
    if not isinstance(raw, str):
        raise RoutingConfigError(f"{where}: must be a non-empty string, got {raw!r}")
    val = raw.strip()
    if not val:
        raise RoutingConfigError(f"{where}: must be a non-empty string")
    return val


def _parse_thresholds(raw: Any, where: str) -> CircuitThresholds:
    if raw is None:
        return CircuitThresholds()
    if not isinstance(raw, Mapping):
        raise RoutingConfigError(f"{where}: must be a mapping")
    allowed = {"max_consecutive_failures", "min_sample_for_rate", "min_resolve_rate", "trip_on_harm"}
    if extra := set(raw) - allowed:
        raise RoutingConfigError(f"{where}: unknown key(s): {', '.join(sorted(map(str, extra)))}")
    max_cf = _parse_int(raw.get("max_consecutive_failures", 3), f"{where}.max_consecutive_failures", lo=1)
    min_n = _parse_int(raw.get("min_sample_for_rate", 10), f"{where}.min_sample_for_rate", lo=1)
    min_rate = _parse_number(raw.get("min_resolve_rate", 0.25), f"{where}.min_resolve_rate", lo=0.0, hi=1.0)
    harm_raw = raw.get("trip_on_harm", True)
    if not isinstance(harm_raw, bool):
        raise RoutingConfigError(f"{where}.trip_on_harm: expected bool, got {harm_raw!r}")
    return CircuitThresholds(
        max_consecutive_failures=max_cf,
        min_sample_for_rate=min_n,
        min_resolve_rate=min_rate,
        trip_on_harm=harm_raw,
    )


def _parse_defaults(raw: Any, where: str) -> tuple[dict[str, float], CircuitThresholds]:
    standby_pct = dict(_DEFAULT_STANDBY_PCT)
    if raw is None:
        return standby_pct, CircuitThresholds()
    if not isinstance(raw, Mapping):
        raise RoutingConfigError(f"{where}: must be a mapping")
    if extra := set(raw) - {"standby_pct", "circuit_breaker"}:
        raise RoutingConfigError(f"{where}: unknown key(s): {', '.join(sorted(map(str, extra)))}")
    raw_pct = raw.get("standby_pct")
    if raw_pct is not None:
        if not isinstance(raw_pct, Mapping):
            raise RoutingConfigError(f"{where}.standby_pct: must be a mapping")
        for k, v in raw_pct.items():
            tier = str(k).strip().upper()
            if tier not in ROUTING_TIERS:
                raise RoutingConfigError(f"{where}.standby_pct: unknown tier {k!r}")
            pct = _parse_number(v, f"{where}.standby_pct.{tier}", lo=0.0, hi=100.0)
            if tier == "CRITICAL" and pct != 0.0:
                raise RoutingConfigError(f"{where}.standby_pct.CRITICAL: must be 0, got {v!r}")
            standby_pct[tier] = pct
    thresholds = _parse_thresholds(raw.get("circuit_breaker"), f"{where}.circuit_breaker")
    return standby_pct, thresholds


def _parse_share_arm(raw: Any, where: str) -> ShareArm:
    if not isinstance(raw, Mapping):
        raise RoutingConfigError(f"{where}: must be a mapping")
    if extra := set(raw) - {"agent", "model", "share_pct", "stop"}:
        raise RoutingConfigError(f"{where}: unknown key(s): {', '.join(sorted(map(str, extra)))}")
    return ShareArm(
        agent=_parse_nonempty_str(raw.get("agent"), f"{where}.agent"),
        model=_parse_nonempty_str(raw.get("model"), f"{where}.model"),
        share_pct=_parse_number(raw.get("share_pct"), f"{where}.share_pct", lo=0.0, hi=100.0, strict_lo=True),
        stop=_parse_date(raw.get("stop"), where, "stop"),
    )


def _parse_standby_arm(raw: Any, where: str) -> StandbyArm:
    if not isinstance(raw, Mapping):
        raise RoutingConfigError(f"{where}: must be a mapping")
    if extra := set(raw) - {"agent", "model", "weight", "stop"}:
        raise RoutingConfigError(f"{where}: unknown key(s): {', '.join(sorted(map(str, extra)))}")
    weight = _parse_number(raw.get("weight", 1.0), f"{where}.weight", lo=0.0, strict_lo=True)
    return StandbyArm(
        agent=_parse_nonempty_str(raw.get("agent"), f"{where}.agent"),
        model=_parse_nonempty_str(raw.get("model"), f"{where}.model"),
        weight=weight,
        stop=_parse_date(raw.get("stop"), where, "stop"),
    )


def _parse_trial_arm(raw: Any, where: str) -> TrialArm:
    if not isinstance(raw, Mapping):
        raise RoutingConfigError(f"{where}: must be a mapping")
    if extra := set(raw) - {"agent", "model", "stop"}:
        raise RoutingConfigError(f"{where}: unknown key(s): {', '.join(sorted(map(str, extra)))}")
    return TrialArm(
        agent=_parse_nonempty_str(raw.get("agent"), f"{where}.agent"),
        model=_parse_nonempty_str(raw.get("model"), f"{where}.model"),
        stop=_parse_date(raw.get("stop"), where, "stop"),
    )


def _load_sample_ids(sample_rel: str, base_dir: Path | None, where: str) -> frozenset[str]:
    p = Path(sample_rel)
    path = p if p.is_absolute() else (base_dir or Path.cwd()) / p
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RoutingConfigError(f"{where}: sample {sample_rel!r} cannot be read: {exc}") from None
    ids: list[str] = []
    if isinstance(doc, list):
        ids = [str(x).strip() for x in doc if str(x).strip()]
    elif isinstance(doc, dict):
        if isinstance(doc.get("arms"), dict):
            for arm_ids in doc["arms"].values():
                if not isinstance(arm_ids, list):
                    raise RoutingConfigError(f"{where}: sample {sample_rel!r} has non-list arms entry")
                ids.extend(str(x).strip() for x in arm_ids if str(x).strip())
        elif isinstance(doc.get("pack_ids"), list):
            ids = [str(x).strip() for x in doc["pack_ids"] if str(x).strip()]
        elif isinstance(doc.get("item_ids"), list):
            ids = [str(x).strip() for x in doc["item_ids"] if str(x).strip()]
        else:
            raise RoutingConfigError(f"{where}: sample {sample_rel!r} must contain arms, pack_ids, or item_ids")
    else:
        raise RoutingConfigError(f"{where}: sample {sample_rel!r} must be a JSON object or list")
    return frozenset(ids)


def _parse_cell(
    task_type: str,
    tier: str,
    raw: Any,
    default_standby_pct: Mapping[str, float],
    where: str,
    *,
    subclass: str = "",
) -> TaskCell:
    if not isinstance(raw, Mapping):
        raise RoutingConfigError(f"{where}: must be a mapping")
    allowed = {"salt", "standby_pct", "regular_share", "standby"}
    if extra := set(raw) - allowed:
        raise RoutingConfigError(f"{where}: unknown key(s): {', '.join(sorted(map(str, extra)))}")
    default_salt = f"{task_type}-{subclass}-{tier.lower()}-v1" if subclass else f"{task_type}-{tier.lower()}-v1"
    salt = str(raw.get("salt") or "").strip() or default_salt
    raw_spct = raw.get("standby_pct", default_standby_pct.get(tier, 0.0))
    standby_pct = _parse_number(raw_spct, f"{where}.standby_pct", lo=0.0, hi=100.0)
    if tier == "CRITICAL" and standby_pct != 0.0:
        raise RoutingConfigError(f"{where}.standby_pct: CRITICAL tier must have standby_pct == 0, got {raw_spct!r}")
    reg_raw = raw.get("regular_share")
    if not isinstance(reg_raw, list) or not reg_raw:
        raise RoutingConfigError(f"{where}.regular_share: must be a non-empty list")
    regular_share = tuple(_parse_share_arm(a, f"{where}.regular_share[{i}]") for i, a in enumerate(reg_raw))
    total_share = sum(a.share_pct for a in regular_share)
    if total_share > 100.0 + 1e-6:
        raise RoutingConfigError(f"{where}.regular_share: share_pct sums to {total_share:g}%, exceeding 100%")
    standby_raw = raw.get("standby") or []
    if not isinstance(standby_raw, list):
        raise RoutingConfigError(f"{where}.standby: must be a list")
    standby = tuple(_parse_standby_arm(a, f"{where}.standby[{i}]") for i, a in enumerate(standby_raw))
    return TaskCell(
        task_type=task_type,
        tier=tier,
        salt=salt,
        standby_pct=standby_pct,
        regular_share=regular_share,
        standby=standby,
        subclass=subclass,
    )


def _parse_trial(raw: Any, idx: int, source: str, base_dir: Path | None) -> TrialSpec:
    where = f"{source}: trials[{idx}]"
    if not isinstance(raw, Mapping):
        raise RoutingConfigError(f"{where}: must be a mapping")
    allowed = {"name", "task_type", "tier", "start", "stop", "salt", "sample", "pack_ids", "item_ids", "arms", "note"}
    if extra := set(raw) - allowed:
        raise RoutingConfigError(f"{where}: unknown key(s): {', '.join(sorted(map(str, extra)))}")
    name = _parse_nonempty_str(raw.get("name"), f"{where}.name")
    where = f"{source}: trials[{name}]"
    task_type = str(raw.get("task_type") or "").strip()
    if task_type not in TASK_TYPES:
        raise RoutingConfigError(f"{where}.task_type: expected one of {TASK_TYPES}, got {task_type!r}")
    tier = str(raw.get("tier") or "").strip().upper()
    if tier not in ROUTING_TIERS or tier == "CRITICAL":
        raise RoutingConfigError(f"{where}.tier: expected LOW, MEDIUM, or HIGH, got {raw.get('tier')!r}")
    arms_raw = raw.get("arms")
    if not isinstance(arms_raw, list) or not arms_raw:
        raise RoutingConfigError(f"{where}.arms: must be a non-empty list")
    arms = tuple(_parse_trial_arm(a, f"{where}.arms[{j}]") for j, a in enumerate(arms_raw))
    salt = str(raw.get("salt") or "").strip() or name
    sample_rel = str(raw.get("sample") or "").strip()
    inline_ids = raw.get("pack_ids") if raw.get("pack_ids") is not None else raw.get("item_ids")
    sample_ids: set[str] = set()
    if sample_rel:
        sample_ids.update(_load_sample_ids(sample_rel, base_dir, where))
    if inline_ids is not None:
        if not isinstance(inline_ids, (list, tuple, set, frozenset)):
            raise RoutingConfigError(f"{where}: pack_ids/item_ids must be a sequence of strings")
        sample_ids.update(str(x).strip() for x in inline_ids if str(x).strip())
    return TrialSpec(
        name=name,
        task_type=task_type,
        tier=tier,
        salt=salt,
        arms=arms,
        start=_parse_date(raw.get("start"), where, "start"),
        stop=_parse_date(raw.get("stop"), where, "stop"),
        sample=sample_rel,
        sample_ids=frozenset(sample_ids),
    )


def _parse_pinned(raw: Any, source: str) -> dict[str, PinnedTarget]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise RoutingConfigError(f"{source}: pinned must be a mapping")
    out: dict[str, PinnedTarget] = {}
    for role_raw, spec in raw.items():
        role = _parse_nonempty_str(role_raw, f"{source}: pinned role")
        where = f"{source}: pinned[{role}]"
        if not isinstance(spec, Mapping):
            raise RoutingConfigError(f"{where}: must be a mapping")
        if extra := set(spec) - {"agent", "model", "effort"}:
            raise RoutingConfigError(f"{where}: unknown key(s): {', '.join(sorted(map(str, extra)))}")
        out[role] = PinnedTarget(
            role=role,
            agent=_parse_nonempty_str(spec.get("agent"), f"{where}.agent"),
            model=_parse_nonempty_str(spec.get("model"), f"{where}.model"),
            effort=str(spec.get("effort") or "").strip(),
        )
    return out


def _parse_last_resort(raw: Any, source: str) -> tuple[ShareArm, ...]:
    """``last_resort``: a list of ``{agent, model}``, first choice first."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise RoutingConfigError(f"{source}: last_resort must be a list")
    arms = tuple(ShareArm(a.agent, a.model, 0.0, a.stop) for a in (
        _parse_trial_arm(item, f"{source}: last_resort[{i}]") for i, item in enumerate(raw)))
    if len({a.model for a in arms}) != len(arms):
        raise RoutingConfigError(f"{source}: last_resort names a model twice")
    return arms


def parse_routing_config(
    raw: Mapping[str, Any],
    *,
    source: str = CONFIG_PATH,
    base_dir: Path | None = None,
) -> RoutingConfig:
    """Validate and parse a canonical routing mapping into a :class:`RoutingConfig`."""
    if not isinstance(raw, Mapping):
        raise RoutingConfigError(f"{source}: top-level document must be a mapping")
    allowed = {"version", "defaults", "tasks", "trials", "pinned", "last_resort"}
    if extra := set(raw) - allowed:
        raise RoutingConfigError(f"{source}: unknown top-level key(s): {', '.join(sorted(map(str, extra)))}")
    version = _parse_int(raw.get("version"), f"{source}: version", lo=1)
    if version != 1:
        raise RoutingConfigError(f"{source}: unsupported routing config version {version!r} (expected 1)")
    default_standby_pct, thresholds = _parse_defaults(raw.get("defaults"), f"{source}: defaults")

    tasks_raw = raw.get("tasks")
    if not isinstance(tasks_raw, Mapping) or not tasks_raw:
        raise RoutingConfigError(f"{source}: tasks must be a non-empty mapping")
    tasks: dict[str, dict[str, TaskCell]] = {}
    bug_security_subclasses: dict[str, dict[str, TaskCell]] = {}
    for ttype_raw, tiers_raw in tasks_raw.items():
        ttype = str(ttype_raw).strip()
        if ttype not in TASK_TYPES:
            raise RoutingConfigError(f"{source}: unknown task_type {ttype!r} (expected one of {TASK_TYPES})")
        if ttype in tasks:
            raise RoutingConfigError(f"{source}: tasks.{ttype} is given twice (again as {ttype_raw!r})")
        if not isinstance(tiers_raw, Mapping) or not tiers_raw:
            raise RoutingConfigError(f"{source}: tasks.{ttype} must be a non-empty mapping")
        cells: dict[str, TaskCell] = {}
        for tier_raw, cell_raw in tiers_raw.items():
            if ttype == "bug_security" and str(tier_raw).strip() == "subclasses":
                if cell_raw is None:
                    continue
                if not isinstance(cell_raw, Mapping):
                    raise RoutingConfigError(f"{source}: tasks.bug_security.subclasses must be a mapping")
                for sub_raw, sub_tiers_raw in cell_raw.items():
                    sub = str(sub_raw).strip()
                    if sub not in BUG_SECURITY_SUBCLASSES:
                        raise RoutingConfigError(
                            f"{source}: tasks.bug_security.subclasses: unknown subclass {sub_raw!r} "
                            f"(expected one of {BUG_SECURITY_SUBCLASSES})"
                        )
                    if sub in bug_security_subclasses:
                        raise RoutingConfigError(
                            f"{source}: tasks.bug_security.subclasses.{sub} is given twice"
                        )
                    if not isinstance(sub_tiers_raw, Mapping) or not sub_tiers_raw:
                        raise RoutingConfigError(
                            f"{source}: tasks.bug_security.subclasses.{sub} must be a non-empty mapping"
                        )
                    sub_cells: dict[str, TaskCell] = {}
                    for stier_raw, scell_raw in sub_tiers_raw.items():
                        stier = str(stier_raw).strip().upper()
                        if stier not in ROUTING_TIERS:
                            raise RoutingConfigError(
                                f"{source}: tasks.bug_security.subclasses.{sub}: unknown tier {stier_raw!r}"
                            )
                        if stier in sub_cells:
                            raise RoutingConfigError(
                                f"{source}: tasks.bug_security.subclasses.{sub}.{stier} is given twice"
                            )
                        sub_cells[stier] = _parse_cell(
                            "bug_security",
                            stier,
                            scell_raw,
                            default_standby_pct,
                            f"{source}: tasks.bug_security.subclasses.{sub}.{stier}",
                            subclass=sub,
                        )
                    bug_security_subclasses[sub] = sub_cells
                continue
            tier = str(tier_raw).strip().upper()
            if tier not in ROUTING_TIERS:
                raise RoutingConfigError(f"{source}: tasks.{ttype}: unknown tier {tier_raw!r}")
            if tier in cells:
                raise RoutingConfigError(f"{source}: tasks.{ttype}.{tier} is given twice (again as {tier_raw!r})")
            cells[tier] = _parse_cell(ttype, tier, cell_raw, default_standby_pct, f"{source}: tasks.{ttype}.{tier}")
        if not cells:
            raise RoutingConfigError(f"{source}: tasks.{ttype} must declare at least one tier")
        tasks[ttype] = cells

    trials_raw = raw.get("trials") or []
    if not isinstance(trials_raw, list):
        raise RoutingConfigError(f"{source}: trials must be a list")
    trials = tuple(_parse_trial(t, i, source, base_dir) for i, t in enumerate(trials_raw))
    trial_names = [t.name for t in trials]
    if dups := sorted({n for n in trial_names if trial_names.count(n) > 1}):
        raise RoutingConfigError(f"{source}: duplicate trial name(s): {', '.join(dups)}")

    pinned = _parse_pinned(raw.get("pinned"), source)
    last_resort = _parse_last_resort(raw.get("last_resort"), source)
    top = {a.model for a in last_resort}
    arms = [(f"tasks.{t}.{c.tier}", m) for t, cells in tasks.items() for c in cells.values()
            if c.tier in BELOW_HIGH_TIERS for m in [*(r.model for r in c.regular_share), *(b.model for b in c.standby)]]
    arms += [(f"tasks.bug_security.subclasses.{sub}.{c.tier}", m)
             for sub, scells in bug_security_subclasses.items() for c in scells.values()
             if c.tier in BELOW_HIGH_TIERS for m in [*(r.model for r in c.regular_share), *(b.model for b in c.standby)]]
    arms += [(f"trial {t.name}", a.model) for t in trials if t.tier in BELOW_HIGH_TIERS for a in t.arms]
    if bad := [f"{model} in {where}" for where, model in arms if model in top]:
        raise RoutingConfigError(f"{source}: last_resort models work HIGH packs only: {', '.join(bad)}")
    return RoutingConfig(
        version=version,
        default_standby_pct=default_standby_pct,
        circuit_breaker=thresholds,
        tasks=tasks,
        trials=trials,
        pinned=pinned,
        source=source,
        last_resort=last_resort,
        bug_security_subclasses=bug_security_subclasses,
    )


def default_config_path() -> Path:
    """Resolve the active ``routing.yaml`` path (env override, active profile, or ``config/routing.yaml``)."""
    from auditor.profile import config_path

    override = os.getenv(ROUTING_CONFIG_ENV, "").strip()
    return Path(override) if override else Path(config_path("routing.yaml", CONFIG_PATH))


def load_routing_config(config: RoutingConfig | Mapping[str, Any] | str | Path | None = None) -> RoutingConfig:
    """Load a :class:`RoutingConfig` from an existing config object, a mapping, a path, or ``config/routing.yaml``."""
    if isinstance(config, RoutingConfig):
        return config
    if isinstance(config, Mapping):
        return parse_routing_config(config, source="<mapping>")
    path = default_config_path() if config is None else Path(config)
    try:
        text = path.read_text(encoding="utf-8")
        raw = yamlio.safe_load(text)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise RoutingConfigError(f"{path}: cannot read routing config: {exc}") from exc
    if not isinstance(raw, Mapping):
        raise RoutingConfigError(f"{path}: routing config must be a YAML mapping")
    return parse_routing_config(raw, source=str(path), base_dir=path.parent)


# ── Soma-safe downward-only circuit breakers ─────────────────────────────────

def _circuit_path(output_dir: str | Path) -> Path:
    return Path(output_dir) / CIRCUIT_STATE_NAME


def _circuit_key(task_type: str, tier: str, agent: str) -> str:
    return f"{task_type}:{tier.upper()}:{agent}"


@contextlib.contextmanager
def _circuit_locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = safe_join(path.parent, path.name + ".lock", label="routing circuit lock")
    with open(lock, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _read_circuit_file(path: Path) -> dict[str, Any]:
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise RoutingStateError(f"cannot read routing circuit state {path}: {exc}") from exc
    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        raise RoutingStateError(f"corrupt routing circuit state {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RoutingStateError(f"corrupt routing circuit state {path}: expected JSON object")
    return data


def _write_circuit_file(path: Path, state: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(state, indent=2, sort_keys=True) + "\n")


def _entry_to_state(task_type: str, tier: str, agent: str, entry: Mapping[str, Any] | None) -> CircuitState:
    norm_tier = tier.upper()
    if not isinstance(entry, Mapping):
        return CircuitState(task_type=task_type, tier=norm_tier, agent=agent, status="closed", tripped=False)
    tripped = (isinstance(entry.get("tripped"), bool) and entry["tripped"]) or entry.get("status") == "tripped"
    status: CircuitStatus = "tripped" if tripped else "closed"
    metrics_raw = entry.get("metrics")
    metrics = dict(metrics_raw) if isinstance(metrics_raw, Mapping) else {}
    hist_raw = entry.get("reset_history")
    history = tuple(dict(r) for r in hist_raw if isinstance(r, Mapping)) if isinstance(hist_raw, list) else ()
    return CircuitState(
        task_type=str(entry.get("task_type") or task_type),
        tier=str(entry.get("tier") or norm_tier).upper(),
        agent=str(entry.get("agent") or agent),
        status=status,
        tripped=tripped,
        tripped_at=str(entry.get("tripped_at") or ""),
        reason=str(entry.get("reason") or ""),
        metrics=metrics,
        reset_history=history,
    )


def _coerce_thresholds(thresholds: CircuitThresholds | Mapping[str, Any] | None) -> CircuitThresholds:
    if thresholds is None:
        return CircuitThresholds()
    if isinstance(thresholds, CircuitThresholds):
        return thresholds
    return _parse_thresholds(thresholds, "thresholds")


def get_circuit_state(output_dir: str | Path, *, task_type: str, tier: str, agent: str) -> CircuitState:
    """Return the persisted :class:`CircuitState` for ``(task_type, tier, agent)``."""
    data = _read_circuit_file(_circuit_path(output_dir))
    return _entry_to_state(task_type, tier, agent, data.get(_circuit_key(task_type, tier, agent)))


def last_reset(state: CircuitState) -> str:
    """When a person last reset *state*'s breaker, "" for never."""
    return str(state.reset_history[-1].get("reset_at") or "") if state.reset_history else ""


def is_circuit_tripped(output_dir: str | Path, *, task_type: str, tier: str, agent: str) -> bool:
    """Whether ``(task_type, tier, agent)`` is currently tripped."""
    return get_circuit_state(output_dir, task_type=task_type, tier=tier, agent=agent).tripped


def list_tripped_circuits(output_dir: str | Path) -> list[CircuitState]:
    """Every currently tripped circuit breaker in *output_dir*, sorted by key."""
    data = _read_circuit_file(_circuit_path(output_dir))
    out: list[CircuitState] = []
    for key in sorted(data):
        entry = data[key]
        if not isinstance(entry, Mapping):
            continue
        parts = key.split(":", 2)
        if len(parts) != 3:
            continue
        st = _entry_to_state(parts[0], parts[1], parts[2], entry)
        if st.tripped:
            out.append(st)
    return out


def evaluate_and_trip(
    output_dir: str | Path,
    *,
    task_type: str,
    tier: str,
    agent: str,
    consecutive_failures: int,
    n_completed: int,
    n_resolved: int,
    harm: bool = False,
    thresholds: CircuitThresholds | Mapping[str, Any] | None = None,
    counted_since: str | None = None,
) -> CircuitState:
    """Evaluate metrics for ``(task_type, tier, agent)`` and trip if any safety threshold is breached.

    Strict Weismann invariant: once tripped, subsequent calls with improved metrics NEVER untrip the breaker.

    *counted_since* is the :func:`last_reset` the metrics were counted from. When a person has reset the breaker since,
    they count outcomes that reset cleared: nothing changes, and the next outcome counts from the new reset.
    """
    if consecutive_failures < 0 or n_completed < 0 or n_resolved < 0 or n_resolved > n_completed:
        raise ValueError(
            f"invalid circuit metrics: consecutive_failures={consecutive_failures}, "
            f"n_completed={n_completed}, n_resolved={n_resolved}"
        )
    th = _coerce_thresholds(thresholds)
    norm_tier = tier.upper()
    key = _circuit_key(task_type, norm_tier, agent)
    path = _circuit_path(output_dir)

    resolve_rate = (n_resolved / n_completed) if n_completed > 0 else None
    metrics: dict[str, Any] = {
        "consecutive_failures": consecutive_failures,
        "n_completed": n_completed,
        "n_resolved": n_resolved,
        "resolve_rate": round(resolve_rate, 6) if resolve_rate is not None else None,
        "harm": bool(harm),
    }

    with _circuit_locked(path):
        state = _read_circuit_file(path)
        existing = state.get(key)
        prev = _entry_to_state(task_type, norm_tier, agent, existing)
        if prev.tripped:
            # Downward-only invariant: never auto-untrip even when new metrics are healthy.
            return prev
        if counted_since is not None and last_reset(prev) != counted_since:
            return prev

        reasons: list[str] = []
        if harm and th.trip_on_harm:
            reasons.append("harm_detected")
        if consecutive_failures >= th.max_consecutive_failures:
            reasons.append(f"consecutive_failures={consecutive_failures} >= {th.max_consecutive_failures}")
        if n_completed >= th.min_sample_for_rate and resolve_rate is not None and resolve_rate < th.min_resolve_rate:
            reasons.append(
                f"resolve_rate={n_resolved}/{n_completed} ({resolve_rate:.1%}) < {th.min_resolve_rate:.1%}"
            )

        history = list(prev.reset_history)
        if reasons:
            entry: dict[str, Any] = {
                "task_type": task_type,
                "tier": norm_tier,
                "agent": agent,
                "status": "tripped",
                "tripped": True,
                "tripped_at": utc_now_iso(),
                "reason": "; ".join(reasons),
                "metrics": metrics,
                "reset_history": history,
            }
        else:
            entry = {
                "task_type": task_type,
                "tier": norm_tier,
                "agent": agent,
                "status": "closed",
                "tripped": False,
                "tripped_at": "",
                "reason": "",
                "metrics": metrics,
                "reset_history": history,
            }
        state[key] = entry
        _write_circuit_file(path, state)
        return _entry_to_state(task_type, norm_tier, agent, entry)


def human_reset_breaker(
    output_dir: str | Path,
    *,
    task_type: str,
    tier: str,
    agent: str,
    actor_reason: str,
    actor: str = "human",
) -> CircuitState:
    """Explicitly clear a tripped breaker after human review (requires ``actor_reason`` >= 10 chars)."""
    reason = str(actor_reason or "").strip()
    if len(reason) < MIN_HUMAN_RESET_REASON_LEN:
        raise ValueError(
            f"human_reset_breaker requires actor_reason of at least {MIN_HUMAN_RESET_REASON_LEN} characters"
        )
    norm_tier = tier.upper()
    key = _circuit_key(task_type, norm_tier, agent)
    path = _circuit_path(output_dir)

    with _circuit_locked(path):
        state = _read_circuit_file(path)
        prev = _entry_to_state(task_type, norm_tier, agent, state.get(key))
        history = [
            *prev.reset_history,
            {
                "reset_at": utc_now_iso(),
                "actor": str(actor or "human").strip() or "human",
                "reason": reason,
                "previous_reason": prev.reason,
                "previous_tripped_at": prev.tripped_at,
            },
        ][-20:]
        entry: dict[str, Any] = {
            "task_type": task_type,
            "tier": norm_tier,
            "agent": agent,
            "status": "closed",
            "tripped": False,
            "tripped_at": "",
            "reason": "",
            "metrics": {},
            "reset_history": history,
        }
        state[key] = entry
        _write_circuit_file(path, state)
        return _entry_to_state(task_type, norm_tier, agent, entry)


class CircuitBreakerStore:
    """File-backed store for downward-only routing circuit breakers under ``<output_dir>/routing_circuit.json``."""

    def __init__(self, output_dir: str | Path) -> None:
        self.output_dir = Path(output_dir)

    def get(self, *, task_type: str, tier: str, agent: str) -> CircuitState:
        return get_circuit_state(self.output_dir, task_type=task_type, tier=tier, agent=agent)

    def is_tripped(self, *, task_type: str, tier: str, agent: str) -> bool:
        return is_circuit_tripped(self.output_dir, task_type=task_type, tier=tier, agent=agent)

    def tripped_entries(self) -> list[CircuitState]:
        return list_tripped_circuits(self.output_dir)

    def evaluate_and_trip(
        self,
        *,
        task_type: str,
        tier: str,
        agent: str,
        consecutive_failures: int,
        n_completed: int,
        n_resolved: int,
        harm: bool = False,
        thresholds: CircuitThresholds | Mapping[str, Any] | None = None,
    ) -> CircuitState:
        return evaluate_and_trip(
            self.output_dir,
            task_type=task_type,
            tier=tier,
            agent=agent,
            consecutive_failures=consecutive_failures,
            n_completed=n_completed,
            n_resolved=n_resolved,
            harm=harm,
            thresholds=thresholds,
        )

    def human_reset(
        self,
        *,
        task_type: str,
        tier: str,
        agent: str,
        actor_reason: str,
        actor: str = "human",
    ) -> CircuitState:
        return human_reset_breaker(
            self.output_dir,
            task_type=task_type,
            tier=tier,
            agent=agent,
            actor_reason=actor_reason,
            actor=actor,
        )


# ── Routing ladder helpers ───────────────────────────────────────────────────

def _coerce_circuit_store(store: CircuitBreakerStore | str | Path | None) -> CircuitBreakerStore | None:
    if store is None or isinstance(store, CircuitBreakerStore):
        return store
    return CircuitBreakerStore(store)


def _ineligibility_reason(
    *,
    agent: str,
    model: str,
    stopped: bool,
    task_type: str,
    tiers_to_check: Sequence[str],
    public_repo: bool,
    allow_outside_models: bool,
    disallow_public_only: bool,
    provider_usable: Callable[[str], bool] | None,
    circuit_store: CircuitBreakerStore | None,
) -> str:
    if stopped:
        return "stopped"
    if (not public_repo or disallow_public_only) and is_public_only_model(model):
        return "public_only"
    if not allow_outside_models and _is_outside_model(model):
        return "outside_not_opted_in"
    if circuit_store is not None:
        for t in tiers_to_check:
            if circuit_store.is_tripped(task_type=task_type, tier=t, agent=agent):
                return "circuit_tripped"
    if provider_usable is not None and not provider_usable(model):
        return "provider_unavailable"
    return ""


def _pick_weighted_index(weights: Sequence[float], pct_point: float) -> int:
    if not weights:
        raise ValueError("weights must be non-empty")
    if any(w < 0 for w in weights):
        raise ValueError("weights must be non-negative")
    total = sum(weights)
    if total <= 0.0:
        shares = [100.0 / len(weights)] * len(weights)
    else:
        shares = [w * 100.0 / total for w in weights]
    idx = hash_deal.band(shares, pct_point)
    return (len(weights) - 1) if idx is None else idx


def _resolve_cell(cfg: RoutingConfig, task_type: str, requested_tier: str, *, subclass: str = "") -> TaskCell:
    if task_type == "bug_security" and subclass:
        sub_cells = cfg.bug_security_subclasses.get(subclass)
        if sub_cells:
            if requested_tier in sub_cells:
                return sub_cells[requested_tier]
            if requested_tier == "CRITICAL" and "HIGH" in sub_cells:
                return sub_cells["HIGH"]
    cells = cfg.tasks.get(task_type)
    if not cells:
        raise RoutingConfigError(f"no routing configuration for task_type {task_type!r}")
    if requested_tier in cells:
        return cells[requested_tier]
    if requested_tier == "CRITICAL" and "HIGH" in cells:
        return cells["HIGH"]
    raise RoutingConfigError(f"no routing configuration for ({task_type!r}, {requested_tier!r})")


def _fallback_approved_model(
    cfg: RoutingConfig,
    *,
    requested_task_type: str,
    requested_tiers: Sequence[str],
    public_repo: bool,
    allow_outside_models: bool,
    provider_usable: Callable[[str], bool] | None,
    circuit_store: CircuitBreakerStore | None,
    today: date,
) -> tuple[ShareArm, str, str] | None:
    """Find the highest-tier approved non-``PUBLIC_ONLY`` regular-share model across the config."""
    task_order = (requested_task_type, *(t for t in TASK_TYPES if t != requested_task_type))
    for cand_task in task_order:
        cells = cfg.tasks.get(cand_task) or {}
        for cand_tier in _FALLBACK_TIER_ORDER:
            cand_cell = cells.get(cand_tier)
            if cand_cell is None:
                continue
            ordered = sorted(
                enumerate(cand_cell.regular_share),
                key=lambda pair: (-pair[1].share_pct, pair[0]),
            )
            for _, cand_arm in ordered:
                if circuit_store is not None and any(
                    circuit_store.is_tripped(task_type=requested_task_type, tier=t, agent=cand_arm.agent)
                    for t in requested_tiers
                ):
                    continue
                why = _ineligibility_reason(
                    agent=cand_arm.agent,
                    model=cand_arm.model,
                    stopped=cand_arm.stopped(today),
                    task_type=cand_task,
                    tiers_to_check=(cand_tier,),
                    public_repo=public_repo,
                    allow_outside_models=allow_outside_models,
                    disallow_public_only=True,
                    provider_usable=provider_usable,
                    circuit_store=circuit_store,
                )
                if not why:
                    return cand_arm, cand_task, cand_tier
    return None


def route_pinned(
    config: RoutingConfig | Mapping[str, Any] | str | Path | None,
    role: str,
    *,
    public_repo: bool = True,
    allow_outside_models: bool = True,
    provider_usable: Callable[[str], bool] | None = None,
) -> TaskRoute:
    """Resolve a pinned role (e.g. ``chancellor``, ``chancellor_prescreen``) with privacy and health checks."""
    cfg = load_routing_config(config)
    target = cfg.pinned.get(role)
    if target is None:
        raise RoutingConfigError(f"unknown pinned role {role!r}")
    why_blocked = _ineligibility_reason(
        agent=target.agent,
        model=target.model,
        stopped=False,
        task_type=role,
        tiers_to_check=(),
        public_repo=public_repo,
        allow_outside_models=allow_outside_models,
        disallow_public_only=False,
        provider_usable=provider_usable,
        circuit_store=None,
    )
    if why_blocked:
        raise NoEligibleModelError(f"pinned role {role!r} ({target.model}) is ineligible: {why_blocked}")
    return TaskRoute(
        agent=target.agent,
        model=target.model,
        pool="pinned",
        task_type=role,
        tier="PINNED",
        why=f"pinned role {role}",
        fallback_from="",
        deal={"role": role, "effort": target.effort, "pinned": True},
    )


def route_task(
    config: RoutingConfig | Mapping[str, Any] | str | Path | None,
    *,
    item_id: str,
    task_type: str = "",
    kind: str = "",
    finding_class: str = "",
    subclass: str = "",
    tier: str = "",
    raw_severity: str = "",
    sensitive: bool = False,
    public_repo: bool = True,
    allow_outside_models: bool = True,
    provider_usable: Callable[[str], bool] | None = None,
    circuit_store: CircuitBreakerStore | str | Path | None = None,
    output_dir: str | Path | None = None,
    today: date | None = None,
) -> TaskRoute:
    """Route *item_id* through the proving-ground ladder (``trial -> standby -> regular_share``)."""
    cfg = load_routing_config(config)
    store = _coerce_circuit_store(circuit_store if circuit_store is not None else output_dir)
    esc_dir = Path(output_dir) if output_dir is not None else (store.output_dir if store is not None else None)
    day = today or datetime.now(UTC).date()

    resolved_task_type = str(task_type or "").strip() or classify_task_type(kind=kind, finding_class=finding_class)
    if resolved_task_type not in TASK_TYPES:
        raise RoutingConfigError(f"unknown task_type {resolved_task_type!r} (expected one of {TASK_TYPES})")
    explicit_subclass = str(subclass or "").strip().lower()
    if resolved_task_type == "bug_security":
        if explicit_subclass and explicit_subclass not in BUG_SECURITY_SUBCLASSES:
            raise RoutingConfigError(
                f"unknown bug_security subclass {subclass!r} (expected one of {BUG_SECURITY_SUBCLASSES})"
            )
        resolved_subclass = explicit_subclass or classify_bug_security_subclass(finding_class)
    else:
        resolved_subclass = ""

    raw_sev = str(raw_severity or "").strip().upper()
    explicit_tier = str(tier or "").strip().upper()
    if explicit_tier and explicit_tier not in ROUTING_TIERS:
        raise RoutingConfigError(f"unknown tier {tier!r} (expected one of {ROUTING_TIERS})")
    if raw_sev == "CRITICAL":
        requested_tier = "CRITICAL"
    elif explicit_tier:
        requested_tier = explicit_tier
    elif raw_sev:
        requested_tier = risk.tier_of(raw_sev)
    else:
        requested_tier = risk.UNKNOWN_SEVERITY_TIER

    escalation = pre_escalation.get_pack_escalation(esc_dir, item_id) if esc_dir is not None else None
    effective_provider_usable = provider_usable
    if escalation is not None:
        # min_severity is a floor: raise to it, never replace a higher requested tier.
        esc_floor = escalation.min_severity
        if esc_floor in ROUTING_TIERS and requested_tier in ROUTING_TIERS:
            requested_tier = max((requested_tier, esc_floor), key=ROUTING_TIERS.index)
        esc_agent = escalation.escalated_from_agent
        esc_model = escalation.escalated_from_model
        base_usable = provider_usable

        def _excluding_escalated(cand_model: str) -> bool:
            if pre_escalation.same_agent_or_model(cand_model, esc_model) or pre_escalation.same_agent_or_model(
                cand_model, esc_agent
            ):
                return False
            return base_usable is None or bool(base_usable(cand_model))

        effective_provider_usable = _excluding_escalated

    # The last-resort models are kept from a pack below HIGH (including one stigmergically raised from LOW/MEDIUM),
    # and from one a lower model failed (Option A escalation) until no other model of its cell may have it.
    raw_tier = risk.tier_of(raw_sev) if raw_sev else requested_tier
    kept = escalation is not None or requested_tier in BELOW_HIGH_TIERS or raw_tier in BELOW_HIGH_TIERS
    last_models = {a.model for a in cfg.last_resort} if kept else set()
    may_have = effective_provider_usable
    if last_models:
        def _not_last_resort(cand_model: str) -> bool:
            return cand_model not in last_models and (may_have is None or bool(may_have(cand_model)))

        effective_provider_usable = _not_last_resort

    is_critical = raw_sev == "CRITICAL" or requested_tier == "CRITICAL"
    guarded = is_critical or bool(sensitive)
    cell = _resolve_cell(cfg, resolved_task_type, requested_tier, subclass=resolved_subclass)
    tiers_to_check = tuple(dict.fromkeys((cell.tier, requested_tier)))

    # Step A — Sensitive / CRITICAL guard forces standby_pct to 0 and bypasses trials.
    effective_standby_pct = 0.0 if guarded else cell.standby_pct
    deal_meta: dict[str, Any] = {
        "salt": cell.salt,
        "task_type": resolved_task_type,
        "tier": cell.tier,
        "requested_tier": requested_tier,
        "raw_severity": raw_sev,
        "sensitive": bool(sensitive),
        "guarded": guarded,
        "standby_pct": effective_standby_pct,
        "configured_standby_pct": cell.standby_pct,
    }
    if resolved_subclass:
        deal_meta["subclass"] = resolved_subclass
        deal_meta["subclass_override"] = bool(cell.subclass)
    if escalation is not None:
        deal_meta["escalated_from_agent"] = escalation.escalated_from_agent
        deal_meta["escalated_from_model"] = escalation.escalated_from_model
        deal_meta["escalated_min_severity"] = escalation.min_severity

    # Step B — Fixed-sample trial check (skipped for CRITICAL / sensitive work).
    trial_holds: list[dict[str, str]] = []
    if not guarded:
        for trial in cfg.trials:
            if trial.task_type != resolved_task_type or trial.tier != cell.tier:
                continue
            if not trial.active(day):
                continue
            if item_id not in trial.sample_ids:
                continue
            arm_idx = hash_deal.hash_int(trial.salt, item_id) % len(trial.arms)
            trial_arm = trial.arms[arm_idx]
            hold_reason = _ineligibility_reason(
                agent=trial_arm.agent,
                model=trial_arm.model,
                stopped=trial_arm.stopped(day),
                task_type=resolved_task_type,
                tiers_to_check=tiers_to_check,
                public_repo=public_repo,
                allow_outside_models=allow_outside_models,
                disallow_public_only=guarded,
                provider_usable=effective_provider_usable,
                circuit_store=store,
            )
            if not hold_reason:
                deal_meta["trial"] = {
                    "name": trial.name,
                    "salt": trial.salt,
                    "arm_index": arm_idx,
                    "sample": trial.sample or None,
                }
                if trial_holds:
                    deal_meta["trial_holds"] = trial_holds
                return TaskRoute(
                    agent=trial_arm.agent,
                    model=trial_arm.model,
                    pool="trial",
                    task_type=resolved_task_type,
                    tier=cell.tier,
                    why=f"trial {trial.name}: sha256({trial.salt}:{item_id}) mod {len(trial.arms)} = {arm_idx}",
                    fallback_from="",
                    deal=deal_meta,
                )
            trial_holds.append(
                {"trial": trial.name, "agent": trial_arm.agent, "model": trial_arm.model, "reason": hold_reason}
            )
    if trial_holds:
        deal_meta["trial_holds"] = trial_holds

    # Step C — Eligibility filtering across standby and regular_share pools.
    eligible_standby: list[StandbyArm] = []
    excluded_standby: dict[str, str] = {}
    for standby_arm in cell.standby:
        why_out = _ineligibility_reason(
            agent=standby_arm.agent,
            model=standby_arm.model,
            stopped=standby_arm.stopped(day),
            task_type=resolved_task_type,
            tiers_to_check=tiers_to_check,
            public_repo=public_repo,
            allow_outside_models=allow_outside_models,
            disallow_public_only=guarded,
            provider_usable=effective_provider_usable,
            circuit_store=store,
        )
        if why_out:
            excluded_standby[standby_arm.agent] = why_out
        else:
            eligible_standby.append(standby_arm)

    active_regular = [a for a in cell.regular_share if not a.stopped(day)]
    eligible_regular: list[ShareArm] = []
    excluded_regular: dict[str, str] = {}
    for share_arm in cell.regular_share:
        why_out = _ineligibility_reason(
            agent=share_arm.agent,
            model=share_arm.model,
            stopped=share_arm.stopped(day),
            task_type=resolved_task_type,
            tiers_to_check=tiers_to_check,
            public_repo=public_repo,
            allow_outside_models=allow_outside_models,
            disallow_public_only=guarded,
            provider_usable=effective_provider_usable,
            circuit_store=store,
        )
        if why_out:
            excluded_regular[share_arm.agent] = why_out
        else:
            eligible_regular.append(share_arm)

    if excluded_standby:
        deal_meta["excluded_standby"] = excluded_standby
    if excluded_regular:
        deal_meta["excluded_regular"] = excluded_regular

    # Step D — Proving-ground (standby) vs regular_share deterministic hash split.
    split_point = hash_deal.hash_int(cell.salt, item_id) % hash_deal.BAND_POINTS
    standby_cutoff = effective_standby_pct * 100.0
    deal_meta["split_point"] = split_point
    deal_meta["standby_cutoff"] = standby_cutoff

    if effective_standby_pct > 0.0 and split_point < standby_cutoff:
        if eligible_standby:
            standby_point = hash_deal.point(f"{cell.salt}:standby", item_id)
            chosen_idx = _pick_weighted_index([a.weight for a in eligible_standby], standby_point)
            chosen_standby = eligible_standby[chosen_idx]
            deal_meta["standby_point"] = standby_point
            deal_meta["standby_arm_index"] = chosen_idx
            return TaskRoute(
                agent=chosen_standby.agent,
                model=chosen_standby.model,
                pool="standby",
                task_type=resolved_task_type,
                tier=cell.tier,
                why=(
                    f"standby slice ({split_point}/{hash_deal.BAND_POINTS} < {effective_standby_pct:g}%): "
                    f"{chosen_standby.agent}"
                ),
                fallback_from="",
                deal=deal_meta,
            )
        rollback_reason = "empty_standby_pool" if not cell.standby else "all_standby_ineligible"
        deal_meta["standby_rollback"] = True
        deal_meta["standby_rollback_reason"] = rollback_reason

    # Regular share dealing with cross-provider failover renormalization.
    reg_point = hash_deal.point(f"{cell.salt}:regular", item_id)
    deal_meta["regular_point"] = reg_point

    primary_arm: ShareArm | None = None
    if active_regular:
        primary_idx = _pick_weighted_index([a.share_pct for a in active_regular], reg_point)
        primary_arm = active_regular[primary_idx]
        deal_meta["primary_agent"] = primary_arm.agent
        deal_meta["primary_model"] = primary_arm.model

    if eligible_regular:
        if primary_arm is not None and primary_arm in eligible_regular:
            chosen_reg = primary_arm
            fallback_from = ""
            why = f"regular_share ({reg_point:.2f}/100): {chosen_reg.agent}"
        else:
            failover_point = hash_deal.point(f"{cell.salt}:regular:failover", item_id)
            chosen_idx = _pick_weighted_index([a.share_pct for a in eligible_regular], failover_point)
            chosen_reg = eligible_regular[chosen_idx]
            fallback_from = primary_arm.model if primary_arm is not None else ""
            failover_reason = excluded_regular.get(primary_arm.agent, "") if primary_arm is not None else ""
            deal_meta["failover_point"] = failover_point
            deal_meta["failover_reason"] = failover_reason
            why = (
                f"regular_share failover from {fallback_from} ({failover_reason or 'ineligible'}) "
                f"to {chosen_reg.agent}"
            )
        if deal_meta.get("standby_rollback"):
            why = f"standby rollback ({deal_meta['standby_rollback_reason']}) -> {why}"
        return TaskRoute(
            agent=chosen_reg.agent,
            model=chosen_reg.model,
            pool="regular_share",
            task_type=resolved_task_type,
            tier=cell.tier,
            why=why,
            fallback_from=fallback_from,
            deal=deal_meta,
        )

    # All regular_share models in this cell were ineligible -> climb to highest-tier approved non-PUBLIC_ONLY model.
    primary_model = primary_arm.model if primary_arm is not None else cell.regular_share[0].model
    if escalation is not None:
        # the cell's standby models are others that may have it, also outside their slice
        if eligible_standby and effective_standby_pct > 0.0:
            standby_point = hash_deal.point(f"{cell.salt}:standby", item_id)
            chosen_idx = _pick_weighted_index([a.weight for a in eligible_standby], standby_point)
            chosen_standby = eligible_standby[chosen_idx]
            deal_meta["standby_point"] = standby_point
            deal_meta["standby_arm_index"] = chosen_idx
            return TaskRoute(
                agent=chosen_standby.agent, model=chosen_standby.model, pool="standby", task_type=resolved_task_type,
                tier=cell.tier, why=f"standby before the last resort: {chosen_standby.agent}",
                fallback_from=primary_model, deal=deal_meta,
            )
        # one try each: the caller's *provider_usable* rules out a model that had its own (pack_loop.had_its_try)
        for last in cfg.last_resort:
            if _ineligibility_reason(
                agent=last.agent, model=last.model, stopped=last.stopped(day), task_type=resolved_task_type,
                tiers_to_check=tiers_to_check, public_repo=public_repo, allow_outside_models=allow_outside_models,
                disallow_public_only=guarded, provider_usable=may_have, circuit_store=store,
            ):
                continue
            deal_meta["last_resort"] = True
            return TaskRoute(
                agent=last.agent, model=last.model, pool="regular_share", task_type=resolved_task_type,
                tier=cell.tier, why=f"last resort, no other model may have it: {last.agent}",
                fallback_from=primary_model, deal=deal_meta,
            )
        raise NoEligibleModelError(  # never down to a lower tier's model
            f"no model left for ({resolved_task_type}, {cell.tier}) that a lower one failed; excluded={excluded_regular}"
        )
    fallback = _fallback_approved_model(
        cfg,
        requested_task_type=resolved_task_type,
        requested_tiers=tiers_to_check,
        public_repo=public_repo,
        allow_outside_models=allow_outside_models,
        provider_usable=effective_provider_usable,
        circuit_store=store,
        today=day,
    )
    if fallback is None:
        raise NoEligibleModelError(
            f"no eligible model for ({resolved_task_type}, {cell.tier}); excluded_regular={excluded_regular}"
        )
    fb_arm, fb_task, fb_tier = fallback
    deal_meta["cross_tier_fallback"] = {
        "from_task_type": resolved_task_type,
        "from_tier": cell.tier,
        "to_task_type": fb_task,
        "to_tier": fb_tier,
    }
    return TaskRoute(
        agent=fb_arm.agent,
        model=fb_arm.model,
        pool="regular_share",
        task_type=resolved_task_type,
        tier=cell.tier,
        why=(
            f"fallback from ({resolved_task_type}, {cell.tier}) to approved non-PUBLIC_ONLY "
            f"({fb_task}, {fb_tier}) model {fb_arm.agent}"
        ),
        fallback_from=primary_model,
        deal=deal_meta,
    )


route_pack = route_task
