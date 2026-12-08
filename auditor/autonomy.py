"""Trust ranks (#61, #546 task 4): what each agent may do in each risk tier, earned on the server's records.

**Unit.** An agent × risk tier. The agent is the one whose own token ran validate_patch on a PR's exact diff
(``merge_trust.credited_agent``, the same rule for the nightly metrics and for ``decide_pr``), never an ``Agent:``
trailer. The tier is the highest of the PR's packs' (``auditor/risk.py``: LOW = LOW and INFO, MEDIUM, HIGH = HIGH and
CRITICAL; an unknown severity counts as HIGH), the same mapping the pack loop routes models by. Repo and finding class
are reported beside each unit (``by_repo``, ``by_class``) and gate nothing.

**Ranks**, lowest first: ``report`` (findings only, no PR: reached only by an override or a suspension), ``pr`` (opens
PRs a person merges: where every agent starts) and ``merge`` (merges its own PR on green CI). The config's ``ceiling``
caps every rank; it ships at ``pr``, so no agent merges until the server-side merge (#546 task 5) lands and a person
raises it by their own commit. A run that would earn ``merge`` above the ceiling is still shown (``eligible_for``).

**Earning.** A unit earns ``merge`` with ``earn[tier]`` consecutive clean mature PRs, counted only from PRs whose
attribution is ``verified`` (``trust_metrics.attribute``): unverified, before_record and pending PRs, and every PR
credited to ``unknown``, never earn. A PR is **mature** ``mature_days`` after its merge. It is **clean** when it was
never reverted, no pack in it came back by the ``recurrence_breaks`` rule, and every pack it resolved has
validate_patch evidence (no lint-only, no waiver). A PR without that evidence is not clean: it never earns, and it
breaks the run only when ``unproven_breaks_run`` is true. Fix-forwards are reported, never counted.

**Failing.** A revert, or a pack coming back, at any date after the merge, mature or not: the run restarts after the
failing PR and the unit drops one rank (``merge`` → ``pr``; never below ``floor``). So the rank is what the unit's
run since its last failure earns: ``merge`` at ``earn[tier]`` or more, else the default.

**Model upgrade.** ``predecessors`` maps a new agent id to the one it replaces, and only a person's commit changes it.
Until it has a run of its own long enough, the new agent starts, per tier, one rank below its predecessor's current
rank (never below ``floor``), marked ``provisional``; its first failure ends that. An agent with no mapping starts
at ``default``.

**Sensitive changes** need a person's sign-off at every rank, so they never reach ``merge``: the config's
``sensitive`` classes, path globs (auth, secrets, migrations, SQL, ``.env``, payments) and data-deletion title
patterns, plus every security pack (``risk.SECURITY_CLASSES``, or a pack title ``risk.SECURITY_TITLE`` matches). A
profile's ``sensitive`` lists can only add to the suite's. A change to the policy that gates an agent's own merge
(``POLICY_PATHS``) never reaches ``merge`` either: an agent must not merge under rules its own PR just changed. That
list lives here, not in the config, so editing the config can't drop it.

**Cost never moves a rank**: nothing here reads spend.

``decide`` is what the conductor and ``ai-audit repair-pack --push`` ask before opening a PR; the kill switch
(``auditor/suspension.py``) wins over everything, then an override (by agent, tier and, to narrow it, repo: a release
freeze on one repo), then the unit's rank. ``decide_pr`` is what an agent asks before merging its own PR
(``GET /audit/autonomy/decide?repo=&pr=``). It takes nothing from the caller but the repo and the PR number: paths,
title and draft state come from GitHub, the packs, their tier, class and the agent from what validate_patch resolved
on that exact diff and the token that called it (``auditor/merge_trust.py``). Whatever it can't derive fails closed:
never ``merge`` when the PR can't be read, no validate_patch run backs the diff, or the PR is a draft. Answers carry
the rank and, until the house rules move to ranks (#546 task 9), the old ``level`` (:data:`LEVEL_OF_RANK`).

State is ``reports/autonomy.json`` (per unit: rank, since, run, N, what broke the last run, provisional, eligible
for). ``refresh`` runs nightly after the trust metrics and appends one line to ``reports/autonomy_history.jsonl``,
which is never rewritten; a (repo, class, agent) scope from before ranks is retired there with its reason.
"""
from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, TypedDict, TypeGuard, get_args

