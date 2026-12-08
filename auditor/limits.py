"""Every cap, limit and threshold the auditor enforces, read from one file: ``config/limits.yaml`` (#501).

The file holds spend caps (the monthly total, each outside provider's, each lane's, the nightly pack loop's),
concurrency and cache sizes, nightly pass sizes, retry counts, rebuild intervals and similarity thresholds. Each
entry has a kind (``SPEC``) that says what a valid value is; this module is the only reader, and nothing reads
these settings from the environment any more.

- **Missing or unreadable file** (no file, a permission error): the code defaults in ``SPEC``, with one warning.
  A spend cap never becomes uncapped that way: every cap's default is a number, except the pack loop's night
  budgets (one per model provider), whose default (null) means that provider runs no session.
- **Bad file** (not YAML, not a mapping, an unknown key, a wrong type, a value out of range): ``LimitsError`` at
  load, like ``config/ecosystem.yaml``'s validation. Nothing falls back to a default for a value that is there.
- **Uncapped**: a ``usd`` entry set to ``null`` has no cap, as an empty ``AI_AUDIT_BUDGET_*`` variable used to.
  ``0`` is a cap of nothing (the call is refused), not "no cap".
- **Profiles** (``auditor/profile.py``): a profile's own ``limits.yaml`` is laid over the shared file, key by key.
  It may not set ``spend.total_usd``, ``spend.reset_day`` or ``spend.providers``: those bound the one shared bill,
  and a profile's own cap is ``budget_usd`` in its ``profile.yaml``.
- **Scope policy** (``tokens.max_scope_by_model``, #512): the one mapping of names to words, not numbers. Each key is
  a model (``claude-haiku-5.5``), each value the highest agent-token scope it may hold (``read``, ``work`` or
  ``admin``); a model not listed may hold any. :func:`max_scope_by_model` reads it.
- **Outside models** (``pack_loop.outside``): the other mapping keyed by names. Each key is an outside model
  (``xai/grok-4.7``) with a ``tier`` (the Claude tier it stands beside: ``sonnet`` or ``haiku``) and a ``share_pct``
  (the percent of that tier's pack-loop packs it is given). :func:`outside_models` reads it; the shares may not pass
  100 together.
- **Retired variables** (``RETIRED_ENV``): if one is still set (a host ``.env`` from before), the first load logs
  one warning naming it, never its value, and the key that replaces it. The value is ignored.

The file is re-read when its mtime or size changes, so an edit applies to a running API without a restart.
``tests/test_limits.py`` holds the loader to this, and fails if code reads a retired variable again.
"""
from __future__ import annotations

import logging
import math
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from auditor.profile import REPO_ROOT, active, config_path
from auditor.providers import PROVIDERS

logger = logging.getLogger(__name__)

FILENAME = "limits.yaml"
SHARED = REPO_ROOT / "config" / FILENAME

# Providers with their own cap. Anthropic has none of its own: spend.total_usd is its cap (it mirrors the
# Console workspace limit, and counts Anthropic and manual entries only).
OUTSIDE_PROVIDERS = tuple(p.id for p in PROVIDERS if p.id != "anthropic")


@dataclass(frozen=True)
class Kind:
    """What a valid value is: ``int`` or a number, its bounds, and whether ``null`` (uncapped) is allowed."""
    integer: bool
    lo: float
    hi: float = math.inf
    nullable: bool = False
    lo_open: bool = False  # lo itself is invalid
    shape: str = "number"  # "flag": true or false; "words": a list of short names


USD = Kind(False, 0.0, nullable=True)       # dollars a budget month (or a night); null = no cap
COUNT = Kind(True, 1)                       # a whole number, at least 1
COUNT0 = Kind(True, 0)                      # a whole number, 0 allowed
DAYS = Kind(False, 0.0, lo_open=True)       # days, more than 0
DAYS0 = Kind(False, 0.0)                    # days, 0 allowed (0 = no wait)
FRACTION = Kind(False, 0.0, 1.0)            # a similarity score, 0 to 1
DAY_OF_MONTH = Kind(True, 1, 28)
FLAG = Kind(False, 0.0, shape="flag")       # true or false
WORDS = Kind(False, 0.0, shape="words")     # a list of names (check ids, …), possibly empty

