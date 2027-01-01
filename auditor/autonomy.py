"""Trust ranks (#61, #546 task 4): what each agent may do in each risk tier, earned on the server's records.

**Unit.** An agent × risk tier. The agent is the one whose own token ran validate_patch on a PR's exact diff
(``merge_trust.credited_agent``, the same rule for the nightly metrics and for ``decide_pr``), never an ``Agent:``
trailer. Tiers come from ``auditor/risk.py`` (LOW = LOW and INFO, MEDIUM, HIGH = HIGH and CRITICAL; an unknown
severity counts as HIGH), the same mapping the pack loop routes models by. Repo and finding class are reported beside
each unit (``by_repo``, ``by_class``) and gate nothing.

**Ranks**, lowest first: ``report`` (findings only, no PR: reached only by an override or a suspension), ``pr`` (opens
PRs a person merges: where every agent starts) and ``merge`` (merges its own PR on green CI). The config's ``ceiling``
caps every rank; it ships at ``pr``, so no agent merges until a person raises it by their own commit. A record that
would earn ``merge`` above the ceiling is still shown (``eligible_for``).

Two signals, kept apart because they fail differently (the backtests on #558):

**Harm gates the rank as a run.** Harm is the change breaking something: the PR was reverted, at any date, or a
fix-forward a person labelled ``harmful`` (``auditor/harm_labels.py``; the matcher only finds candidates). ``merge``
needs ``earn[tier]`` consecutive mature (``mature_days`` after merge) verified PRs in the tier with no harm. A PR
counts in its highest pack's tier, and only when every pack in it has validate_patch evidence. One harm event, whenever
it shows, restarts the run after that PR and drops the unit one rank. A fix-forward no one has labelled yet is
pending: it blocks promotion and never demotes; ``incomplete``, ``false_match`` and ``deferred`` labels count for
nothing.

**Effectiveness is a rate.** The fix not holding: a pack coming back under ``effectiveness_signal`` (by default
linked by ``recurrence_of`` and undisputed), per pack, over the agent's last ``effectiveness_window`` packs in the
tier (each pack in its own tier; unproven packs left out). Promotion to ``merge`` also needs the one-sided 95% upper
bound of that rate below ``effectiveness_tolerance[tier]``; at ``merge``, it demotes only when the lower bound is above
it. Under ``effectiveness_min_sample`` packs the verdict is ``short``: it blocks promotion and never demotes.

**Fresh start.** Only ``verified`` PRs count, for both signals. What came before the server's record (before_record,
unverified, credited by trailer) is shown per unit as a labelled ``prior`` and never added in.

**Model upgrade.** ``predecessors`` maps a new agent id to the one it replaces, and only a person's commit changes it.
Until its own record earns a rank, the new agent starts, per tier, one rank below its predecessor's current rank
(never below ``floor``), marked ``provisional``; its first harm ends that. An agent with no mapping starts at
``default``.

**Sensitive changes** need a person's sign-off at every rank, so they never reach ``merge``: the config's
``sensitive`` classes, path globs (auth, secrets, migrations, SQL, ``.env``, payments) and data-deletion title
patterns, plus every security pack (``risk.SECURITY_CLASSES``, or a pack title ``risk.SECURITY_TITLE`` matches). A
profile's ``sensitive`` lists can only add to the suite's. A change to the policy that gates an agent's own merge
or to the code that judges agents' work (``POLICY_PATHS``, from :mod:`auditor.protected_paths`) never reaches ``merge``
either: an agent must not merge under rules its own PR just changed, or move its own score. That list lives in code, not
in the config, so editing the config can't drop it.

**Cost never moves a rank**: nothing here reads spend.

``decide`` is what the conductor and ``ai-audit repair-pack --push`` ask before opening a PR; the kill switch
(``auditor/suspension.py``) wins over everything, then an override (by agent, tier and, to narrow it, repo: a release
freeze on one repo), then the unit's rank. A change may act only at the lowest rank its agent holds in any tier
present in its packs. ``decide_pr`` is what an agent asks before merging its own PR
(``GET /audit/autonomy/decide?repo=&pr=``). It takes nothing from the caller but the repo and the PR number: paths,
title and draft state come from GitHub, the packs, their tiers, classes and the agent from what validate_patch
resolved on that exact diff and the token that called it (``auditor/merge_trust.py``). Whatever it can't derive fails
closed: never ``merge`` when the PR can't be read, no validate_patch run backs the diff, or the PR is a draft. Answers
carry the rank and, for older callers, the old ``level`` (:data:`LEVEL_OF_RANK`). An agent merges only through the
merge route (``auditor/server_merge.py``), when decide's ``route`` block says it would (the house rules).

State is ``reports/autonomy.json`` (per unit: rank, earned rank, since, harm run and N, what restarted it and how,
the PRs still maturing, pending harm candidates, the effectiveness verdict with its counts and bounds, the prior,
provisional, eligible for). :func:`promotion_needs` is what still stands between a record and ``merge``: the rule
``_place`` promotes on, which the trust page (``auditor/trust_status.py``) shows.
``refresh`` runs nightly after the trust metrics and appends one line to ``reports/autonomy_history.jsonl``, which is
never rewritten; a (repo, class, agent) scope from before ranks is retired there with its reason.
"""
from __future__ import annotations

import fnmatch
import json
import logging
import os
import posixpath
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, TypedDict, TypeGuard, get_args

import yaml

from auditor import protected_paths, risk
from auditor.fsutil import atomic_write_text
from auditor.risk import Tier

logger = logging.getLogger(__name__)

Rank = Literal["report", "pr", "merge"]
RANKS: tuple[Rank, ...] = get_args(Rank)
# The four levels before ranks, still answered beside the rank so agents on today's house rules keep working.
Level = Literal["report", "draft_pr", "ready_pr", "auto_merge"]
LEVEL_OF_RANK: dict[Rank, Level] = {"report": "report", "pr": "ready_pr", "merge": "auto_merge"}
RecurrenceRule = Literal["any", "linked", "linked_undisputed"]
RECURRENCE_RULES: tuple[RecurrenceRule, ...] = get_args(RecurrenceRule)
RECURRENCE_RULE_MEANING: dict[RecurrenceRule, str] = {
    "any": "any pack the recurrence metric counts as regressed: a later linked pack, a later pack in the same file "
           "with a matching title, or a later scan's matching finding",
    "linked": "a later pack linked to it by governance.recurrence_of, disputed or not",
    "linked_undisputed": "a later pack linked to it by governance.recurrence_of, unless the recurrence is disputed "
                         "(the re-report was closed as wontfix, or the pack was closed as already handled)",
}
CONFIG_PATH = "config/autonomy.yaml"  # the default profile's; a profile reads only its own (auditor/profile.py)
CONFIG_ENV = "AI_AUDIT_AUTONOMY_CONFIG"
STATE_NAME = "autonomy.json"
HISTORY_NAME = "autonomy_history.jsonl"
# trust_metrics' report and its verified attribution, named here so the import goes one way (trust_metrics reads this
# module's policy; tests/test_autonomy.py pins that the two agree).
TRUST_REPORT_NAME = "trust.json"
VERIFIED = "verified"
UNCLASSIFIED = "unclassified"
UNKNOWN_AGENT = "unknown"  # trailers.UNKNOWN_AGENT
ANY = "*"
DEFAULT_EARN: dict[Tier, int] = {"LOW": 30, "MEDIUM": 60, "HIGH": 150}
RETIRED_KEYS = {"window_prs": "earn", "min_days_at_level": "earn", "thresholds": "earn and effectiveness",
                "recurrence_breaks": "effectiveness.signal (a recurrence is a rate now, never a run-breaker)",
                "unproven_breaks_run": "nothing: unproven packs count toward neither signal"}
DEFAULT_TOLERANCE = 0.06
DEFAULT_RC_AGE_NIGHTS = 3
DEFAULT_TRUST_MAX_AGE_HOURS = 1.0
MAX_TRUST_MAX_AGE_HOURS = 24.0  # a day at most: past that the check means nothing
_TAG_KEYS = ("rc_age_nights", "trust_max_age_hours", "next_version")
_VERSION = re.compile(r"^(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})$")
# A level-era value (a profile's own autonomy.yaml is laid by its owner, and may be older than ranks) read as the rank
# that permits no more than it did: draft_pr opened only drafts, which no rank does, so it reads as report.
RANK_OF_OLD_LEVEL: dict[str, Rank] = {"draft_pr": "report", "ready_pr": "pr", "auto_merge": "merge"}
_warned: set[tuple[str, str]] = set()
RETIRED_SCOPE = "retired: trust ranks per (agent, risk tier) replace (repo, class, agent) scopes (#546 task 4)"


def is_rank(v: object) -> TypeGuard[Rank]:
    return v in RANKS


def _rank(r: Rank) -> int:
    return RANKS.index(r)