import yaml

from auditor import risk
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
RETIRED_KEYS = {"window_prs": "earn", "min_days_at_level": "earn", "thresholds": "recurrence_breaks and earn"}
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
    recurrence_breaks: RecurrenceRule = "linked_undisputed"
    unproven_breaks_run: bool = False
    sensitive_classes: frozenset[str] = frozenset()
    sensitive_paths: tuple[str, ...] = ()
    sensitive_titles: tuple[re.Pattern[str], ...] = ()
    predecessors: Mapping[str, str] = field(default_factory=dict)
    overrides: tuple[Override, ...] = ()


# A profile (auditor/profile.py) starts at the lowest rank, and stays there: no PR opens unless the profile's own
# autonomy.yaml raises default and ceiling. Its missing keys take these values, not the suite's.
PROFILE_BASE = Config(default="report", floor="report", ceiling="report")


def load_config(path: str | Path | None = None) -> Config:
    """Read and validate the config (``AI_AUDIT_AUTONOMY_CONFIG``, else ``config/autonomy.yaml``, or in a profile
    only the profile's ``autonomy.yaml``). A missing file is the defaults (``PROFILE_BASE`` in a profile); a bad
    one raises ValueError. What the levels left behind is read the way ``limits`` reads a retired variable: ignored
    or narrowed, never widened, with a warning naming it (:func:`_retired`)."""
    from auditor.profile import active, config_path

    in_profile = active() is not None
    base = PROFILE_BASE if in_profile else Config()
    path = path or os.getenv("AI_AUDIT_AUTONOMY_CONFIG", "").strip() or config_path("autonomy.yaml", CONFIG_PATH)
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return base
    except (yaml.YAMLError, OSError) as exc:  # broken YAML, a directory, unreadable: a bad config
        raise ValueError(f"{path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected a mapping")  # noqa: TRY004 — bad config data, not a bad call
    errors: list[str] = []
    for k, new in RETIRED_KEYS.items():
        if k in raw:
            _retired(path, f"{k}: retired with the levels (#546) and ignored; see {new}")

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
    rule = raw.get("recurrence_breaks", base.recurrence_breaks)
    if rule not in RECURRENCE_RULES:
        errors.append(f"recurrence_breaks: {rule!r} is not one of {RECURRENCE_RULES}")
        rule = base.recurrence_breaks
    unproven = raw.get("unproven_breaks_run", base.unproven_breaks_run)
    if not isinstance(unproven, bool):
        errors.append("unproven_breaks_run: must be true or false")
        unproven = base.unproven_breaks_run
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
    overrides = _overrides(raw.get("overrides"), ceiling, errors, path)
    if errors:
        raise ValueError(f"{path}: " + "; ".join(errors))
    return Config(
        default=default, floor=floor, ceiling=ceiling, mature_days=int(mature), earn=earn,
        recurrence_breaks=rule, unproven_breaks_run=bool(unproven),
        sensitive_classes=frozenset(str(c) for c in sens.get("classes") or []),
        sensitive_paths=tuple(str(p) for p in sens.get("paths") or []),
        sensitive_titles=tuple(titles), predecessors=preds, overrides=tuple(overrides))


_SENSITIVE_KEYS = ("classes", "paths", "title_patterns")


def _sensitive_lists(raw: dict, where: str, errors: list[str]) -> dict[str, list[str]]:
    """The ``sensitive`` lists of a config mapping. ``irreversible``, their name before ranks, is read too and
    joined to them, so an older profile's list still counts."""
    out: dict[str, list[str]] = {}
    for key in ("sensitive", "irreversible"):
        sec = raw.get(key) or {}
        if not isinstance(sec, dict):
            errors.append(f"{where}{key}: must be a mapping")
            continue
        for k, v in _string_lists(sec, f"{where}{key}", errors).items():
            out[k] = [*out.get(k, []), *(x for x in v if x not in out.get(k, []))]
    return out