LANE_DEFAULTS: dict[str, float] = {
    "pack_loop": 60.0, "audit": 15.0, "audit_batch": 100.0, "conductor": 80.0, "wiki": 30.0, "classes": 5.0,
    "prose_rules": 2.0, "fixer_eval": 50.0, "hunter_loop": 15.0, "hunter_weekly": 15.0, "recurrence": 0.0,
}
PROVIDER_DEFAULT = 10.0

# key → (kind, code default). The code default applies when the file or the key is missing.
SPEC: dict[str, tuple[Kind, Any]] = {
    "spend.reset_day": (DAY_OF_MONTH, 1),
    "spend.total_usd": (USD, 190.0),
    **{f"spend.providers.{p}_usd": (USD, PROVIDER_DEFAULT) for p in OUTSIDE_PROVIDERS},
    **{f"spend.lanes.{lane}_usd": (USD, usd) for lane, usd in LANE_DEFAULTS.items()},
    **{f"spend.pack_loop_night_usd.{p.id}": (USD, None) for p in PROVIDERS},
    "spend.pack_loop_session_usd": (Kind(False, 0.0, lo_open=True), 3.0),
    "spend.warn_hours_before": (Kind(False, 0.0, lo_open=True), 36.0),
    "spend.warn_margin_pct": (Kind(False, 0.0, 1000.0), 25.0),
    **{f"pack_loop.night_packs_per_severity.{p.id}": (COUNT0, 20) for p in PROVIDERS},
    "validate.max_concurrent": (COUNT, 3),
    "validate.cache_max_gb": (Kind(False, 0.0, lo_open=True), 8.0),
    "validate.cache_max_age_days": (DAYS, 7.0),
    "validate.use_ci_python": (FLAG, False),
    "validate.test_timeout_s": (Kind(True, 60, 7200), 1200),
    "validate.timeout_breaker_runs": (COUNT, 2),
    "nightly.revalidate_packs": (COUNT0, 20),
    "nightly.awaiting_evidence_prs": (COUNT0, 5),
    "nightly.merge_retry_max": (COUNT, 3),
    "wiki.min_interval_days": (DAYS0, 7.0),
    "wiki.internal_min_interval_days": (Kind(False, 0.0, nullable=True), None),
    "watchdog.quiet_max_days": (DAYS, 30.0),
    "watchdog.provider_quiet_hours": (Kind(False, 0.0, lo_open=True), 24.0),
    "watchdog.provider_active_days": (Kind(True, 1, 7), 3),
    "watchdog.jump_factor": (Kind(False, 1.0, lo_open=True), 3.0),
    "watchdog.jump_floor_usd": (Kind(False, 0.0), 10.0),
    "watchdog.cap_margin_pct": (Kind(False, 0.0, 100.0), 10.0),
    "watchdog.price_change_notice_days": (DAYS, 14.0),
    "scan.max_unit_chars": (COUNT, 60000),
    "scan.batch_max_wait_s": (COUNT, 6 * 3600),
    "class_packs.min_instances": (COUNT, 5),
    "class_packs.min_repos": (COUNT, 2),
    "readiness.packs_max_active": (COUNT0, 30),
    "readiness.packs_max_per_repo": (COUNT, 1),
    "readiness.merge_signal_max_age_hours": (Kind(False, 0.0, lo_open=True), 36.0),
    "readiness.pack_checks_held": (WORDS, ("type_checker", "ci_type_check", "coverage_threshold")),
    "readiness.pack_loop_eligible": (FLAG, False),
    "dedupe.ast_min": (FRACTION, 0.72),
    "dedupe.embed_min": (FRACTION, 0.78),
    "dedupe.sig_min": (FRACTION, 0.60),
    "dedupe.lsh_bands": (COUNT, 8),
    "dedupe.lsh_rows": (COUNT, 8),
    "dedupe.min_statements": (COUNT0, 2),
    "dedupe.fallback_max": (COUNT0, 200),
    "tokens.rotate_grace_hours": (Kind(False, 0.0), 24.0),
    "tokens.expiry_notice_days": (DAYS, 14.0),
    "tokens.unused_days": (DAYS, 30.0),
}
# Mappings whose keys are names (a model) and whose values are one of a set of words, not a number.
SCOPE_POLICY = "tokens.max_scope_by_model."
TOKEN_SCOPES = ("read", "work", "admin")
# The outside models that take a share of the pack loop's packs: ``pack_loop.outside.<provider>/<model>.tier`` (the
# Claude tier it stands beside) and ``.share_pct`` (percent of that tier's packs it is given).
OUTSIDE_MODELS = "pack_loop.outside."
OUTSIDE_FIELDS = ("tier", "share_pct")
OUTSIDE_TIERS = ("sonnet", "haiku")
SHARED_ONLY = ("spend.total_usd", "spend.reset_day", "spend.providers.")