# An ``overrides`` entry of the config, validated by load_config. ``*`` matches any value.
class Override(TypedDict):
    agent: str
    tier: str
    repo: str
    rank: Rank
    reason: str


@dataclass(frozen=True)
class Config:
    default: Rank = "pr"
    floor: Rank = "pr"
    ceiling: Rank = "pr"
    mature_days: int = 7
    earn: Mapping[Tier, int] = field(default_factory=lambda: dict(DEFAULT_EARN))
    effectiveness_signal: RecurrenceRule = "linked_undisputed"
    effectiveness_window: int = 300
    effectiveness_min_sample: int = 150
    effectiveness_tolerance: Mapping[Tier, float] = field(
        default_factory=lambda: {t: DEFAULT_TOLERANCE for t in risk.TIERS})
    sensitive_classes: frozenset[str] = frozenset()
    sensitive_paths: tuple[str, ...] = ()
    sensitive_titles: tuple[re.Pattern[str], ...] = ()
    predecessors: Mapping[str, str] = field(default_factory=dict)
    overrides: tuple[Override, ...] = ()
    # tagging levels (#608, auditor/server_tag.py): how many nights a nightly ages before an rc may tag it, and the
    # next version per repo, set by a person
    tag_rc_age_nights: int = DEFAULT_RC_AGE_NIGHTS
    # hours old the trust report may be when the tag route judges harm from it (#641, server_tag._fresh). Here and
    # not in config/limits.yaml: it is a threshold of the tag gate, so a change waits for a person (POLICY_PATHS)
    tag_trust_max_age_hours: float = DEFAULT_TRUST_MAX_AGE_HOURS
    tag_next_version: Mapping[str, str] = field(default_factory=dict)


# A profile (auditor/profile.py) starts at the lowest rank, and stays there: no PR opens unless the profile's own
# autonomy.yaml raises default and ceiling. Its missing keys take these values, not the suite's.
PROFILE_BASE = Config(default="report", floor="report", ceiling="report")


class ConfigRefused(ValueError):
    """``AI_AUDIT_AUTONOMY_CONFIG`` names a file other than the one the merge policy may come from (:func:`config_file`),
    or, outside a profile, that file is missing: either way no policy is read, and the routes fail closed."""


# The directories whose ``autonomy.yaml`` the variable may name: the checkout's config/ (that file is a merge-policy
# path, changed only by a reviewed PR), found from this module, never from the working directory. In a profile only
# the profile's own directory counts. A module constant, not a variable: tests add a tmp dir by monkeypatching it.
ALLOWED_ROOTS: tuple[Path, ...] = (Path(__file__).resolve().parents[1] / "config",)
POLICY_NAME = "autonomy.yaml"


def suite_file() -> Path:
    """The suite's policy file, ``CONFIG_PATH`` under the checkout this module runs from: never read relative to the
    working directory, which a caller picks."""
    return Path(__file__).resolve().parents[1] / CONFIG_PATH


def config_file() -> Path:
    """The file :func:`load_config` reads with no path: the suite's ``config/autonomy.yaml`` (in a profile, the
    profile's ``autonomy.yaml``), or ``AI_AUDIT_AUTONOMY_CONFIG`` when it resolves, symlinks followed, to exactly
    that file: ``autonomy.yaml`` in one of :data:`ALLOWED_ROOTS`, or in a profile only the profile's own. Any other
    value (another file in config/, one that doesn't exist there, the suite's file from a profile) raises
    :class:`ConfigRefused`: the merge, tag and trust decisions then fail closed, never fall back to the default.
    The path returned is the resolved one, so what was checked is what is opened."""
    from auditor.profile import active, config_path

    p = active()
    fallback = config_path(POLICY_NAME, suite_file())
    override = os.getenv(CONFIG_ENV, "").strip()
    if not override:
        return fallback
    # the directory resolved, never the file: a symlinked autonomy.yaml pointing out resolves elsewhere and is refused
    allowed = [d.resolve() / POLICY_NAME for d in ([p.dir] if p is not None else ALLOWED_ROOTS)]
    real = Path(override).expanduser().resolve()
    if real in allowed:  # a missing one is read as unset would be: refused outside a profile, the base in one
        return real
    raise ConfigRefused(
        f"{CONFIG_ENV}={override} is refused: it resolves to {real}, not {' or '.join(str(a) for a in allowed)}. "
        f"The merge policy is read only from that file; unset {CONFIG_ENV} to use {fallback}")


def load_config(path: str | Path | None = None) -> Config:
    """Read and validate the config (*path*, else :func:`config_file`: ``config/autonomy.yaml``, in a profile only
    the profile's ``autonomy.yaml``, or an ``AI_AUDIT_AUTONOMY_CONFIG`` naming that file, any other raising
    :class:`ConfigRefused`). A missing file raises :class:`ConfigRefused`, except in a profile, where it is
    ``PROFILE_BASE`` with the suite's sensitive lists; a bad one raises ValueError. What the levels left behind is read the way ``limits`` reads a retired variable: ignored or
    narrowed, never widened, with a warning naming it (:func:`_retired`)."""
    from auditor.profile import active

    in_profile = active() is not None
    base = PROFILE_BASE if in_profile else Config()
    path = path or config_file()
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        if not in_profile:
            # The suite's file holds the sensitive list itself: without it the defaults would merge an auth path on a
            # grant. Fail closed, as a profile does when the suite's list can't be read.
            raise ConfigRefused(f"{path}: missing: the sensitive list lives there, so nothing is decided without it") from None
        raw = {}  # a profile with no autonomy.yaml still keeps the suite's sensitive lists, below
    except (yaml.YAMLError, OSError, UnicodeDecodeError) as exc:  # broken YAML, bad UTF-8, a directory, unreadable
        raise ValueError(f"{path}: {exc}") from exc
    if raw is None:
        if not in_profile:
            raise ValueError(f"{path}: empty file: the sensitive list lives there, so nothing is decided without it")
        raw = {}  # an empty profile autonomy.yaml keeps PROFILE_BASE + the suite's sensitive lists
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected a mapping")  # bad config data, not a bad call
    errors: list[str] = []
    for k, new in RETIRED_KEYS.items():
        if k in raw:
            _retired(path, f"{k}: retired (#546) and ignored; see {new}")

    def rank(key: str, fallback: Rank) -> Rank:
        v = str(raw.get(key, fallback))
        if v in RANK_OF_OLD_LEVEL:
            _retired(path, f"{key}: the level {v!r} is read as the rank {RANK_OF_OLD_LEVEL[v]!r} (#546)")
            v = RANK_OF_OLD_LEVEL[v]
        if not is_rank(v):
            errors.append(f"{key}: {v!r} is not one of {RANKS}")
            return fallback
        return v

    default, ceiling, floor = rank("default", base.default), rank("ceiling", base.ceiling), rank("floor", base.floor)
    if not _rank(floor) <= _rank(default) <= _rank(ceiling):
        errors.append(f"need floor <= default <= ceiling, got {floor!r}, {default!r}, {ceiling!r}")
    mature = raw.get("mature_days", base.mature_days)
    if isinstance(mature, bool) or not isinstance(mature, int) or mature < 0:
        errors.append("mature_days: must be a non-negative integer")
        mature = base.mature_days
    earn = dict(base.earn)
    raw_earn = raw.get("earn", {})
    if not isinstance(raw_earn, dict):
        errors.append("earn: must be a mapping of tier to a number of PRs")
        raw_earn = {}
    for t, n in raw_earn.items():
        if not risk.is_tier(t):
            errors.append(f"earn: unknown tier {t!r} (known: {risk.TIERS})")
        elif isinstance(n, bool) or not isinstance(n, int) or n < 1:
            errors.append(f"earn.{t}: must be a positive integer")
        else:
            earn[t] = n
    eff = _effectiveness(raw.get("effectiveness"), base, errors)
    sens = _sensitive_lists(raw, "", errors)
    if in_profile:
        # The sensitive list is a safety rule, not a repo-set one: a profile keeps the suite's whole, and its own
        # can only add to it (`{}` or null must not empty it). A suite config that can't be read, parsed or found
        # is an error, never an empty list.
        suite = _suite_sensitive(errors)
        sens = {k: [*(suite.get(k) or []), *(x for x in sens.get(k) or [] if x not in (suite.get(k) or []))]
                for k in {*suite, *sens}}
    titles = []
    for pat in sens.get("title_patterns") or []:
        try:
            titles.append(re.compile(str(pat), re.IGNORECASE))
        except re.error as exc:
            errors.append(f"sensitive.title_patterns: {pat!r}: {exc}")
    preds = _predecessors(raw.get("predecessors"), errors)
    overrides = _overrides(raw.get("overrides", []), ceiling, errors, path)
    tag = _tag(raw.get("tag"), base, errors)
    if errors:
        raise ValueError(f"{path}: " + "; ".join(errors))
    return Config(
        default=default, floor=floor, ceiling=ceiling, mature_days=int(mature), earn=earn, **eff,
        sensitive_classes=frozenset(str(c) for c in sens.get("classes") or []),
        sensitive_paths=tuple(str(p) for p in sens.get("paths") or []),
        sensitive_titles=tuple(titles), predecessors=preds, overrides=tuple(overrides), **tag)


