"""Every cap, limit and threshold the auditor enforces: ``config/limits.yaml`` (#501), and the host's own spend caps
laid over it from a file outside git.

The file holds spend caps (the monthly total, each outside provider's, each lane's, the nightly pack loop's),
concurrency and cache sizes, nightly pass sizes, retry counts, rebuild intervals and similarity thresholds. Each
entry has a kind (``SPEC``) that says what a valid value is; this module is the only reader, and nothing reads
these settings from the environment any more.

- **Missing or unreadable file** (no file, a permission error): the code defaults in ``SPEC``, with one warning.
  A spend cap never becomes uncapped that way: every cap's default is a number, except the pack loop's night
  budgets (one per model provider), whose default (null) means that provider runs no session.
- **Bad file** (not YAML, not a mapping, an unknown key, a wrong type, a value out of range): ``LimitsError`` at
  load, like ``config/ecosystem.yaml``'s validation. Nothing falls back to a default for a value that is there.
- **A newer shared file under a running process**: a checkout updated mid-run can bring ``config/limits.yaml`` a key
  this process's older code doesn't know (it ended a night's pack loop on 2027-01-02). Once a process has loaded its
  limits, such a key in the shared file is left out with a warning and the rest applies; a limit set before and gone
  from that file (renamed, say) keeps its value, except a spend cap, which takes its default. Every other fault, and
  an unknown key at the first load or in the host's or a profile's file, is still a ``LimitsError``.
- **Uncapped**: a ``usd`` entry set to ``null`` has no cap, as an empty ``AI_AUDIT_BUDGET_*`` variable used to.
  ``0`` is a cap of nothing (the call is refused), not "no cap".
- **This host's spend caps**: ``~/.config/ai-code-auditor/limits/limits.yaml`` (``AI_AUDIT_LOCAL_LIMITS`` names another
  path), laid over the shared file key by key. What a host spends is its owner's business, so the checked-in file holds
  only the code defaults for ``spend``. The local file may set nothing but ``spend``: every other key, the token scope
  policy above all, still changes by a reviewed PR. No such file is normal (the defaults apply), but one the variable
  names is warned about; one that is there and can't be read or is bad is a ``LimitsError``.
- **Standing agents' caps** (``agent_caps.yaml`` beside the local file: ``<agent id>: <USD over its term>``): the same rule
  for each job's ``spend_cap_usd`` in ``config/agents.yaml``, which holds only :data:`AGENT_CAP_DEFAULT` for a job that
  may spend and 0 for one that may not (:func:`agent_spend_caps`). A profile's jobs are its own file's.
- **Profiles** (``auditor/profile.py``): a profile's own ``limits.yaml`` is laid over both, key by key.
  It may not set ``spend.total_usd``, ``spend.reset_day`` or ``spend.providers``: those bound the one shared bill,
  and a profile's own cap is ``budget_usd`` in its ``profile.yaml``.
- **Scope policy** (``tokens.max_scope_by_model``, #512): the one mapping of names to words, not numbers. Each key is
  a model (``claude-haiku-5.5``), each value the highest agent-token scope it may hold (``read``, ``work`` or
  ``admin``); a model not listed may hold at most ``work``. :func:`max_scope_by_model` reads it.
- **Outside models' shares** are not limits: which agent works which pack is a hash-split comparison in
  ``config/comparisons.yaml`` (``auditor/comparisons.py``, #546 task 6). A ``pack_loop.outside`` key left here
  stops the load with a LimitsError that says where it moved; their night and monthly budgets stay here.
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
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from auditor import yamlio
from auditor.profile import REPO_ROOT, active, config_path, host_path
from auditor.providers import BY_ID, MAKERS, PACK_LOOP

logger = logging.getLogger(__name__)

FILENAME = "limits.yaml"
SHARED = REPO_ROOT / "config" / FILENAME
LOCAL_ENV = "AI_AUDIT_LOCAL_LIMITS"  # a path, never a limit
LOCAL_DEFAULT = "~/.config/ai-code-auditor/limits/limits.yaml"  # a directory of its own: compose mounts it
LOCAL_ONLY = "spend."  # all the local file may set
AGENT_CAPS_FILE = "agent_caps.yaml"  # beside the local file: this host's cap of each standing agent
AGENT_CAP_DEFAULT = 10.0  # USD over its term: the checked-in cap of every standing agent that may spend

# Providers with their own cap. Anthropic has none of its own: spend.total_usd is its cap (it mirrors the
# Console workspace limit, and counts Anthropic and manual entries only). A hosted platform (Vertex, Bedrock…) is an
# outside provider with a cap of its own, 0 unless set: what it serves is its spend, whoever made the model (#571).
OUTSIDE_PROVIDERS = tuple(p.id for p in BY_ID.values() if p.id != "anthropic")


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
    "pr_scanner": 60.0, "issues_audit": 25.0, "harm_council": 5.0,
    "pr_audit": 20.0,
}
PROVIDER_DEFAULT = 10.0

# key → (kind, code default). The code default applies when the file or the key is missing.
SPEC: dict[str, tuple[Kind, Any]] = {
    "spend.reset_day": (DAY_OF_MONTH, 1),
    "spend.total_usd": (USD, 190.0),
    **{f"spend.providers.{p}_usd": (USD, 0.0 if BY_ID[p].hosted else PROVIDER_DEFAULT) for p in OUTSIDE_PROVIDERS},
    **{f"spend.lanes.{lane}_usd": (USD, usd) for lane, usd in LANE_DEFAULTS.items()},
    **{f"spend.pack_loop_night_usd.{p.id}": (USD, None) for p in PACK_LOOP},
    # one night of the batch review's outside models (a mix, auditor/review_arms.py), per provider; None: it reviews nothing
    **{f"spend.finder_night_usd.{p.id}": (USD, None) for p in MAKERS if p.id in OUTSIDE_PROVIDERS},
    "spend.pack_loop_session_usd": (Kind(False, 0.0, lo_open=True), 3.0),
    # the most one night's Claude sessions on MEDIUM and LOW packs may spend on top of spend.pack_loop_night_usd.anthropic
    # (auditor/pack_loop.py), and the cap of each; None: nothing on top
    "spend.pack_loop_below_high_night_usd": (USD, None),
    "spend.pack_loop_below_high_session_usd": (Kind(False, 0.0, lo_open=True), 1.5),
    # the most one day of the PR scanner (auditor/pr_scanner.py) may spend, every provider's sessions together; None: no session
    "spend.pr_scanner_day_usd": (USD, 10.0),
    # the most one run of issues_audit_bot (auditor/issues_audit.py) may spend; None: it reads no issue
    "spend.issues_audit_run_usd": (USD, 3.0),
    # the most a night's `ai-audit compare run --nightly` (a comparison's fixed sample) may spend on Claude sessions,
    # out of spend.pack_loop_night_usd.anthropic, which the nightly loop then has that much less of; None: none
    "spend.compare_night_usd": (USD, None),
    "spend.warn_hours_before": (Kind(False, 0.0, lo_open=True), 36.0),
    "spend.warn_margin_pct": (Kind(False, 0.0, 1000.0), 25.0),
    **{f"pack_loop.night_packs_per_severity.{p.id}": (COUNT0, 20) for p in PACK_LOOP},
    "pack_loop.hand_over_packs_per_severity": (COUNT0, 0),
    # of 100 packs of one severity below HIGH, those kept for work another provider could also do (pack_loop.exclusive_first)
    "pack_loop.shared_share_below_high_pct": (Kind(True, 0, 100), 0),
    "pack_loop.night_start_hour": (Kind(True, 0, 23), 1),
    "pack_loop.compare_window_minutes": (COUNT, 150),
    # sessions the nightly loop runs at once, and how many of them one provider may have
    "pack_loop.night_sessions": (COUNT, 1),
    "pack_loop.night_sessions_per_provider": (COUNT, 1),
    # coupled open packs co-assigned into one session at most (1 = off), % session cap added per extra passenger, and
    # the reverse-importer count above which a module is dampened as a utility hub in blast-radius coupling
    "pack_loop.max_coassigned_packs": (Kind(True, 1, 25), 3),
    "pack_loop.coassign_extra_pack_usd_pct": (Kind(True, 0, 200), 35),
    "pack_loop.blast_radius_hub_importers": (COUNT, 25),
    "validate.max_concurrent": (COUNT, 3),
    # validations past that, each for a repo with none running (auditor/validate_slots.py)
    "validate.repo_floor_slots": (COUNT0, 0),
    "validate.test_workers": (COUNT, 1),
    "validate.split_repos": (WORDS, ()),
    "validate.first_tests": (WORDS, ()),
    "validate.cache_max_gb": (Kind(False, 0.0, lo_open=True), 8.0),
    "validate.cache_max_age_days": (DAYS, 7.0),
    "validate.pip_cache_max_gb": (Kind(False, 0.0, lo_open=True), 6.0),
    "validate.torch_cpu": (FLAG, False),
    "validate.use_ci_python": (FLAG, False),
    "validate.test_timeout_s": (Kind(True, 60, 7200), 1200),
    "validate.timeout_breaker_runs": (COUNT, 2),
    "nightly.revalidate_packs": (COUNT0, 20),
    "nightly.awaiting_evidence_prs": (COUNT0, 15),
    "nightly.awaiting_evidence_minutes": (COUNT, 90),
    "nightly.stale_prs": (COUNT0, 10),
    "nightly.stale_pr_days": (DAYS, 5.0),
    "nightly.merge_retry_max": (COUNT, 3),
    "wiki.min_interval_days": (DAYS0, 7.0),
    "wiki.internal_min_interval_days": (Kind(False, 0.0, nullable=True), None),
    "wiki.max_page_age_days": (Kind(False, 0.0, nullable=True), None),
    "wiki.critical_share": (FRACTION, 0.0),
    "wiki.refresh_paused": (FLAG, False),
    "watchdog.quiet_max_days": (DAYS, 30.0),
    "watchdog.provider_quiet_hours": (Kind(False, 0.0, lo_open=True), 24.0),
    "watchdog.provider_active_days": (Kind(True, 1, 7), 3),
    "watchdog.jump_factor": (Kind(False, 1.0, lo_open=True), 3.0),
    "watchdog.jump_floor_usd": (Kind(False, 0.0), 10.0),
    "watchdog.cap_margin_pct": (Kind(False, 0.0, 100.0), 10.0),
    "watchdog.price_change_notice_days": (DAYS, 14.0),
    "scan.max_unit_chars": (COUNT, 60000),
    "scan.batch_max_wait_s": (COUNT, 6 * 3600),
    "scan.outside_batch_max_wait_s": (COUNT, 3600),
    # a week at most: past about 24 days the wait on the run's pipe can't hold the time in milliseconds and raises
    "scan.api_run_max_hours": (Kind(False, 0.0, 168.0, lo_open=True), 8.0),
    "class_packs.min_instances": (COUNT, 5),
    "class_packs.min_repos": (COUNT, 2),
    "readiness.packs_max_active": (COUNT0, 30),
    "readiness.packs_max_per_repo": (COUNT, 1),
    "readiness.merge_signal_max_age_hours": (Kind(False, 0.0, lo_open=True), 36.0),
    "readiness.pack_checks_held": (WORDS, ("type_checker", "ci_type_check", "coverage_threshold")),
    "readiness.pack_loop_eligible": (FLAG, False),
    "readiness.doc_refs_interval_days": (DAYS0, 7.0),
    "pre_merge_review.min_added_lines": (COUNT, 400),
    # a repo's open PRs an agent could finish, at which no new pack below HIGH is taken there (auditor/pr_cap.py)
    "agent_prs.max_open_per_repo": (COUNT, 15),
    # the pre-merge audit trial (auditor/pr_audit.py)
    "pr_audit.min_added_lines": (COUNT, 100),
    "pr_audit.share_pct": (Kind(False, 0.0, 100.0), 50.0),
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
# Where the outside models' pack shares were before #546 task 6: a key under it is refused, naming where it moved.
MOVED_OUTSIDE = "pack_loop.outside"  # the outside models' shares: now comparisons in config/comparisons.yaml
# A threshold of the tag gate, now merge policy (#825): refused here, naming where it went, so a leftover line neither
# loosens the gate nor reads as a plain typo.
MOVED_TAG = "tag.trust_max_age_hours"
SHARED_ONLY = ("spend.total_usd", "spend.reset_day", "spend.providers.")

# The environment variables these keys replaced. Set, each is ignored with a warning naming it.
RETIRED_ENV: dict[str, str] = {
    "AI_AUDIT_BUDGET_TOTAL_USD": "spend.total_usd",
    "AI_AUDIT_BUDGET_RESET_DAY": "spend.reset_day",
    **{f"AI_AUDIT_BUDGET_{p.id.upper()}_USD": f"spend.providers.{p.id}_usd" for p in MAKERS if p.id != "anthropic"},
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


class UnknownKey(LimitsError):
    """A key ``SPEC`` doesn't have: a typo, or one newer than this code."""