# The environment variables these keys replaced. Set, each is ignored with a warning naming it.
RETIRED_ENV: dict[str, str] = {
    "AI_AUDIT_BUDGET_TOTAL_USD": "spend.total_usd",
    "AI_AUDIT_BUDGET_RESET_DAY": "spend.reset_day",
    **{f"AI_AUDIT_BUDGET_{p.upper()}_USD": f"spend.providers.{p}_usd" for p in OUTSIDE_PROVIDERS},
    **{f"AI_AUDIT_BUDGET_{lane.upper()}_USD": f"spend.lanes.{lane}_usd" for lane in LANE_DEFAULTS},
    "AI_AUDIT_PACK_LOOP_BUDGET_USD": "spend.pack_loop_night_usd.anthropic",
    "AI_AUDIT_VALIDATE_MAX_CONCURRENT": "validate.max_concurrent",
    "AI_AUDIT_VALIDATE_CACHE_MAX_GB": "validate.cache_max_gb",
    "AI_AUDIT_VALIDATE_CACHE_MAX_AGE_DAYS": "validate.cache_max_age_days",
    "AI_AUDIT_REVALIDATE_LIMIT": "nightly.revalidate_packs",
    "AI_AUDIT_AWAITING_EVIDENCE_LIMIT": "nightly.awaiting_evidence_prs",
    "AI_AUDIT_MERGE_RETRY_MAX": "nightly.merge_retry_max",
    "AI_AUDIT_WIKI_MIN_INTERVAL_DAYS": "wiki.min_interval_days",
    "AI_AUDIT_WIKI_INTERNAL_MIN_INTERVAL_DAYS": "wiki.internal_min_interval_days",
    "AI_AUDIT_WATCHDOG_QUIET_MAX_D": "watchdog.quiet_max_days",
    "AI_AUDIT_LLM_MAX_UNIT_CHARS": "scan.max_unit_chars",
    "AI_AUDIT_LLM_BATCH_MAX_WAIT_S": "scan.batch_max_wait_s",
    "AI_AUDIT_CLASS_PACK_MIN": "class_packs.min_instances",
    "AI_AUDIT_CLASS_PACK_MIN_REPOS": "class_packs.min_repos",
    "AI_AUDIT_DUP_AST_MIN": "dedupe.ast_min",
    "AI_AUDIT_DUP_EMBED_MIN": "dedupe.embed_min",
    "AI_AUDIT_DUP_SIG_MIN": "dedupe.sig_min",
    "AI_AUDIT_DUP_LSH_BANDS": "dedupe.lsh_bands",
    "AI_AUDIT_DUP_LSH_ROWS": "dedupe.lsh_rows",
    "AI_AUDIT_DUP_MIN_STATEMENTS": "dedupe.min_statements",
    "AI_AUDIT_DUP_FALLBACK_MAX": "dedupe.fallback_max",
}
RETIRED_PREFIX = "AI_AUDIT_BUDGET_"  # any lane or provider, known or not


class LimitsError(ValueError):
    """config/limits.yaml (or a profile's) holds a value this module refuses."""


def paths() -> list[Path]:
    """The files read, in order, a later one overriding: the shared file, then the active profile's own copy."""
    own = config_path(FILENAME, SHARED)
    return [SHARED] if own == SHARED else [SHARED, own]


def _flatten(raw: Any, where: Path, prefix: str = "") -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise LimitsError(f"{where}: {prefix.rstrip('.') or 'the file'} must be a mapping, got {type(raw).__name__}")
    out: dict[str, Any] = {}
    for k, v in raw.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(_flatten(v, where, key + "."))
        else:
            out[key] = v
    return out