def _tag(raw: Any, base: Config, errors: list[str]) -> dict[str, Any]:
    """The ``tag`` section (#608): ``rc_age_nights`` (a positive integer), ``trust_max_age_hours`` (more than 0, at
    most :data:`MAX_TRUST_MAX_AGE_HOURS`) and ``next_version`` (repo name -> ``X.Y.Z``, plain numbers, no ``v`` and no
    suffix). Anything else is an error, never guessed at."""
    out: dict[str, Any] = {"tag_rc_age_nights": base.tag_rc_age_nights, "tag_next_version": dict(base.tag_next_version),
                           "tag_trust_max_age_hours": base.tag_trust_max_age_hours}
    if raw is None:
        return out
    if not isinstance(raw, dict):
        errors.append("tag: must be a mapping")
        return out
    for k in raw:
        if k not in _TAG_KEYS:
            errors.append(f"tag.{k}: unknown key (known: {_TAG_KEYS})")
    age = raw.get("rc_age_nights", base.tag_rc_age_nights)
    if isinstance(age, bool) or not isinstance(age, int) or age < 1:
        errors.append("tag.rc_age_nights: must be a positive integer")
    else:
        out["tag_rc_age_nights"] = age
    hours = raw.get("trust_max_age_hours", base.tag_trust_max_age_hours)
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not 0 < hours <= MAX_TRUST_MAX_AGE_HOURS:
        errors.append(f"tag.trust_max_age_hours: must be a number above 0, at most {MAX_TRUST_MAX_AGE_HOURS:g}")
    else:
        out["tag_trust_max_age_hours"] = float(hours)
    nv = raw.get("next_version", {})
    if nv is None:
        nv = {}
    if not isinstance(nv, dict):
        errors.append("tag.next_version: must be a mapping of repo name to X.Y.Z")
        return out
    for repo, v in nv.items():
        if not isinstance(repo, str) or not repo or "/" in repo or repo == ANY:
            errors.append(f"tag.next_version: {repo!r} is not a repo name")
        elif not isinstance(v, str) or not _VERSION.match(v):
            errors.append(f"tag.next_version.{repo}: {v!r} must be a version X.Y.Z (quoted, no v, no suffix)")
        else:
            out["tag_next_version"][repo] = v
    return out


_SENSITIVE_KEYS = ("classes", "paths", "title_patterns")
_EFFECTIVENESS_KEYS = ("signal", "window", "min_sample", "tolerance")


def _effectiveness(raw: Any, base: Config, errors: list[str]) -> dict[str, Any]:
    """The ``effectiveness`` section: which recurrences count, the rolling window of packs, its minimum sample and
    the tolerance (one number for every tier, or one per tier)."""
    out: dict[str, Any] = {"effectiveness_signal": base.effectiveness_signal,
                           "effectiveness_window": base.effectiveness_window,
                           "effectiveness_min_sample": base.effectiveness_min_sample,
                           "effectiveness_tolerance": dict(base.effectiveness_tolerance)}
    if raw is None:
        return out
    if not isinstance(raw, dict):
        errors.append("effectiveness: must be a mapping")
        return out
    for k in raw:
        if k not in _EFFECTIVENESS_KEYS:
            errors.append(f"effectiveness.{k}: unknown key (known: {_EFFECTIVENESS_KEYS})")
    sig = raw.get("signal", base.effectiveness_signal)
    if sig in RECURRENCE_RULES:
        out["effectiveness_signal"] = sig
    else:
        errors.append(f"effectiveness.signal: {sig!r} is not one of {RECURRENCE_RULES}")
    for key in ("window", "min_sample"):
        v = raw.get(key, out[f"effectiveness_{key}"])
        if isinstance(v, bool) or not isinstance(v, int) or v < 1:
            errors.append(f"effectiveness.{key}: must be a positive integer")
        else:
            out[f"effectiveness_{key}"] = v
    if out["effectiveness_min_sample"] > out["effectiveness_window"]:
        errors.append("effectiveness.min_sample: can't exceed the window")
    tol = raw.get("tolerance", None)
    if tol is not None:
        per = tol if isinstance(tol, dict) else {t: tol for t in risk.TIERS}
        for t, v in per.items():
            if not risk.is_tier(t):
                errors.append(f"effectiveness.tolerance: unknown tier {t!r} (known: {risk.TIERS})")
            elif isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v < 1:
                errors.append(f"effectiveness.tolerance.{t}: must be a rate between 0 and 1")
            else:
                out["effectiveness_tolerance"][t] = float(v)
    return out


def _sensitive_lists(raw: dict, where: str, errors: list[str]) -> dict[str, list[str]]:
    """The ``sensitive`` lists of a config mapping. ``irreversible``, their name before ranks, is read too and
    joined to them, so an older profile's list still counts."""
    out: dict[str, list[str]] = {}
    for key in ("sensitive", "irreversible"):
        sec = raw.get(key)
        if sec is None:
            continue
        if not isinstance(sec, dict):
            errors.append(f"{where}{key}: must be a mapping")
            continue
        for k, v in _string_lists(sec, f"{where}{key}", errors).items():
            out[k] = [*out.get(k, []), *(x for x in v if x not in out.get(k, []))]
    return out