def _suite_sensitive(errors: list[str]) -> dict[str, list[str]]:
    """The suite's ``sensitive`` lists, the floor a profile can't remove. Any failure to read it (missing,
    unreadable, broken YAML, not a mapping) goes to *errors*: a profile must not run with the list gone."""
    try:
        raw = yaml.safe_load(Path(CONFIG_PATH).read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        errors.append(f"the suite's sensitive list can't be read from {CONFIG_PATH}: {exc}")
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
    out: list[Override] = []
    for i, o in enumerate(raw or []):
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
            # Class no longer keys an override. A pin below merge still holds, over the whole unit (narrower than
            # it was); one that raised a class to merge is dropped (dropping a raise never widens anything).
            if rk == "merge":
                _retired(path, f"overrides[{i}]: a raise keyed by class {cls!r} is ignored (#546)")
                continue
            _retired(path, f"overrides[{i}]: class {cls!r} no longer keys an override; its {rk!r} pin holds for "
                           "the whole unit (#546)")
        if _rank(rk) > _rank(ceiling):  # below the floor is allowed: that is how a unit gets `report`
            if not old:
                errors.append(f"overrides[{i}]: rank {rk!r} is above the ceiling {ceiling!r}")
                continue
            _retired(path, f"overrides[{i}]: capped at the ceiling {ceiling!r}")
            rk = ceiling
        agent, tier, repo = str(o.get("agent") or ANY), str(o.get("tier") or ANY), str(o.get("repo") or ANY)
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


def failure(pr: Mapping[str, Any], cfg: Config) -> str:
    """Why *pr* failed, or "": a revert at any date, or a pack that came back by ``cfg.recurrence_breaks``."""
    if pr.get("reverts"):
        return f"reverted ({', '.join(str(s)[:9] for s in pr['reverts'][:3])})"
    for c in pr.get("came_back") or []:
        hit = {"any": c.get("kind") == "regressed",
               "linked": c.get("source") == "link",
               "linked_undisputed": c.get("source") == "link" and c.get("kind") == "regressed"}[cfg.recurrence_breaks]
        if hit:
            return f"pack {c.get('pack')} came back ({c.get('source')}, {c.get('kind')})"
    return ""


@dataclass
class Run:
    """A unit's record from its PRs (:func:`assess`)."""
    run: int = 0  # consecutive clean mature verified PRs since the last break
    last_break: dict[str, Any] | None = None  # {pr, why, at}: what broke the last run
    failures: int = 0
    prs: int = 0  # verified, observed PRs
    pending: int = 0  # since the last break: not mature yet
    unproven: int = 0  # since the last break: no validate_patch evidence (never earn)
    fixed_forward: int = 0
    not_counted: int = 0  # PRs in the unit that never earn: not verified, or no mirror to look for reverts in

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def assess(prs: Iterable[Mapping[str, Any]], cfg: Config, now: datetime) -> Run:
    """Walk a unit's PRs oldest first. Only ``verified`` PRs count; a failure resets the run whenever it shows."""
    r = Run()
    for pr in sorted(prs, key=lambda p: str(p.get("merged_at") or "")):
        merged = _parse(pr.get("merged_at"))
        if pr.get("attribution") != VERIFIED or not pr.get("observed") or merged is None:
            r.not_counted += 1
            continue
        r.prs += 1
        r.fixed_forward += bool(pr.get("fixes"))
        mature = now - merged >= timedelta(days=cfg.mature_days)
        why = failure(pr, cfg)
        if why:
            r.failures += 1
        elif pr.get("unproven") and cfg.unproven_breaks_run and mature:
            why = f"{len(pr['unproven'])} pack(s) resolved without validate_patch evidence"
        if why:
            r.run, r.pending, r.unproven = 0, 0, 0
            r.last_break = {"pr": pr.get("url"), "why": why, "at": pr.get("merged_at")}
        elif not mature:
            r.pending += 1
        elif pr.get("unproven"):
            r.unproven += 1
        else:
            r.run += 1
    return r


def upper_bound(run: int) -> float:
    """The 95% upper bound on a failure rate that *run* clean PRs in a row show (``auditor/binomial.py``)."""
    from auditor.binomial import interval

    return round(interval(0, run)[1], 4) if run else 1.0


def _place(cfg: Config, agent: str, tier: Tier, run: Run, pred: dict[str, Any] | None) -> dict[str, Any]:
    """A unit's rank from its run (and its predecessor's rank in the tier), before any override or the ceiling."""
    n = cfg.earn[tier]
    own: Rank = "merge" if run.run >= n else cfg.default
    out: dict[str, Any] = {"rank": own, "provisional": False, "inherited_from": None,
                           "reason": f"run {run.run} of {n}"}
    if agent == UNKNOWN_AGENT:
        out.update(rank=cfg.default,
                   reason="PRs credited to no agent earn nothing (validate_patch with your own agent token)")
        return out
    if run.last_break:
        out["reason"] += f"; the last run broke on {run.last_break['pr']}: {run.last_break['why']}"
    if own == "merge":
        out["reason"] = f"earned: {run.run} clean mature PRs in a row (needs {n})"
    elif pred is not None and not run.failures:
        inherited = RANKS[max(_rank(cfg.floor), _rank(pred["rank"]) - 1)]
        if _rank(inherited) >= _rank(own):
            out.update(rank=inherited, provisional=True, inherited_from=pred["agent"],
                       reason=f"provisional: one rank below {pred['agent']} ({pred['rank']}) until a run of {n} "
                              f"earns it (run {run.run})")
    return out


def load_state(output_dir: str | Path) -> dict[str, Any]:
    """``autonomy.json``. Its ``units``, or none; a state from before ranks keeps its ``scopes`` for retirement."""
    try:
        data = json.loads((Path(output_dir) / STATE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"units": {}}
    if not isinstance(data, dict):
        return {"units": {}}
    if not isinstance(data.get("units"), dict):
        data["units"] = {}
    return data


def compute(by_unit: Mapping[str, Mapping[str, Any]], cfg: Config, now: datetime,
            prev: Mapping[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Every unit's state from ``trust_metrics.unit_metric``'s PR facts. *prev* (the last state's ``units``) keeps
    each unchanged rank's ``since``. Writes nothing."""
    prev = prev or {}
    runs: dict[str, tuple[str, Tier, Run, Mapping[str, Any]]] = {}
    for u in by_unit.values():
        agent, tier = _agent(str(u.get("agent") or "")), u.get("tier")
        if not risk.is_tier(tier):
            continue
        runs[unit_key(agent, tier)] = (agent, tier, assess(u.get("prs") or [], cfg, now), u)
    # an agent with a predecessor but no PRs in a tier yet still has a rank there
    for new, old in cfg.predecessors.items():
        for tier in risk.TIERS:
            if unit_key(old, tier) in runs and unit_key(new, tier) not in runs:
                runs[unit_key(new, tier)] = (new, tier, Run(), {})
    placed: dict[str, dict[str, Any]] = {}

    def place(key: str) -> dict[str, Any]:  # predecessors first; load_config refuses a cycle
        if key not in placed:
            agent, tier, run, _u = runs[key]
            pk = unit_key(cfg.predecessors[agent], tier) if agent in cfg.predecessors else ""
            pred = {**place(pk), "agent": cfg.predecessors[agent]} if pk in runs else None
            placed[key] = _place(cfg, agent, tier, run, pred)
        return placed[key]

    out: dict[str, dict[str, Any]] = {}
    for key in sorted(runs):
        agent, tier, run, u = runs[key]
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
        out[key] = {
            "agent": agent, "tier": tier, "rank": rank, "since": since, "reason": reason,
            "eligible_for": earned if _rank(earned) > _rank(rank) else None,
            "provisional": p["provisional"], "inherited_from": p["inherited_from"],
            "n": n, "run": run.run, "to_go": max(0, n - run.run),
            "run_bounds_failure_below": upper_bound(run.run), "n_bounds_failure_below": upper_bound(n),
            **{k: v for k, v in run.as_dict().items() if k != "run"},
            "by_repo": dict(u.get("by_repo") or {}), "by_class": dict(u.get("by_class") or {}),
        }
    return out


def refresh(output_dir: str | Path, *, trust_report: dict[str, Any] | None = None, cfg: Config | None = None,
            now: datetime | None = None) -> dict[str, Any]:
    """Recompute every unit from the trust report's ``by_unit``, write ``autonomy.json`` and append to the history."""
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
    prev_state = load_state(out)
    prev = prev_state["units"]
    units = compute(report["by_unit"], cfg, now, prev)
    changes = [{"scope": key, "from": (s or {}).get("level"), "to": None, "reason": RETIRED_SCOPE}
               for key, s in sorted((prev_state.get("scopes") or {}).items())]
    for key, u in units.items():
        was = (prev.get(key) or {}).get("rank")
        if was != u["rank"]:
            changes.append({"unit": key, "from": was, "to": u["rank"], "reason": u["reason"]})
    state = {"generated_at": now.isoformat(), "model": "ranks", "default": cfg.default, "floor": cfg.floor,
             "ceiling": cfg.ceiling, "mature_days": cfg.mature_days, "earn": dict(cfg.earn),
             "recurrence_breaks": cfg.recurrence_breaks, "unproven_breaks_run": cfg.unproven_breaks_run,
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
    except Exception as exc:  # noqa: BLE001 — the ranks stay as they were; the log says why
        logger.warning("autonomy refresh failed: %s", exc)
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
                "irreversible": self.sensitive, "eligible_for": self.eligible_for, "provisional": self.provisional}


# The rules that decide whether an agent may merge (fnmatch globs, any repo): a PR touching one waits for a person.
POLICY_PATHS: tuple[str, ...] = (
    "autonomy.yaml", "*/autonomy.yaml", "guard_seeds.yaml", "*/guard_seeds.yaml",
    "auditor/autonomy.py", "auditor/evidence.py", "auditor/reland.py", "auditor/suspension.py",
    "auditor/house_rules.md", "auditor/merge_trust.py",
    # the server-side merge (#546 task 5): the route's gate and the grants it honours
    "auditor/server_merge.py", "auditor/merge_grants.py",
    # and what feeds that gate: the merge signal, the token scopes, the merge credential, the forge reconciliation
    "auditor/repo_readiness.py", "auditor/agent_tokens.py", "auditor/github_auth.py", "auditor/merge_enforcement.py",
)


def policy_reason(paths: Sequence[str]) -> str:
    """Why a change touches the merge policy itself (``POLICY_PATHS``), or ""."""
    for p in paths:
        p = p.strip().removeprefix("./")
        hit = next((g for g in POLICY_PATHS if fnmatch.fnmatch(p.lower(), g)), None)
        if hit:
            return f"{p} matches {hit}"
    return ""


def sensitive_reason(cfg: Config, classes: Iterable[str], paths: Sequence[str], title: str, *,
                     pack_titles: Iterable[str] = ()) -> str:
    """Why a change is sensitive, so a person signs it off at every rank, or "": a security class
    (``risk.SECURITY_CLASSES``) or a ``sensitive`` class, a sensitive path glob, a data-deletion *title*, or a pack
    title with a security word (``risk.SECURITY_TITLE``)."""
    for c in classes:
        if c in risk.SECURITY_CLASSES:
            return f"security class {c}"
        if c in cfg.sensitive_classes:
            return f"class {c}"
    for p in paths:
        hit = next((g for g in cfg.sensitive_paths if fnmatch.fnmatch(p.lower(), g.lower())), None)
        if hit:
            return f"{p} matches {hit}"
    for pat in cfg.sensitive_titles:
        if pat.search(title or ""):
            return f"title matches {pat.pattern}"
    for t in pack_titles:
        if word := risk.security_title(t):
            return f"title says {word!r}"
    return ""


def _classes(finding_class: str | Sequence[str]) -> list[str]:
    got = [finding_class] if isinstance(finding_class, str) else list(finding_class)
    return [c for c in got if c] or [""]


def decide(repo: str, finding_class: str | Sequence[str] = "", *, agent: str = "", severity: str = "",
           tier: Tier | None = None, paths: Sequence[str] = (), title: str = "", pack_titles: Sequence[str] = (),
           output_dir: str | Path | None = None, cfg: Config | None = None) -> Decision:
    """The rank *agent* may act at for this change in *repo*, and why. The tier is *tier*, else *severity*'s
    (``risk.tier_of``: an unknown one is HIGH). Without an agent the answer is ``unknown``'s, which never earns."""
    cfg = cfg or load_config()
    ag = _agent(agent)
    t: Tier = tier if tier is not None and risk.is_tier(tier) else risk.tier_of(severity)
    key = unit_key(ag, t)
    classes = _classes(finding_class)
    # The kill switch (#273) wins over everything: a suspended scope opens nothing.
    from auditor import suspension

    for cls in classes:
        if sus := suspension.covering(repo, cls or UNCLASSIFIED, ag, output_dir=output_dir):
            return Decision("report", f"suspended ({sus['id']}): {sus['reason']}", key)
    eligible: Rank | None = None
    provisional = False
    if pin := _override(cfg, ag, t, repo):
        rank, why = pin["rank"], f"pinned: {pin['reason']}"
    else:
        cur = load_state(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")["units"].get(key) or {}
        rank = rk if is_rank(rk := cur.get("rank")) else cfg.default
        why = str(cur.get("reason") or f"{cfg.default} (default: no measured history yet)")
        eligible = el if is_rank(el := cur.get("eligible_for")) else None
        provisional = bool(cur.get("provisional"))
        if _rank(rank) > _rank(cfg.ceiling):  # the ceiling was lowered since the last refresh
            rank, why = cfg.ceiling, f"capped at the ceiling ({cfg.ceiling})"
    sens = sensitive_reason(cfg, classes, paths, title, pack_titles=pack_titles)
    if sens and rank == "merge":
        return Decision("pr", f"sensitive ({sens}): a person signs it off at every rank", key, True, "merge",
                        provisional)
    if (pol := policy_reason(paths)) and rank == "merge":
        return Decision("pr", f"merge policy ({pol}): a person merges it", key, bool(sens), "merge", provisional)
    return Decision(rank, why, key, bool(sens), eligible, provisional)


def _capped(d: Decision, rank: Rank, why: str) -> Decision:
    """*d*, held to at most *rank*, with *why* in front of its reason."""
    if _rank(d.rank) <= _rank(rank):
        return Decision(d.rank, f"{why}; {d.reason}", d.unit, d.sensitive, d.eligible_for, d.provisional)
    return Decision(rank, f"{why}: never above {rank}", d.unit, d.sensitive, d.eligible_for or d.rank,
                    d.provisional)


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
        prio, nar = pk.get("priority"), pk.get("narrative")
        tiers.append(risk.tier_of(str(prio.get("severity") or "") if isinstance(prio, dict) else ""))
        titles.append(str(nar.get("title") or "") if isinstance(nar, dict) else "")
    return tiers, titles


def decide_pr(repo: str, pr: int, *, output_dir: str | Path | None = None, cfg: Config | None = None,
              fetch: Any = None) -> tuple[Decision, Any]:
    """The rank the agent behind PR *pr* may act at, from server-side records only (``merge_trust.derive``), and
    what was derived. The tier is the highest of the resolved packs' (an unknown one HIGH); every class counts."""
    from auditor import merge_trust

    cfg = cfg or load_config()
    got = merge_trust.derive(repo, pr, output_dir, fetch=fetch)
    if got.paths is None:  # nothing is known about the change, not even whether it is sensitive
        d = decide(repo, output_dir=output_dir, cfg=cfg)
        d = Decision(d.rank, d.reason, d.unit, True, d.eligible_for, d.provisional)
        return _capped(d, "pr", f"fail closed (the PR couldn't be read: {got.problem})"), got
    tiers, titles = _pack_facts(output_dir, got.packs)
    tier = risk.highest(tiers) or risk.UNKNOWN_SEVERITY_TIER
    d = decide(repo, got.classes, agent=got.agent, tier=tier, paths=got.paths, title=got.title, pack_titles=titles,
               output_dir=output_dir, cfg=cfg)
    if got.problem:
        d = _capped(d, "pr", f"human review ({got.problem})")
    if got.draft:
        d = _capped(d, "pr", "the PR is a draft")
    return d, got