def _check(key: str, value: Any, where: Path) -> Any:
    if key.startswith(SCOPE_POLICY):
        if value not in TOKEN_SCOPES:
            raise LimitsError(f"{where}: {key} must be one of {', '.join(TOKEN_SCOPES)}, got {value!r}")
        return value
    if key.startswith(OUTSIDE_MODELS):
        return _check_outside(key, value, where)
    if key not in SPEC:
        raise LimitsError(f"{where}: unknown key {key!r} (the keys are in auditor/limits.py SPEC)")
    kind, _ = SPEC[key]
    if kind.shape == "flag":
        if not isinstance(value, bool):
            raise LimitsError(f"{where}: {key} must be true or false, got {value!r}")
        return value
    if kind.shape == "words":
        if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
            raise LimitsError(f"{where}: {key} must be a list of names, got {value!r}")
        return tuple(v.strip() for v in value)
    if value is None:
        if kind.nullable:
            return None
        raise LimitsError(f"{where}: {key} can't be null")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LimitsError(f"{where}: {key} must be a number, got {value!r}")
    if kind.integer and not (isinstance(value, int) or float(value).is_integer()):
        raise LimitsError(f"{where}: {key} must be a whole number, got {value!r}")
    if not math.isfinite(value) or value < kind.lo or value > kind.hi or (kind.lo_open and value == kind.lo):
        bound = f"more than {kind.lo:g}" if kind.lo_open else f"at least {kind.lo:g}"
        bound += f" and at most {kind.hi:g}" if math.isfinite(kind.hi) else ""
        raise LimitsError(f"{where}: {key} must be {bound}, got {value!r}")
    return int(value) if kind.integer else float(value)


def _check_outside(key: str, value: Any, where: Path) -> Any:
    model, _, name = key.removeprefix(OUTSIDE_MODELS).rpartition(".")
    provider, _, bare = model.partition("/")
    if name not in OUTSIDE_FIELDS or provider not in OUTSIDE_PROVIDERS or not bare:
        raise LimitsError(f"{where}: {key}: want pack_loop.outside.<provider>/<model>.<{'|'.join(OUTSIDE_FIELDS)}> "
                          f"with a provider of {', '.join(OUTSIDE_PROVIDERS)}")
    if name == "tier":
        if value not in OUTSIDE_TIERS:
            raise LimitsError(f"{where}: {key} must be one of {', '.join(OUTSIDE_TIERS)}, got {value!r}")
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
        raise LimitsError(f"{where}: {key} must be a percentage, 0 to 100, got {value!r}")
    return float(value)


def _check_outside_whole(values: dict[str, Any], where: str) -> None:
    """Every outside model has both fields, and the shares together leave Claude something."""
    models = outside_models(values)
    for model, got in models.items():
        missing = [f for f in OUTSIDE_FIELDS if f not in got]
        if missing:
            raise LimitsError(f"{where}: pack_loop.outside.{model} lacks {', '.join(missing)}")
    total = sum(m["share_pct"] for m in models.values())
    if total > 100:
        raise LimitsError(f"{where}: the pack_loop.outside shares add up to {total:g}%, more than every pack")