def _suite_sensitive(errors: list[str]) -> dict[str, list[str]]:
    """The suite's ``sensitive`` lists, the floor a profile can't remove. Any failure to read it (missing,
    unreadable, empty, broken YAML, not a mapping) goes to *errors*: a profile must not run with the list gone."""
    try:
        raw = yaml.safe_load(suite_file().read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        errors.append(f"the suite's sensitive list can't be read from {CONFIG_PATH}: {exc}")
        return {}
    if raw is None:
        errors.append(f"the suite's sensitive list can't be read from {CONFIG_PATH}: empty file")
        return {}
    if not isinstance(raw, dict):
        errors.append(f"the suite's sensitive list can't be read from {CONFIG_PATH}: expected a mapping")
        return {}
    return _sensitive_lists(raw, f"{CONFIG_PATH}: ", errors)


def _string_lists(sec: dict, where: str, errors: list[str]) -> dict[str, list[str]]:
    """*sec*'s known keys, each a list of strings. Anything else is an error, never iterated: a scalar
    (``classes: deploy``) would split into characters and quietly drop the class from the list, and a null (a bare
    ``classes:``) would empty it. "No entries" is an explicit ``[]``."""
    out: dict[str, list[str]] = {}
    for k, v in sec.items():
        if k not in _SENSITIVE_KEYS:
            errors.append(f"{where}.{k}: unknown key (known: {_SENSITIVE_KEYS})")
        elif not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            errors.append(f"{where}.{k}: must be a list of strings, got {v!r}")
        else:
            out[k] = v
    return out


def _predecessors(raw: Any, errors: list[str]) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        errors.append("predecessors: must be a mapping of new agent id to the agent id it replaces")
        return {}
    out: dict[str, str] = {}
    for new, old in raw.items():
        n, o = _agent(str(new)), _agent(str(old or ""))
        if n != str(new) or o != str(old) or UNKNOWN_AGENT in (n, o):
            errors.append(f"predecessors: {new!r}: {old!r}: both must be canonical agent ids (<tool>[:<model>])")
        elif n == o:
            errors.append(f"predecessors: {new!r} can't be its own predecessor")
        else:
            out[n] = o
    for start in out:  # a chain is fine (a → b → c); a cycle would inherit from itself
        seen, cur = {start}, out[start]
        while cur in out:
            if cur in seen:
                errors.append(f"predecessors: a cycle through {start!r}")
                break
            seen.add(cur)
            cur = out[cur]
    return out


def _retired(path: str | Path, what: str) -> None:
    """Warn, once per file and item, that a level-era item was ignored or narrowed."""
    if (str(path), what) not in _warned:
        _warned.add((str(path), what))
        logger.warning("%s: %s", path, what)


def _overrides(raw: Any, ceiling: Rank, errors: list[str], path: str | Path = CONFIG_PATH) -> list[Override]:
    if not isinstance(raw, list):
        errors.append("overrides: must be a list")
        return []
    out: list[Override] = []
    for i, o in enumerate(raw):
        old = isinstance(o, dict) and "rank" not in o and o.get("level") in (*RANK_OF_OLD_LEVEL, "report")
        if old:  # a level-era pin: its level read as a rank that permits no more; its class is handled below
            o = {**o, "rank": RANK_OF_OLD_LEVEL.get(str(o["level"]), "report")}
            _retired(path, f"overrides[{i}]: level {o['level']!r} is read as rank {o['rank']!r} (#546)")
        if not isinstance(o, dict) or not is_rank(rk := o.get("rank")) or not o.get("reason"):
            errors.append(f"overrides[{i}]: needs a rank (one of {RANKS}) and a reason")
            continue
        if "level" in o and not old:
            errors.append(f"overrides[{i}]: give rank, not level")
            continue
        if "class" in o and (cls := str(o.get("class") or ANY)) != ANY:
            # Class no longer keys an override. One that raised a class to merge is dropped (dropping a raise never
            # widens anything). Any other holds over the whole unit, at the lowest rank: a rank between the floor
            # and merge may have been a raise for its class (the floor can sit below it), and applied unit-wide it
            # would raise every class in the unit; at the lowest rank it only ever narrows.
            if rk == "merge":
                _retired(path, f"overrides[{i}]: a raise keyed by class {cls!r} is ignored (#546)")
                continue
            if rk != RANKS[0]:
                _retired(path, f"overrides[{i}]: class {cls!r} no longer keys an override; its {rk!r} pin is read "
                               f"as {RANKS[0]!r} for the whole unit, which never raises a class it didn't name (#546)")
                rk = RANKS[0]
            else:
                _retired(path, f"overrides[{i}]: class {cls!r} no longer keys an override; its {rk!r} pin holds for "
                               "the whole unit (#546)")
        if _rank(rk) > _rank(ceiling):  # below the floor is allowed: that is how a unit gets `report`
            if not old:
                errors.append(f"overrides[{i}]: rank {rk!r} is above the ceiling {ceiling!r}")
                continue
            _retired(path, f"overrides[{i}]: capped at the ceiling {ceiling!r}")
            rk = ceiling
        selectors: dict[str, str] = {}
        bad_sel = False
        for key in ("agent", "tier", "repo"):
            if key not in o or o[key] is None:
                selectors[key] = ANY
            elif isinstance(o[key], str) and o[key]:
                selectors[key] = o[key]
            else:
                errors.append(f"overrides[{i}]: {key} {o[key]!r} must be a non-empty string")
                bad_sel = True
        if bad_sel:
            continue
        agent, tier, repo = selectors["agent"], selectors["tier"], selectors["repo"]
        if agent != ANY and _agent(agent) != agent:
            errors.append(f"overrides[{i}]: agent {agent!r} is not a canonical agent id (<tool>[:<model>])")
            continue
        if tier != ANY and not risk.is_tier(tier):
            errors.append(f"overrides[{i}]: tier {tier!r} is not one of {risk.TIERS}")
            continue
        out.append({"agent": agent, "tier": tier, "repo": repo, "rank": rk, "reason": str(o["reason"])})
    return out


def _agent(agent: str) -> str:
    """The canonical agent id, or ``unknown`` for none or one that can't be an id."""
    from auditor.trailers import parse_agent

    return parse_agent(agent) or UNKNOWN_AGENT


def unit_key(agent: str, tier: str) -> str:
    """``agent/tier``: the trust unit. Agent ids hold no ``/`` (``trailers.parse_agent``)."""
    return f"{_agent(agent)}/{tier}"


def _override(cfg: Config, agent: str, tier: str, repo: str = ANY) -> Override | None:
    """The most specific override for *agent* in *tier* (and *repo*): an exact repo first, then an exact agent, then
    an exact tier. With *repo* ``*`` (the nightly refresh, which has no repo) only overrides for any repo apply."""
    hits = [o for o in cfg.overrides if o["agent"] in (agent, ANY) and o["tier"] in (tier, ANY)
            and o["repo"] in (repo, ANY)]
    return max(hits, key=lambda o: (o["repo"] != ANY, o["agent"] != ANY, o["tier"] != ANY), default=None)


# ── the nightly step ─────────────────────────────────────────────────────────

def _parse(ts: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _by_merged(pr: Mapping[str, Any]) -> tuple[bool, datetime]:
    """Oldest real merge time first. String order is wrong once offsets or fractional seconds differ
    (``.`` sorts before ``Z``). A missing or unparseable ``merged_at`` sorts first and never counts."""
    merged = _parse(pr.get("merged_at"))
    return (merged is not None, merged or datetime.min.replace(tzinfo=UTC))


def came_back_counts(c: Mapping[str, Any], signal: RecurrenceRule) -> bool:
    """Whether a pack's coming back (``trust_metrics.recurrence_metric``'s ``came_back`` entry) counts under
    *signal* (:data:`RECURRENCE_RULE_MEANING`)."""
    return {"any": c.get("kind") == "regressed",
            "linked": c.get("source") == "link",
            "linked_undisputed": c.get("source") == "link" and c.get("kind") == "regressed"}[signal]


def _fix_candidates(pr: Mapping[str, Any]) -> list[str]:
    """The PR's fix-forwards as harm-candidate ids (``harm_labels.candidate_id``): each sha once, and never one
    derived from a missing or empty sha (every such entry would share the one id, and a label on it would speak for
    all of them)."""
    from auditor.harm_labels import candidate_id

    url = str(pr.get("url") or "")
    fcs = pr.get("fix_commits") or [{"sha": s} for s in pr.get("fixes") or []]
    out: list[str] = []
    for fc in fcs:
        sha = str(fc.get("sha") or "") if isinstance(fc, dict) else ""
        if not sha:
            logger.info("%s: a fix-forward without a sha names no candidate", url)
            continue
        cid = candidate_id(url, sha)
        if cid not in out:
            out.append(cid)
    return out


def harm_event(pr: Mapping[str, Any], labels: Mapping[str, str]) -> tuple[dict[str, Any] | None, list[str]]:
    """``(the harm, or None, its unlabelled fix-forward candidates)``: harm is a revert at any date, or a
    fix-forward a person labelled ``harmful``. A candidate labelled anything else is nothing. The
    harm says ``why`` in words and its ``kind``: ``revert`` (with the ``reverts`` shas) or ``harm_label`` (with the
    labelled ``candidate``)."""
    pending = []
    if pr.get("reverts"):
        shas = [str(s) for s in pr["reverts"]]
        return {"why": f"reverted ({', '.join(s[:9] for s in shas[:3])})", "kind": "revert", "reverts": shas}, []
    for cid in _fix_candidates(pr):
        lab = labels.get(cid)
        if lab == "harmful":
            return {"why": f"fix-forward {cid.rsplit('@', 1)[-1][:9]} labelled harmful by a person",
                    "kind": "harm_label", "candidate": cid}, []
        if lab is None:
            pending.append(cid)
    return None, pending


def harm(pr: Mapping[str, Any], labels: Mapping[str, str]) -> tuple[str, list[str]]:
    """``(why it harmed, or "", its unlabelled fix-forward candidates)`` (:func:`harm_event` in words)."""
    ev, pending = harm_event(pr, labels)
    return (ev["why"] if ev else ""), pending


@dataclass
class Run:
    """A unit's harm record from its PRs (:func:`assess`)."""
    run: int = 0  # consecutive mature verified PRs with no harm, since the last harm
    last_harm: dict[str, Any] | None = None  # {pr, why, at}: what restarted the run
    harms: int = 0
    prs: int = 0  # verified, observed PRs
    pending: int = 0  # since the last harm: not mature yet
    unproven: int = 0  # since the last harm: a pack without validate_patch evidence (the PR doesn't count)
    fixed_forward: int = 0
    candidates: list[str] = field(default_factory=list)  # since the last harm: fix-forwards no person has labelled
    not_counted: int = 0  # PRs in the unit that never count: not verified, or no mirror to look for reverts in
    # since the last harm, the ``pending`` PRs: {pr, merged_at, matures_at}, oldest first (reporting only)
    maturing: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {**self.__dict__, "candidates": list(self.candidates), "maturing": [dict(m) for m in self.maturing]}


def assess(prs: Iterable[Mapping[str, Any]], cfg: Config, now: datetime,
           labels: Mapping[str, str] | None = None) -> Run:
    """Walk a unit's PRs oldest first. Only ``verified``, observed PRs count; harm restarts the run whenever it
    shows (a revert a month on still counts)."""
    labels = labels or {}
    r = Run()
    for pr in sorted(prs, key=_by_merged):
        merged = _parse(pr.get("merged_at"))
        if pr.get("attribution") != VERIFIED or not pr.get("observed") or merged is None:
            r.not_counted += 1
            continue
        r.prs += 1
        r.fixed_forward += bool(pr.get("fixes"))
        ev, cands = harm_event(pr, labels)
        if ev:
            r.harms += 1
            r.run, r.pending, r.unproven, r.candidates, r.maturing = 0, 0, 0, [], []
            r.last_harm = {"pr": pr.get("url"), "at": pr.get("merged_at"), **ev}
            continue
        r.candidates += cands
        if now - merged < timedelta(days=cfg.mature_days):
            r.pending += 1
            r.maturing.append({"pr": pr.get("url"), "merged_at": pr.get("merged_at"),
                               "matures_at": (merged + timedelta(days=cfg.mature_days)).isoformat()})
        elif pr.get("unproven"):
            r.unproven += 1
        else:
            r.run += 1
    return r


Verdict = Literal["short", "below", "unclear", "above"]


def effectiveness(prs: Iterable[Mapping[str, Any]], tier: Tier, cfg: Config, now: datetime) -> dict[str, Any]:
    """The tier's fix-didn't-hold rate over the agent's last ``effectiveness_window`` packs in it: packs (in their
    own tier, whatever PR carried them) from verified, observed PRs merged ``mature_days`` ago or more, each with
    validate_patch evidence; a pack counts as failed when it came back under ``effectiveness_signal``. The verdict:
    ``short`` under ``effectiveness_min_sample`` packs (blocks promotion, never demotes), ``below`` when the one-sided
    95% upper bound is under the tolerance (may promote), ``above`` when the lower bound is over it (demotes from
    merge), ``unclear`` otherwise (holds whatever rank the unit has)."""
    from auditor.binomial import interval

    packs: list[tuple[str, bool]] = []
    for pr in sorted(prs, key=_by_merged):
        merged = _parse(pr.get("merged_at"))
        if (pr.get("attribution") != VERIFIED or not pr.get("observed") or merged is None
                or now - merged < timedelta(days=cfg.mature_days)):
            continue
        back = {str(c.get("pack")) for c in pr.get("came_back") or []
                if came_back_counts(c, cfg.effectiveness_signal)}
        unproven = set(pr.get("unproven") or [])
        for pid, t in (pr.get("pack_tiers") or {}).items():
            if t == tier and pid not in unproven:
                packs.append((pid, pid in back))
    window = packs[-cfg.effectiveness_window:]
    n, k = len(window), sum(1 for _p, b in window if b)
    tol = cfg.effectiveness_tolerance[tier]
    lo, hi = interval(k, n, 0.95) if n else (0.0, 1.0)
    verdict: Verdict = ("short" if n < cfg.effectiveness_min_sample else "below" if hi < tol
                        else "above" if lo > tol else "unclear")
    return {"verdict": verdict, "came_back": k, "packs": n, "rate": round(k / n, 4) if n else None,
            "lower": round(lo, 4), "upper": round(hi, 4), "tolerance": tol, "window": cfg.effectiveness_window,
            "min_sample": cfg.effectiveness_min_sample, "signal": cfg.effectiveness_signal}


def upper_bound(run: int) -> float:
    """The 95% upper bound on a harm rate that *run* PRs in a row with no harm show (``auditor/binomial.py``)."""
    from auditor.binomial import interval

    return round(interval(0, run)[1], 4) if run else 1.0


UNKNOWN_REASON = "PRs credited to no agent earn nothing (validate_patch with your own agent token)"


def promotion_needs(n: int, run: int, candidates: int, eff: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What still stands between a unit's record and ``merge``, each ``{code, text, ...counts}`` in the order
    :func:`_place` checks them; empty when the record earns it (the ceiling, an override or a suspension can still
    hold it). *n* is the tier's ``earn``, *run* the harm run, *candidates* the fix-forwards waiting for a label, *eff*
    :func:`effectiveness`'s verdict. ``_place`` promotes on exactly this list being empty, and the trust page
    (``auditor/trust_status.py``) shows it, so the two can't disagree."""
    out: list[dict[str, Any]] = []
    if run < n:
        out.append({"code": "harm_run", "more": n - run, "have": run, "need": n,
                    "text": f"needs {n - run} more mature verified PR(s) with no harm ({run} of {n})"})
    if candidates:
        out.append({"code": "harm_labels", "more": candidates,
                    "text": f"{candidates} fix-forward(s) waiting for a person's harm label"})
    verdict, packs, need = eff["verdict"], int(eff["packs"]), int(eff["min_sample"])
    if verdict == "short":
        out.append({"code": "effectiveness_short", "more": need - packs, "have": packs, "need": need,
                    "text": f"needs {need - packs} more verified pack(s) before effectiveness can be judged "
                            f"({packs} of {need})"})
    elif verdict != "below":
        out.append({"code": f"effectiveness_{verdict}",
                    "text": f"effectiveness {verdict}: the 95% upper bound {eff['upper']:.1%} is not below the "
                            f"tolerance {eff['tolerance']:.0%}"})
    return out


def _place(cfg: Config, agent: str, tier: Tier, run: Run, eff: Mapping[str, Any], was: Rank | None,
           pred: dict[str, Any] | None) -> dict[str, Any]:
    """A unit's earned rank (before any override or the ceiling): ``merge`` needs a harm run of ``earn[tier]``, no
    pending harm candidate and the effectiveness verdict ``below``; once there it stays until harm or ``above``
    (hysteresis: *was* is the earned rank last night). Else the default, or one below a predecessor."""
    n = cfg.earn[tier]
    out: dict[str, Any] = {"rank": cfg.default, "provisional": False, "inherited_from": None}
    if agent == UNKNOWN_AGENT:
        out["reason"] = UNKNOWN_REASON
        return out
    harm_ok = run.run >= n
    verdict = eff["verdict"]
    rate = (f"effectiveness {verdict} ({eff['came_back']}/{eff['packs']} came back, 95% bounds "
            f"{eff['lower']:.1%}–{eff['upper']:.1%} vs tolerance {eff['tolerance']:.0%})")
    if was == "merge" and harm_ok and verdict != "above":
        out.update(rank="merge", reason=f"holds merge: harm run {run.run} of {n}; {rate}")
    elif not promotion_needs(n, run.run, len(run.candidates), eff):
        out.update(rank="merge", reason=f"earned: {run.run} mature verified PRs with no harm (needs {n}); {rate}")
    else:
        why = [f"harm run {run.run} of {n}"]
        if run.last_harm:
            why.append(f"restarted after {run.last_harm['pr']}: {run.last_harm['why']}")
        if run.candidates:
            why.append(f"{len(run.candidates)} fix-forward(s) waiting for a person's harm label")
        why.append(rate)
        if was == "merge":
            why.insert(0, "demoted: " + ("harm" if not harm_ok else "effectiveness above tolerance"))
        out["reason"] = "; ".join(why)
        if pred is not None and not run.harms:
            inherited = RANKS[max(_rank(cfg.floor), _rank(pred["rank"]) - 1)]
            if _rank(pred["rank"]) > _rank(cfg.default) and _rank(inherited) >= _rank(out["rank"]):
                out.update(rank=inherited, provisional=True, inherited_from=pred["agent"],
                           reason=f"provisional: one rank below {pred['agent']} ({pred['rank']}) until its own "
                                  f"record earns it; {out['reason']}")
    return out


def load_state(output_dir: str | Path) -> dict[str, Any]:
    """``autonomy.json``. Its ``units``, or none; a state from before ranks keeps its ``scopes`` for retirement.

    A missing file, or a state with no ``units`` key, is empty. A read or parse failure, or a ``units`` that is
    not an object, raises, so the next save cannot replace a live file with ``{"units": {}}``."""
    path = Path(output_dir) / STATE_NAME
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"units": {}}
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path} is not valid UTF-8") from exc
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise TypeError(f"{path} is not a JSON object")
    if "units" not in data:
        data["units"] = {}
    elif not isinstance(data["units"], dict):
        raise TypeError(f"{path} has a units value that is not a JSON object")
    return data


def _prior(u: Mapping[str, Any], cfg: Config) -> dict[str, Any] | None:
    """The before-records prior (``trust_metrics.unit_metric``): trailer-attributed, shown, never added in."""
    p = u.get("prior")
    if not isinstance(p, dict):
        return None
    back = (p.get("came_back") or {}).get(cfg.effectiveness_signal, 0)
    packs = int(p.get("packs") or 0)
    rate = back / packs if packs else None
    text = (f"before records (by trailer, never added in): {p.get('prs', 0)} PRs, {p.get('reverted', 0)} reverted, "
            f"{p.get('fixed_forward', 0)} fixed forward; " + (f"raw rate {rate:.1%} ({back}/{packs} packs)"
                                                              if rate is not None else "no packs"))
    return {**p, "rate": round(rate, 4) if rate is not None else None, "text": text}


def compute(by_unit: Mapping[str, Mapping[str, Any]], cfg: Config, now: datetime,
            prev: Mapping[str, Any] | None = None, labels: Mapping[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """Every unit's state from ``trust_metrics.unit_metric``'s PR facts and the harm labels. *prev* (the last
    state's ``units``) keeps each unchanged rank's ``since`` and the earned rank effectiveness holds against.
    Writes nothing."""
    prev = prev or {}
    labels = labels or {}
    by_agent: dict[str, list[Mapping[str, Any]]] = {}
    facts: dict[str, Mapping[str, Any]] = {}
    for u in by_unit.values():
        agent, ut = _agent(str(u.get("agent") or "")), u.get("tier")
        if not risk.is_tier(ut):
            continue
        facts[unit_key(agent, ut)] = u
        by_agent.setdefault(agent, []).extend(u.get("prs") or [])
    keys = set(facts)
    for agent, prs in by_agent.items():  # a tier the agent has packs in but no PR of its own yet
        keys |= {unit_key(agent, t) for pr in prs for t in (pr.get("pack_tiers") or {}).values() if risk.is_tier(t)}
    # a successor with no PRs yet still has a rank. One pass drops a successor visited before its
    # predecessor is in keys, so repeat until a chain (c → b → a) has landed whatever the dict order.
    while True:
        before = len(keys)
        for new, old in cfg.predecessors.items():
            keys |= {unit_key(new, t) for t in risk.TIERS if unit_key(old, t) in keys}
        if len(keys) == before:
            break
    runs: dict[str, tuple[str, Tier, Run, dict[str, Any]]] = {}
    for key in keys:
        agent, tier_s = key.rsplit("/", 1)
        tier: Tier = tier_s if risk.is_tier(tier_s) else risk.UNKNOWN_SEVERITY_TIER
        u = facts.get(key) or {}
        runs[key] = (agent, tier, assess(u.get("prs") or [], cfg, now, labels),
                     effectiveness(by_agent.get(agent, []), tier, cfg, now))
    placed: dict[str, dict[str, Any]] = {}

    def place(key: str) -> dict[str, Any]:  # predecessors first; load_config refuses a cycle
        if key not in placed:
            agent, tier, run, eff = runs[key]
            pk = unit_key(cfg.predecessors[agent], tier) if agent in cfg.predecessors else ""
            pred = {**place(pk), "agent": cfg.predecessors[agent]} if pk in runs else None
            was = (prev.get(key) or {}).get("earned")
            placed[key] = _place(cfg, agent, tier, run, eff, was if is_rank(was) else None, pred)
        return placed[key]

    out: dict[str, dict[str, Any]] = {}
    for key in sorted(runs):
        agent, tier, run, eff = runs[key]
        p = place(key)
        rank: Rank = p["rank"]
        earned, reason = rank, p["reason"]
        if pin := _override(cfg, agent, tier):
            rank, reason = pin["rank"], f"pinned: {pin['reason']}"
        elif _rank(rank) > _rank(cfg.ceiling):
            rank, reason = cfg.ceiling, f"held at the ceiling ({cfg.ceiling}); {reason}"
        was = prev.get(key) or {}
        since = was.get("since") if was.get("rank") == rank and was.get("since") else now.isoformat()
        n = cfg.earn[tier]
        u = facts.get(key) or {}
        out[key] = {
            "agent": agent, "tier": tier, "rank": rank, "since": since, "reason": reason, "earned": earned,
            "eligible_for": earned if _rank(earned) > _rank(rank) else None,
            "provisional": p["provisional"], "inherited_from": p["inherited_from"],
            "n": n, "run": run.run, "to_go": max(0, n - run.run),
            "run_bounds_harm_below": upper_bound(run.run), "n_bounds_harm_below": upper_bound(n),
            **{k: v for k, v in run.as_dict().items() if k != "run"},
            "effectiveness": eff, "prior": _prior(u, cfg),
            "by_repo": dict(u.get("by_repo") or {}), "by_class": dict(u.get("by_class") or {}),
        }
    return out


def refresh(output_dir: str | Path, *, trust_report: dict[str, Any] | None = None, cfg: Config | None = None,
            now: datetime | None = None, labels: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Recompute every unit from the trust report's ``by_unit`` and the harm labels, write ``autonomy.json`` and
    append to the history."""
    from auditor import harm_labels

    out = Path(output_dir)
    cfg = cfg or load_config()
    now = now or datetime.now(UTC)
    if trust_report is None:
        try:
            trust_report = json.loads((out / TRUST_REPORT_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            trust_report = {}
    report = trust_report if isinstance(trust_report, dict) else {}
    if not isinstance(report.get("by_unit"), dict):
        raise ValueError("the trust report has no by_unit (from before ranks): refresh the trust metrics first")
    # strict: an unreadable label file raises (yesterday's ranks stay) rather than drop every harmful label
    labels = harm_labels.harm_map(out, strict=True) if labels is None else labels
    prev_state = load_state(out)
    prev = prev_state["units"]
    units = compute(report["by_unit"], cfg, now, prev, labels)
    changes = [{"scope": key, "from": (s or {}).get("level"), "to": None, "reason": RETIRED_SCOPE}
               for key, s in sorted((prev_state.get("scopes") or {}).items())]
    for key, u in units.items():
        was = (prev.get(key) or {}).get("rank")
        if was != u["rank"]:
            changes.append({"unit": key, "from": was, "to": u["rank"], "reason": u["reason"]})
    state = {"generated_at": now.isoformat(), "model": "ranks: harm run + effectiveness rate", "default": cfg.default,
             "floor": cfg.floor, "ceiling": cfg.ceiling, "mature_days": cfg.mature_days, "earn": dict(cfg.earn),
             "effectiveness": {"signal": cfg.effectiveness_signal, "window": cfg.effectiveness_window,
                               "min_sample": cfg.effectiveness_min_sample,
                               "tolerance": dict(cfg.effectiveness_tolerance)},
             "pending_harm_candidates": sorted({c for u in units.values() for c in u["candidates"]}),
             "units": units}
    atomic_write_text(out / STATE_NAME, json.dumps(state, indent=1))
    with (out / HISTORY_NAME).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": now.isoformat(), "changes": changes,
                             "ranks": dict(Counter(u["rank"] for u in units.values())),
                             "eligible": sorted(k for k, u in units.items() if u["eligible_for"])}) + "\n")
    return state


def refresh_quietly(output_dir: str | Path) -> dict[str, Any]:
    """Pipeline tail: never fails the run. A bad config keeps yesterday's ranks and says why."""
    try:
        state = refresh(output_dir)
    except Exception as exc:  # the ranks stay as they were; the log says why
        logger.warning("autonomy refresh failed: %s", exc, exc_info=True)
        return {"error": str(exc)[:300]}
    return {"units": len(state["units"]), "ranks": dict(Counter(u["rank"] for u in state["units"].values()))}


# ── asking ───────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Decision:
    rank: Rank
    reason: str
    unit: str
    sensitive: bool = False
    eligible_for: Rank | None = None
    provisional: bool = False
    tiers: tuple[tuple[str, str], ...] = ()  # every tier present in the change, with the rank it allows there

    @property
    def level(self) -> Level:
        """The answer as one of the four levels before ranks (:data:`LEVEL_OF_RANK`)."""
        return LEVEL_OF_RANK[self.rank]

    @property
    def may_open_pr(self) -> bool:
        return self.rank != "report"

    @property
    def may_merge(self) -> bool:
        return self.rank == "merge"

    @property
    def draft(self) -> bool:
        """Open the PR as a draft: a sensitive change (house rules), never because of the rank."""
        return self.sensitive and self.may_open_pr

    @property
    def scope(self) -> str:
        return self.unit

    def as_dict(self) -> dict[str, Any]:
        return {"rank": self.rank, "level": self.level, "may_open_pr": self.may_open_pr, "may_merge": self.may_merge,
                "reason": self.reason, "unit": self.unit, "scope": self.unit, "sensitive": self.sensitive,
                "irreversible": self.sensitive, "eligible_for": self.eligible_for, "provisional": self.provisional,
                "tiers": dict(self.tiers)}


# What an agent may never merge (fnmatch globs, any repo): the merge rules, and the code that judges changes.
POLICY_PATHS: tuple[str, ...] = (*protected_paths.MERGE_POLICY, *protected_paths.JUDGES)


def policy_reason(paths: Sequence[str]) -> str:
    """Why a change touches the merge policy or a judge of agents' work (``POLICY_PATHS``), or ""."""
    for p in paths:
        # normalise "./", doubled slashes and "..": fnmatch sees the path as written, so "auditor//reland.py" missed
        p = posixpath.normpath(p.strip())
        hit = next((g for g in POLICY_PATHS if fnmatch.fnmatch(p.lower(), g)), None)
        if hit:
            return f"{p} matches {hit}"
    return ""


# The sensitive globs that match a word in a file's name. The others (migrations, SQL, .env, and any glob added later)
# name a place or a kind of file, and hold a test file like any other.
NAME_WORD_GLOBS = frozenset({"*auth*", "*secret*", "*credential*", "*payment*", "*billing*", "*invoice*", "*stripe*",
                             "*checkout*"})


def named_only(cfg: Config, classes: Iterable[str], paths: Sequence[str], pack_titles: Iterable[str],
               kept_tests: Iterable[str]) -> frozenset[str]:
    """The *paths* whose name is the only sensitive thing about them: test files in *kept_tests*
    (``merge_trust.kept_tests``, from the diff) that no rule but :data:`NAME_WORD_GLOBS` names. None at all with a
    security or sensitive class, or a pack whose title can't be read. ``pr_labeller.sensitive`` asks here too."""
    if any(c in risk.SECURITY_CLASSES or c in cfg.sensitive_classes for c in classes) or any(
            not (t or "").strip() for t in pack_titles):
        return frozenset()
    held = (*POLICY_PATHS, *protected_paths.AGENT_TEXT, ".github/*",
            *(g for g in cfg.sensitive_paths if g.lower() not in NAME_WORD_GLOBS))
    return frozenset(p for p in set(kept_tests).intersection(paths)
                     if not any(fnmatch.fnmatch(p.lower(), g.lower()) for g in held))


def sensitive_reason(cfg: Config, classes: Iterable[str], paths: Sequence[str], title: str, *,
                     pack_titles: Iterable[str] = (), kept_tests: Iterable[str] = ()) -> str:
    """Why a change is sensitive, so a person signs it off at every rank, or "": a security class
    (``risk.SECURITY_CLASSES``) or a ``sensitive`` class, a sensitive path glob, a data-deletion *title* or pack
    title, or a pack title with a security word (``risk.SECURITY_TITLE``). A pack's PR title is built from facts,
    not from its finding's title (#311), so the finding's own words are matched here as a pack title.

    *kept_tests* are the changed test files the diff shows only keep or strengthen their tests. One is no sensitive
    path for a word in its name, and a change of nothing else isn't held by a word in a title (:func:`named_only`). A
    caller with only paths leaves it out and gets the strict answer."""
    classes, pack_titles = list(classes), list(pack_titles)
    for c in classes:
        if c in risk.SECURITY_CLASSES:
            return f"security class {c}"
        if c in cfg.sensitive_classes:
            return f"class {c}"
    spared = named_only(cfg, classes, paths, pack_titles, kept_tests)
    for p in paths:
        if p in spared:
            continue
        hit = next((g for g in cfg.sensitive_paths if fnmatch.fnmatch(p.lower(), g.lower())), None)
        if hit:
            return f"{p} matches {hit}"
    if spared and spared.issuperset(paths):
        return ""
    for pat in cfg.sensitive_titles:
        if pat.search(title or ""):
            return f"title matches {pat.pattern}"
    for t in pack_titles:
        if pat_hit := next((pat for pat in cfg.sensitive_titles if pat.search(t or "")), None):
            return f"pack title matches {pat_hit.pattern}"
    for t in pack_titles:
        if word := risk.security_title(t):
            return f"title says {word!r}"
    return ""


def _classes(finding_class: str | Sequence[str]) -> list[str]:
    got = [finding_class] if isinstance(finding_class, str) else list(finding_class)
    return [c for c in got if c] or [""]


def _unit_rank(cfg: Config, agent: str, tier: Tier, repo: str,
               units: Mapping[str, Any]) -> tuple[Rank, str, Rank | None, bool]:
    """``(rank, why, eligible for, provisional)`` for *agent* in *tier*: an override first, else the unit's state
    (``default`` when it has none), held to the ceiling."""
    if pin := _override(cfg, agent, tier, repo):
        return pin["rank"], f"pinned: {pin['reason']}", None, False
    cur = units.get(unit_key(agent, tier)) or {}
    rank = rk if is_rank(rk := cur.get("rank")) else cfg.default
    why = str(cur.get("reason") or f"{cfg.default} (default: no measured history yet)")
    eligible = el if is_rank(el := cur.get("eligible_for")) else None
    if _rank(rank) > _rank(cfg.ceiling):  # the ceiling was lowered since the last refresh
        rank, why = cfg.ceiling, f"capped at the ceiling ({cfg.ceiling})"
    return rank, why, eligible, bool(cur.get("provisional"))


def decide(repo: str, finding_class: str | Sequence[str] = "", *, agent: str = "", severity: str = "",
           tier: Tier | None = None, tiers: Sequence[Tier] = (), paths: Sequence[str] = (), title: str = "",
           pack_titles: Sequence[str] = (), kept_tests: Iterable[str] = (), output_dir: str | Path | None = None,
           cfg: Config | None = None) -> Decision:
    """The rank *agent* may act at for this change in *repo*, and why. The change's tier is *tier*, else
    *severity*'s (``risk.tier_of``: an unknown one is HIGH); *tiers* are every other tier present in it. The rank is
    the lowest the agent holds in any tier present, an override on any of them included: a PR with one MEDIUM pack
    merges only where the agent may merge in MEDIUM as well. Without an agent the answer is ``unknown``'s, which
    never earns."""
    cfg = cfg or load_config()
    ag = _agent(agent)
    t: Tier = tier if tier is not None and risk.is_tier(tier) else risk.tier_of(severity)
    present: list[Tier] = sorted({t, *(x for x in tiers if risk.is_tier(x))}, key=risk.TIERS.index)
    t = present[-1]  # the unit is the highest tier present
    key = unit_key(ag, t)
    classes = _classes(finding_class)
    # The kill switch (#273) wins over everything: a suspended scope opens nothing.
    from auditor import suspension

    for cls in classes:
        if sus := suspension.covering(repo, cls or UNCLASSIFIED, ag, output_dir=output_dir):
            return Decision("report", f"suspended ({sus['id']}): {sus['reason']}", key)
    units = load_state(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")["units"]
    per = {x: _unit_rank(cfg, ag, x, repo, units) for x in present}
    low = min(present, key=lambda x: (_rank(per[x][0]), -risk.TIERS.index(x)))
    rank, why, eligible, provisional = per[low]
    if low != t:
        why = f"held by {low}, a tier this change also touches ({rank} there): {why}"
    shown = tuple((x, per[x][0]) for x in present)
    sens = sensitive_reason(cfg, classes, paths, title, pack_titles=pack_titles, kept_tests=kept_tests)
    if sens and rank == "merge":
        return Decision("pr", f"sensitive ({sens}): a person signs it off at every rank", key, True, "merge",
                        provisional, shown)
    if (pol := policy_reason(paths)) and rank == "merge":
        return Decision("pr", f"merge policy ({pol}): a person merges it", key, bool(sens), "merge", provisional,
                        shown)
    return Decision(rank, why, key, bool(sens), eligible, provisional, shown)


def _capped(d: Decision, rank: Rank, why: str) -> Decision:
    """*d*, held to at most *rank*, with *why* in front of its reason."""
    if _rank(d.rank) <= _rank(rank):
        return Decision(d.rank, f"{why}; {d.reason}", d.unit, d.sensitive, d.eligible_for, d.provisional, d.tiers)
    return Decision(rank, f"{why}: never above {rank}", d.unit, d.sensitive, d.eligible_for or d.rank,
                    d.provisional, d.tiers)


def _pack_facts(output_dir: str | Path | None, pack_ids: Sequence[str]) -> tuple[list[Tier], list[str]]:
    """The tiers and titles of *pack_ids* from their pack files. A pack that can't be read is HIGH."""
    from auditor.agent_pack import load_pack

    tiers: list[Tier] = []
    titles: list[str] = []
    for pid in pack_ids:
        try:
            pk = load_pack(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports", pid) or {}
        except (OSError, ValueError, yaml.YAMLError):
            pk = {}
        if not isinstance(pk, dict):
            pk = {}
        prio, nar = pk.get("priority"), pk.get("narrative")
        tiers.append(risk.tier_of(str(prio.get("severity") or "") if isinstance(prio, dict) else ""))
        titles.append(str(nar.get("title") or "") if isinstance(nar, dict) else "")
    return tiers, titles


def decide_pr(repo: str, pr: int, *, output_dir: str | Path | None = None, cfg: Config | None = None,
              fetch: Any = None) -> tuple[Decision, Any]:
    """The rank the agent behind PR *pr* may act at, from server-side records only (``merge_trust.derive``), and
    what was derived. The tier is the highest of the resolved packs' (an unknown one HIGH); every class counts."""
    from auditor import merge_trust
    from auditor.pr_labels import PackEvidence

    cfg = cfg or load_config()
    got = merge_trust.derive(repo, pr, output_dir, fetch=fetch)
    if got.paths is None:  # nothing is known about the change, not even whether it is sensitive
        d = decide(repo, output_dir=output_dir, cfg=cfg)
        d = Decision(d.rank, d.reason, d.unit, True, d.eligible_for, d.provisional, d.tiers)
        return _capped(d, "pr", f"fail closed (the PR couldn't be read: {got.problem})"), got
    tiers, titles = _pack_facts(output_dir, got.packs)
    tier = risk.highest(tiers) or risk.UNKNOWN_SEVERITY_TIER
    # a pack given its security class since the run: the labels read it from the pack, so its tests aren't spared here
    now = [PackEvidence.load(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports", p).finding_class for p in got.packs]
    kept = named_only(cfg, now, got.paths, titles, got.kept_tests)
    d = decide(repo, got.classes, agent=got.agent, tier=tier, tiers=tiers, paths=got.paths, title=got.title,
               pack_titles=titles, kept_tests=kept, output_dir=output_dir, cfg=cfg)
    if got.problem:
        d = _capped(d, "pr", f"human review ({got.problem})")
    if got.draft:
        d = _capped(d, "pr", "the PR is a draft")
    return d, got


DirectCapability = Literal["land", "merge", "pr", "report"]
DIRECT_MAX_ADDED_LINES = 100
_WORKFLOWS_PREFIX = ".github/workflows/"


@dataclass(frozen=True)
class DirectDecision:
    """Whether a PR-free change qualifies for Stage 2's ``land`` capability (#2660)."""
    eligible: bool
    capability: DirectCapability
    rank: Rank
    agent: str
    unit: str
    packs: tuple[str, ...]
    paths: tuple[str, ...]
    classes: tuple[str, ...]
    added_lines: int
    validated_at: str
    fingerprint: str
    context_fingerprint: str
    grant: str = ""
    codes: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "eligible": self.eligible,
            "capability": self.capability,
            "rank": self.rank,
            "agent": self.agent or UNKNOWN_AGENT,
            "unit": self.unit,
            "packs": list(self.packs),
            "paths": list(self.paths),
            "classes": list(self.classes),
            "added_lines": self.added_lines,
            "validated_at": self.validated_at,
            "fingerprint": self.fingerprint,
            "context_fingerprint": self.context_fingerprint,
            "grant": self.grant,
            "codes": list(self.codes),
            "reasons": list(self.reasons),
        }


_DIRECT_EVIDENCE_KINDS = frozenset({"repro", "tests", "test_only", "structure"})


def _pack_has_direct_evidence(output_dir: str | Path | None, pid: str) -> bool:
    """Every pack on a PR-free commit must be currently ``resolved`` by ``validate_patch`` with real test or structural
    evidence (no waiver, no manual override, no unverified ``kind='none'``, no ``non_code``, and no non-repro ``lint_only``)."""
    from auditor.agent_pack import load_pack

    try:
        pk = load_pack(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports", pid) or {}
    except (OSError, ValueError, yaml.YAMLError):
        return False
    if not isinstance(pk, dict) or str(pk.get("status") or "") != "resolved":
        return False
    ver = pk.get("verification")
    ev = ver.get("evidence") if isinstance(ver, dict) else None
    if not isinstance(ev, dict):
        return False
    kind = str(ev.get("kind") or "")
    tool = str(ev.get("tool") or "")
    if kind not in _DIRECT_EVIDENCE_KINDS or (kind != "repro" and tool == "lint_only"):
        return False
    resolved_notes = [
        str(h.get("note") or "")
        for h in (pk.get("status_history") or [])
        if isinstance(h, dict) and str(h.get("status") or "") == "resolved"
    ]
    if not resolved_notes:
        return False
    last_note = resolved_notes[-1]
    if not last_note.startswith("validate_patch passed (") or "evidence=waiver" in last_note:
        return False
    if kind != "repro" and "tool=lint_only" in last_note:
        return False
    return True


def decide_direct(
    repo: str,
    patch: str,
    *,
    title: str = "",
    message: str = "",
    max_added_lines: int = DIRECT_MAX_ADDED_LINES,
    output_dir: str | Path | None = None,
    cfg: Config | None = None,
    now: datetime | None = None,
) -> DirectDecision:
    """Stage 2 ``land`` decision (#2660) for a single-commit PR-free fix.

    Requires: exact-diff ``validate_patch`` resolution by one agent's work token, every pack in ``LOW`` tier with
    non-waived/non-lint-only evidence, ``<= max_added_lines`` added lines, zero sensitive/policy/workflow paths,
    and effective ``merge`` rank in ``LOW`` (earned under ``ceiling: merge`` or covered by a live low-risk grant;
    any harm drops ``merge`` to ``pr``, returning the agent to PRs).
    """
    from auditor import diff_size, merge_grants, merge_trust

    cfg = cfg or load_config()
    got = merge_trust.derive_patch(repo, patch, output_dir, title=title, message=message)
    added = diff_size.added_lines(patch)
    codes: list[str] = []
    reasons: list[str] = []
    if got.paths is None or got.problem or not got.packs or not got.agent:
        codes.append("unvalidated")
        reasons.append(got.problem or "no validate_patch run by an agent token resolved a pack on this exact diff")
        return DirectDecision(
            eligible=False, capability="pr", rank="pr", agent=got.agent, unit=unit_key(_agent(got.agent), "LOW"),
            packs=tuple(got.packs), paths=tuple(got.paths or ()), classes=tuple(got.classes), added_lines=added,
            validated_at=got.validated_at, fingerprint=got.fingerprint, context_fingerprint=got.context_fingerprint,
            codes=tuple(codes), reasons=tuple(reasons),
        )

    # no kept_tests: the patch is the caller's own text, so a test file's name holds it here, and it takes a PR
    tiers, pack_titles = _pack_facts(output_dir, got.packs)
    tier = risk.highest(tiers) or risk.UNKNOWN_SEVERITY_TIER
    d = decide(repo, got.classes, agent=got.agent, tier=tier, tiers=tiers, paths=got.paths, title=title,
               pack_titles=pack_titles, output_dir=output_dir, cfg=cfg)
    grant_id = ""
    eff_rank: Rank = d.rank
    if eff_rank == "pr" and tier == "LOW" and not _override(cfg, got.agent, "LOW", repo):
        g = merge_grants.covering(got.agent, repo, tier="LOW", output_dir=output_dir, now=now)
        if g is not None:
            grant_cfg = Config(
                **{
                    **cfg.__dict__,
                    "ceiling": "merge",
                    "overrides": (*cfg.overrides, {"agent": got.agent, "tier": "LOW", "repo": repo, "rank": "merge",
                                                   "reason": f"grant {g['id']}"}),
                }
            )
            gd = decide(repo, got.classes, agent=got.agent, tier=tier, tiers=tiers, paths=got.paths, title=title,
                        pack_titles=pack_titles, output_dir=output_dir, cfg=grant_cfg)
            if gd.may_merge:
                eff_rank = "merge"
                grant_id = str(g["id"])

    if any(t != "LOW" for t in tiers):
        codes.append("tier_not_low")
        reasons.append(f"direct landing is only for LOW pack fixes (got {sorted(set(tiers))})")
    unproven = [pid for pid in got.packs if not _pack_has_direct_evidence(output_dir, pid)]
    if unproven:
        codes.append("unproven_pack")
        reasons.append(f"direct landing requires non-waived test evidence for every pack ({', '.join(unproven)})")
    if added > max_added_lines:
        codes.append("too_large")
        reasons.append(f"direct landing allows at most {max_added_lines} added lines (patch adds {added})")
    norm_paths = [posixpath.normpath(p.strip()).removeprefix("./").lower() for p in got.paths]
    if any(
        fnmatch.fnmatch(np, ".github/workflows/*") or fnmatch.fnmatch(np, ".github/actions/*")
        for np in norm_paths
    ):
        codes.append("workflow_change")
        reasons.append("changes under .github/workflows/ or .github/actions/ always require a PR and human merge")
    if pol := policy_reason(got.paths):
        codes.append("policy_path")
        reasons.append(f"merge policy ({pol}): a person merges it")
    harness_hit = next(
        (
            f"{orig} matches {g}"
            for orig, np in zip(got.paths, norm_paths, strict=True)
            for g in protected_paths.AGENT_TEXT
            if fnmatch.fnmatch(np, g.lower())
        ),
        "",
    )
    if harness_hit:
        codes.append("harness_path")
        reasons.append(f"touches-harness ({harness_hit}): a person merges agent/harness controls via a PR")
    if sens := sensitive_reason(cfg, got.classes, got.paths, title, pack_titles=pack_titles):
        codes.append("sensitive")
        reasons.append(f"sensitive ({sens}): a person signs it off via a PR")
    if d.rank == "report" and d.reason.startswith("suspended"):
        codes.append("suspended")
        reasons.append(d.reason)
    elif eff_rank != "merge":
        codes.append("rank_below_merge")
        reasons.append(f"agent {got.agent} holds rank {eff_rank!r} in {d.unit} ({d.reason})")

    eligible = not codes
    cap: DirectCapability = "land" if eligible else eff_rank
    return DirectDecision(
        eligible=eligible,
        capability=cap,
        rank=eff_rank,
        agent=got.agent,
        unit=d.unit,
        packs=tuple(got.packs),
        paths=tuple(got.paths),
        classes=tuple(got.classes),
        added_lines=added,
        validated_at=got.validated_at,
        fingerprint=got.fingerprint,
        context_fingerprint=got.context_fingerprint,
        grant=grant_id,
        codes=tuple(codes),
        reasons=tuple(reasons),
    )