def local_path() -> Path:
    """This host's own spend caps, outside git; it need not exist."""
    if named := os.getenv(LOCAL_ENV, "").strip():
        return Path(host_path(named))
    try:
        return Path(host_path(LOCAL_DEFAULT))
    except ValueError:  # no home (a bare `docker run`: HOME is "/"): no file there is normal, not a stop for every limit
        return Path("/", LOCAL_DEFAULT.removeprefix("~/"))


def spend_file() -> str:
    """The file to name when telling a person to change a spend cap: the one read here, ``~`` left as it is."""
    return os.getenv(LOCAL_ENV, "").strip() or LOCAL_DEFAULT


def agent_caps_path() -> Path:
    """This host's own caps of the standing agents, outside git; it need not exist."""
    return local_path().with_name(AGENT_CAPS_FILE)


def agent_spend_caps(checked_in: Mapping[str, float]) -> dict[str, float]:
    """*checked_in* (each standing agent's ``spend_cap_usd``) with this host's own caps over it. No file, or no line for
    an agent, leaves its checked-in cap, never none; a file that is there and can't be read or is bad is a
    ``LimitsError``. A line can't raise a cap of 0: that says the job may make no paid call, which a PR decides."""
    caps = dict(checked_in)
    if active() is not None:  # a profile's jobs, and their caps, are in its own agents.yaml
        return caps
    path = agent_caps_path()
    try:
        raw = yamlio.safe_load_unique(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if path.is_symlink():
            raise LimitsError(f"{path}: can't read: it links to a file that isn't there") from None
        return caps
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise LimitsError(f"{path}: can't read: {exc}") from exc
    if raw is None:
        return caps
    if not isinstance(raw, dict):
        raise LimitsError(f"{path}: must be a mapping of agent id to USD, got {type(raw).__name__}")
    for aid, usd_cap in raw.items():
        if isinstance(usd_cap, bool) or not isinstance(usd_cap, (int, float)) or not 0 <= usd_cap < math.inf:
            raise LimitsError(f"{path}: {aid} must be a number of 0 or more, got {usd_cap!r}")
        if aid not in caps:  # a job since removed, or a typo, whose job then has its checked-in cap
            if (note := f"{path}:{aid}") not in _warned:
                _warned.add(note)
                logger.warning("%s: no standing agent %r in config/agents.yaml: its cap is ignored", path, aid)
        elif usd_cap and not caps[aid]:
            raise LimitsError(f"{path}: {aid} may make no paid call (spend_cap_usd: 0 in config/agents.yaml): "
                              "change that in a PR")
        else:
            caps[aid] = float(usd_cap)
    return caps


def paths() -> list[Path]:
    """The files read, in order, a later one overriding: the shared file, this host's spend caps, then the active
    profile's own copy."""
    own = config_path(FILENAME, SHARED)
    return [SHARED, local_path()] if own == SHARED else [SHARED, local_path(), own]


def _flatten(raw: Any, where: Path, prefix: str = "") -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise LimitsError(f"{where}: {prefix.rstrip('.') or 'the file'} must be a mapping, got {type(raw).__name__}")
    out: dict[str, Any] = {}
    for k, v in raw.items():
        key = f"{prefix}{k}"
        flat = _flatten(v, where, key + ".") if isinstance(v, dict) else {key: v}
        if twice := sorted(out.keys() & flat.keys()):  # a dotted key beside the nested one: neither is surely meant
            raise LimitsError(f"{where}: {', '.join(twice)} is set twice, as a dotted key and nested: keep one")
        out |= flat
    return out


def _check(key: str, value: Any, where: Path) -> Any:
    if key.startswith(SCOPE_POLICY):
        if value not in TOKEN_SCOPES:
            raise LimitsError(f"{where}: {key} must be one of {', '.join(TOKEN_SCOPES)}, got {value!r}")
        return value
    if key == MOVED_OUTSIDE or key.startswith(MOVED_OUTSIDE + "."):
        raise LimitsError(f"{where}: {key}: the outside models' shares moved to config/comparisons.yaml (a "
                          "comparison per tier, salt outside-1, so no pack changes model); their budgets stay here")
    if key == MOVED_TAG:
        raise LimitsError(f"{where}: {key} moved to config/autonomy.yaml (tag.trust_max_age_hours, merge policy, "
                          "#825): move the line there, where a change waits for a person")
    if key not in SPEC and any(k.startswith(f"{key}.") for k in SPEC):
        raise LimitsError(f"{where}: {key} is a section, got {value!r}: set the keys under it, or leave the section out")
    if key not in SPEC:
        raise UnknownKey(f"{where}: unknown key {key!r} (the keys are in auditor/limits.py SPEC)")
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


def _read(path: Path, *, profile_copy: bool = False, local: bool = False,
          unknown: list[str] | None = None) -> dict[str, Any] | None:
    """The file's checked values, or None when the file does not exist. With *unknown*, a key ``SPEC`` doesn't have is
    added to it and left out, instead of refused."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if local:
            if path.is_symlink():
                raise LimitsError(f"{path}: can't read: it links to a file that isn't there (in a container only its "
                                  "directory is mounted: use a plain file)") from None
            if os.getenv(LOCAL_ENV, "").strip():  # named on purpose, so missing is a mistake: a container without the mount
                logger.warning("%s names %s, which isn't there: this host's spend caps are not applied (a container "
                               "needs it mounted at that path)", LOCAL_ENV, path)
            return None
        logger.warning("can't read %s (FileNotFoundError): using the code defaults in auditor/limits.py", path)
        return None
    except OSError as exc:
        raise LimitsError(f"{path}: can't read: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise LimitsError(f"{path}: not UTF-8 text: {exc}") from exc
    try:
        # the local file has no review or CI: a second `spend:` block would drop every cap in the first without a word
        raw = yamlio.safe_load_unique(text) if local else yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise LimitsError(f"{path}: not valid YAML: {exc}") from exc
    values: dict[str, Any] = {}
    for k, v in _flatten(raw or {}, path).items():
        try:
            values[k] = _check(k, v, path)
        except UnknownKey:
            if unknown is None:
                raise
            unknown.append(k)
    if local:
        other = sorted(k for k in values if not k.startswith(LOCAL_ONLY))
        if other:
            raise LimitsError(f"{path}: the local file sets spend caps only, not {', '.join(other)}: change "
                              "config/limits.yaml in a PR")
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
        except OSError:  # a broken link is not "no file": _read refuses it, so it must not match a cached "no file"
            out.append((str(p), -1 if p.is_symlink() else None, None))
    return tuple(out)


def _warn_retired() -> None:
    for name in sorted(os.environ):
        if name in _warned or not (name in RETIRED_ENV or name.startswith(RETIRED_PREFIX)):
            continue
        _warned.add(name)
        key = RETIRED_ENV.get(name, "spend.lanes / spend.providers")
        where = spend_file() if key.startswith("spend.") else "config/limits.yaml"
        logger.warning("%s is set but ignored: the setting is %s in %s (#501); remove it from the environment", name,
                       key, where)


def load() -> dict[str, Any]:
    """Every key in ``SPEC`` with its value: the code default, overridden by each file in ``paths()``."""
    global _cache
    files = paths()
    prof = active()
    stamp = (_stamp(files), prof.dir if prof else None)
    with _lock:
        if _cache is not None and _cache[0] == stamp:
            return _cache[1]
        _warn_retired()  # on a read of the files only: this runs on every lookup, and the walk of the environment was most of it
        values = {k: default for k, (_, default) in SPEC.items()}
        # the same files read before: this process started on a good set, so an unknown key is newer than its code
        before = _cache[1] if _cache and _cache[0][1] == stamp[1] and [f[0] for f in _cache[0][0]] == [str(p) for p in files] else None
        unknown: list[str] = []
        for i, p in enumerate(files):
            got = _read(p, local=i == 1, profile_copy=i > 1, unknown=unknown if i == 0 and before is not None else None)
            if i == 0 and unknown and before is not None:
                values.update({k: v for k, v in before.items() if k not in (got or {}) and not k.startswith(LOCAL_ONLY)})
                logger.warning("%s: left out %s, which this process's code doesn't know: the file is newer than the code "
                               "it started with (or the key is a typo). Restart it to apply them", p, ", ".join(unknown))
            if got:
                values.update(got)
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


def pack_loop_night_usd() -> dict[str, float | None]:
    """``spend.pack_loop_night_usd``: the dollars one night of the pack loop may spend on each model provider's
    sessions; None = that provider runs none."""
    return {p.id: usd(f"spend.pack_loop_night_usd.{p.id}") for p in PACK_LOOP}


def night_packs_per_severity() -> dict[str, int]:
    """``pack_loop.night_packs_per_severity``: the packs of one severity each model provider works a night at most."""
    return {p.id: count(f"pack_loop.night_packs_per_severity.{p.id}") for p in PACK_LOOP}


def hand_over_packs_per_severity() -> int:
    """``pack_loop.hand_over_packs_per_severity``: the packs of one severity each provider may work past that cap on a
    night another is down, all of them handed over from it (0 = none)."""
    return count("pack_loop.hand_over_packs_per_severity")


def shared_share_below_high_pct() -> int:
    """``pack_loop.shared_share_below_high_pct``: the percent of a provider's places in the nightly queue, per severity below
    HIGH, that go to packs another provider could also take (0 = those only it may do first throughout)."""
    return count("pack_loop.shared_share_below_high_pct")


def max_coassigned_packs() -> int:
    """``pack_loop.max_coassigned_packs``: coupled open packs co-assigned into one session at most (1 = off)."""
    return count("pack_loop.max_coassigned_packs")


def coassign_extra_pack_usd_pct() -> int:
    """``pack_loop.coassign_extra_pack_usd_pct``: % of ``per_pack_usd`` added per extra co-assigned passenger pack."""
    return count("pack_loop.coassign_extra_pack_usd_pct")


def blast_radius_hub_importers() -> int:
    """``pack_loop.blast_radius_hub_importers``: reverse-importer count above which a module is dampened as a hub."""
    return count("pack_loop.blast_radius_hub_importers")


def lane_caps() -> dict[str, float | None]:
    """Each lane's monthly cap (None = no cap)."""
    return {lane: usd(f"spend.lanes.{lane}_usd") for lane in LANE_DEFAULTS}


def provider_caps() -> dict[str, float | None]:
    """Each outside provider's monthly cap (None = no cap)."""
    return {p: usd(f"spend.providers.{p}_usd") for p in OUTSIDE_PROVIDERS}


def source() -> str:
    """The files the values come from, for status output."""
    return " + ".join(str(p) if p.exists() else f"{p} (no such file)" for p in paths())