def _read(path: Path, *, profile_copy: bool) -> dict[str, Any] | None:
    """The file's checked values, or None when it can't be read (missing, permissions)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("can't read %s (%s): using the code defaults in auditor/limits.py", path,
                       type(exc).__name__)
        return None
    except UnicodeDecodeError as exc:
        raise LimitsError(f"{path}: not UTF-8 text: {exc}") from exc
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise LimitsError(f"{path}: not valid YAML: {exc}") from exc
    values = {k: _check(k, v, path) for k, v in _flatten(raw or {}, path).items()}
    if profile_copy:
        shared = sorted(k for k in values if k.startswith(SHARED_ONLY))
        if shared:
            raise LimitsError(f"{path}: a profile can't set {', '.join(shared)}: they bound the shared bill "
                              "(set budget_usd in the profile's profile.yaml)")
    return values


_lock = threading.Lock()
_cache: tuple[tuple, dict[str, Any]] | None = None
_warned: set[str] = set()


def _stamp(files: list[Path]) -> tuple:
    out: list[tuple[str, int | None, int | None]] = []
    for p in files:
        try:
            st = p.stat()
            out.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError:
            out.append((str(p), None, None))
    return tuple(out)


def _warn_retired() -> None:
    for name in sorted(os.environ):
        if name in _warned or not (name in RETIRED_ENV or name.startswith(RETIRED_PREFIX)):
            continue
        _warned.add(name)
        key = RETIRED_ENV.get(name, "spend.lanes / spend.providers")
        logger.warning("%s is set but ignored: the setting is %s in config/limits.yaml (#501); remove it from "
                       "the environment", name, key)


def load() -> dict[str, Any]:
    """Every key in ``SPEC`` with its value: the code default, overridden by each file in ``paths()``."""
    global _cache
    _warn_retired()
    files = paths()
    prof = active()
    stamp = (_stamp(files), prof.dir if prof else None)
    with _lock:
        if _cache is not None and _cache[0] == stamp:
            return _cache[1]
        values = {k: default for k, (_, default) in SPEC.items()}
        for i, p in enumerate(files):
            got = _read(p, profile_copy=i > 0)
            if got:
                values.update(got)
        _check_outside_whole(values, " + ".join(str(p) for p in files))
        _cache = (stamp, values)
        return values


def get(key: str) -> Any:
    """One key's value (``KeyError`` for a key not in ``SPEC``)."""
    if key not in SPEC:
        raise KeyError(key)
    return load()[key]


def count(key: str) -> int:
    """A whole-number limit."""
    if not SPEC[key][0].integer:
        raise TypeError(f"{key} is not a whole number")
    return int(get(key))


def flag(key: str) -> bool:
    """A true-or-false setting."""
    if SPEC[key][0].shape != "flag":
        raise TypeError(f"{key} is not true or false")
    return bool(get(key))


def words(key: str) -> tuple[str, ...]:
    """A list of names."""
    if SPEC[key][0].shape != "words":
        raise TypeError(f"{key} is not a list of names")
    return tuple(get(key))


def number(key: str) -> float:
    """A non-null numeric limit (days, GB, a score)."""
    v = get(key)
    if v is None:
        raise TypeError(f"{key} is null")
    return float(v)


def usd(key: str) -> float | None:
    """A dollar cap; None = no cap."""
    if SPEC[key][0] is not USD:
        raise TypeError(f"{key} is not a dollar cap")
    return get(key)


def max_scope_by_model() -> dict[str, str]:
    """``tokens.max_scope_by_model``: each listed model's highest agent-token scope."""
    return {k.removeprefix(SCOPE_POLICY): v for k, v in load().items() if k.startswith(SCOPE_POLICY)}


def outside_models(values: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """``pack_loop.outside``: ``{"xai/grok-4.7": {"tier": "sonnet", "share_pct": 10.0}}``, by model id."""
    out: dict[str, dict[str, Any]] = {}
    for k, v in (load() if values is None else values).items():
        if k.startswith(OUTSIDE_MODELS):
            model, _, name = k.removeprefix(OUTSIDE_MODELS).rpartition(".")
            out.setdefault(model, {})[name] = v
    return dict(sorted(out.items()))


def pack_loop_night_usd() -> dict[str, float | None]:
    """``spend.pack_loop_night_usd``: the dollars one night of the pack loop may spend on each model provider's
    sessions; None = that provider runs none."""
    return {p.id: usd(f"spend.pack_loop_night_usd.{p.id}") for p in PROVIDERS}


def night_packs_per_severity() -> dict[str, int]:
    """``pack_loop.night_packs_per_severity``: the packs of one severity each model provider works a night at most."""
    return {p.id: count(f"pack_loop.night_packs_per_severity.{p.id}") for p in PROVIDERS}


def lane_caps() -> dict[str, float | None]:
    """Each lane's monthly cap (None = no cap)."""
    return {lane: usd(f"spend.lanes.{lane}_usd") for lane in LANE_DEFAULTS}


def provider_caps() -> dict[str, float | None]:
    """Each outside provider's monthly cap (None = no cap)."""
    return {p: usd(f"spend.providers.{p}_usd") for p in OUTSIDE_PROVIDERS}


def source() -> str:
    """The files the values come from, for status output."""
    return " + ".join(str(p) for p in paths())
