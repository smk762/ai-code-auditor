"""Trust-gated autonomy (#61): the conductor's scope grows only where measured trust allows.

Each (repo, finding class, agent) scope has a level: ``report`` (findings only), ``draft_pr``,
``ready_pr``, and later ``auto_merge``. Every scope starts at the config's ``default``. The agent
is the one whose own token ran validate_patch on the PR's exact diff (``claude-code:claude-opus-5.5``,
``cursor``, ``conductor:claude-opus-4.5``): the server's record, the same for the nightly metrics
(``trust_metrics.attribute``) and for ``decide_pr`` (``merge_trust``), never an ``Agent:`` trailer. So each
agent earns and loses its own level: one agent's revert never demotes another, and one agent's clean
record never promotes another. A model upgrade is a new agent and starts again at the default. A PR
the record can't tie to one agent counts as ``unknown``, which is measured but never promoted, and
``decide`` without an agent answers for it.
``refresh`` runs nightly after the trust metrics and moves each scope at most one level:

- **Demote** when any threshold is breached over the scope's window (``trust_metrics.scope_metric``:
  its last ``window_prs`` mature agent PRs): revert, recurrence or false-resolve rate above its
  limit. Any breach, however small the sample: one revert is a signal, not noise. Never below
  ``floor`` (``draft_pr``): a draft PR already waits for a person, so ``report`` would stop the
  PRs without making anything safer. A scope goes to ``report`` only by an override.
- **Promote** when the window is full, every threshold has a number and none is breached, every pack in it was resolved
  with validate_patch evidence (no lint-only, no waiver), the scope has held its level for
  ``min_days_at_level``, the next level is within ``ceiling``, and the agent is named.

``decide`` is what the conductor asks before opening a PR. It caps a change touching an
irreversible area (auth, secrets, migrations, data deletion: ``irreversible`` in the config) at
``draft_pr``, whatever the metrics say, and applies the config's ``overrides`` (by repo, and
optionally class and agent). A change to the policy that gates an agent's own merge (``POLICY_PATHS``:
this file and its config, the evidence and reland rules, the kill switch, guard seeds, the house rules)
never reaches ``auto_merge``: an agent must not merge under rules its own PR (or its conflict
resolution) just changed. The list lives here, not in the config, so editing the config can't drop it.

``decide_pr`` is what an agent asks before merging its own PR (``GET /audit/autonomy/decide?repo=&pr=``). It
takes nothing from the caller but the repo and the PR number: the paths, title and draft state come from GitHub,
the packs, class and agent from what validate_patch resolved on that exact diff and the token that called it
(``auditor/merge_trust.py``). Whatever it can't derive fails closed: ``draft_pr`` when the real paths are
unknown (GitHub unreachable), never above ``ready_pr`` when no validate_patch run backs the diff or the PR is a
draft. Commit trailers never reach it.

State is ``reports/autonomy.json`` (levels, since when, why, the metrics). Each refresh appends one
line to ``reports/autonomy_history.jsonl``, which is never overwritten: it is the record of a month
on ``draft_pr`` that any promotion needs.
"""
from __future__ import annotations

import fnmatch
import json
import logging
import math
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict, TypeGuard, get_args

import yaml

from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

Level = Literal["report", "draft_pr", "ready_pr", "auto_merge"]
LEVELS: tuple[Level, ...] = get_args(Level)
THRESHOLDS = ("revert_rate", "recurrence_rate", "false_resolve_rate")
CONFIG_PATH = "config/autonomy.yaml"  # the default profile's; a profile reads only its own (auditor/profile.py)
STATE_NAME = "autonomy.json"
HISTORY_NAME = "autonomy_history.jsonl"
UNCLASSIFIED = "unclassified"
UNKNOWN_AGENT = "unknown"  # trailers.UNKNOWN_AGENT


def is_level(v: object) -> TypeGuard[Level]:
    return v in LEVELS


# An ``overrides`` entry of the config, validated by load_config.
Override = TypedDict("Override", {"repo": str, "class": str, "agent": NotRequired[str], "level": Level,
                                  "reason": str})


@dataclass(frozen=True)
class Config:
    default: Level = "draft_pr"
    floor: Level = "draft_pr"
    ceiling: Level = "ready_pr"
    window_prs: int = 20
    min_days_at_level: int = 30
    thresholds: dict[str, float] = field(default_factory=lambda: {
        "revert_rate": 0.02, "recurrence_rate": 0.05, "false_resolve_rate": 0.05})
    irreversible_classes: frozenset[str] = frozenset()
    irreversible_paths: tuple[str, ...] = ()
    irreversible_titles: tuple[re.Pattern[str], ...] = ()
    overrides: tuple[Override, ...] = ()


def _rank(level: Level) -> int:
    return LEVELS.index(level)


# A profile (auditor/profile.py) starts at the lowest level, and stays there: no PR opens unless the profile's own
# autonomy.yaml raises default and ceiling. Its missing keys take these values, not the suite's draft_pr.
PROFILE_BASE = Config(default="report", floor="report", ceiling="report")


def load_config(path: str | Path | None = None) -> Config:
    """Read and validate the config (``AI_AUDIT_AUTONOMY_CONFIG``, else ``config/autonomy.yaml``, or in a profile
    only the profile's ``autonomy.yaml``). A missing file is the defaults (``PROFILE_BASE`` in a profile); a bad
    one raises ValueError."""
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

    def level(key: str, fallback: Level) -> Level:
        v = str(raw.get(key, fallback))
        if not is_level(v):
            errors.append(f"{key}: {v!r} is not one of {LEVELS}")
            return fallback
        return v

    default, ceiling = level("default", base.default), level("ceiling", base.ceiling)
    floor = level("floor", base.floor)
    if not _rank(floor) <= _rank(default) <= _rank(ceiling):
        errors.append(f"need floor <= default <= ceiling, got {floor!r}, {default!r}, {ceiling!r}")
    raw_th = raw.get("thresholds") or {}
    if not isinstance(raw_th, dict):
        errors.append("thresholds: must be a mapping")
        raw_th = {}
    th = {**Config().thresholds, **raw_th}
    for k, v in th.items():
        if k not in THRESHOLDS:
            errors.append(f"thresholds: unknown {k!r} (known: {THRESHOLDS})")
        elif isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1:
            errors.append(f"thresholds.{k}: must be a rate between 0 and 1")
    irr = raw.get("irreversible") or {}
    if not isinstance(irr, dict):
        errors.append("irreversible: must be a mapping")
        irr = {}
    irr = _string_lists(irr, "irreversible", errors)
    if in_profile:
        # The irreversible floor is a safety rule, not a repo-set one: a profile keeps the suite's whole,
        # and its own `irreversible` can only add to it (`{}` or null must not empty it). A suite config that
        # can't be read, parsed or found is an error, never an empty floor.
        suite = _suite_irreversible(errors)
        irr = {k: [*(suite.get(k) or []), *(x for x in irr.get(k) or [] if x not in (suite.get(k) or []))]
               for k in {*suite, *irr}}
    titles = []
    for pat in irr.get("title_patterns") or []:
        try:
            titles.append(re.compile(str(pat), re.IGNORECASE))
        except re.error as exc:
            errors.append(f"irreversible.title_patterns: {pat!r}: {exc}")
    overrides: list[Override] = []
    for i, o in enumerate(raw.get("overrides") or []):
        if not isinstance(o, dict) or not o.get("repo") or not is_level(lvl := o.get("level")) or not o.get("reason"):
            errors.append(f"overrides[{i}]: needs repo, level (one of {LEVELS}) and a reason")
            continue
        if _rank(lvl) > _rank(ceiling):  # below the floor is allowed: that is how a scope gets `report`
            errors.append(f"overrides[{i}]: level {o['level']!r} is above the ceiling {ceiling!r}")
            continue
        agent = str(o.get("agent") or "*")
        if agent != "*" and _agent(agent) != agent:
            errors.append(f"overrides[{i}]: agent {agent!r} is not a canonical agent id (<tool>[:<model>])")
            continue
        overrides.append({"repo": str(o["repo"]), "class": str(o.get("class") or "*"), "agent": agent,
                          "level": lvl, "reason": str(o["reason"])})
    for key in ("window_prs", "min_days_at_level"):
        if isinstance(raw.get(key), bool) or not isinstance(raw.get(key, 1), int) or raw.get(key, 1) < 0:
            errors.append(f"{key}: must be a non-negative integer")
    if errors:
        raise ValueError(f"{path}: " + "; ".join(errors))
    return Config(
        default=default, floor=floor, ceiling=ceiling,
        window_prs=int(raw.get("window_prs", 20)), min_days_at_level=int(raw.get("min_days_at_level", 30)),
        thresholds={k: float(v) for k, v in th.items()},
        irreversible_classes=frozenset(str(c) for c in irr.get("classes") or []),
        irreversible_paths=tuple(str(p) for p in irr.get("paths") or []),
        irreversible_titles=tuple(titles), overrides=tuple(overrides))


_IRREVERSIBLE_KEYS = ("classes", "paths", "title_patterns")


def _suite_irreversible(errors: list[str]) -> dict[str, list[str]]:
    """The suite's ``irreversible`` lists, the floor a profile can't remove. Any failure to read it (missing,
    unreadable, broken YAML, not a mapping) goes to *errors*: a profile must not run with the floor gone."""
    where = f"{CONFIG_PATH}: irreversible"
    try:
        raw = yaml.safe_load(Path(CONFIG_PATH).read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        errors.append(f"the suite's irreversible floor can't be read from {CONFIG_PATH}: {exc}")
        return {}
    if not isinstance(raw, dict):
        errors.append(f"the suite's irreversible floor can't be read from {CONFIG_PATH}: expected a mapping")
        return {}
    suite = raw.get("irreversible") or {}
    if not isinstance(suite, dict):
        errors.append(f"{where}: must be a mapping")
        return {}
    return _string_lists(suite, where, errors)


def _string_lists(irr: dict, where: str, errors: list[str]) -> dict[str, list[str]]:
    """*irr*'s known keys, each a list of strings. Anything else is an error, never iterated: a scalar
    (``classes: deploy``) would split into characters and quietly drop the class from the safety floor, and a
    null (a bare ``classes:``) would empty it. "No entries" is an explicit ``[]``."""
    out: dict[str, list[str]] = {}
    for k, v in irr.items():
        if k not in _IRREVERSIBLE_KEYS:
            out[k] = v  # not read here; left as it was
        elif not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            errors.append(f"{where}.{k}: must be a list of strings, got {v!r}")
        else:
            out[k] = v
    return out


def _agent(agent: str) -> str:
    """The canonical agent id, or ``unknown`` for none or one that can't be an id."""
    from auditor.trailers import parse_agent

    return parse_agent(agent) or UNKNOWN_AGENT


def scope_key(repo: str, finding_class: str, agent: str = "") -> str:
    return f"{repo}/{finding_class or UNCLASSIFIED}/{_agent(agent)}"


def split_scope(key: str) -> tuple[str, str, str] | None:
    """``(repo, class, agent)`` of a scope key, or None for a key from before per-agent scopes."""
    parts = key.split("/", 2)
    return (parts[0], parts[1], parts[2]) if len(parts) == 3 and all(parts) else None


def _override(cfg: Config, repo: str, finding_class: str, agent: str = "") -> Override | None:
    """The most specific override for the scope: an exact class beats ``*``, then an exact agent."""
    cls, ag = finding_class or UNCLASSIFIED, _agent(agent)
    hits = [o for o in cfg.overrides if o["repo"] == repo and o["class"] in (cls, "*")
            and o.get("agent", "*") in (ag, "*")]
    return max(hits, key=lambda o: (o["class"] != "*", o.get("agent", "*") != "*"), default=None)


# ── the nightly step ─────────────────────────────────────────────────────────

def _pct(x: float) -> str:
    return f"{x * 100:.1f}%".replace(".0%", "%")


def _measured(v: Any) -> bool:
    """A threshold metric counts only as a finite real number: ``None``, a string, a bool, NaN (a 0/0 rate)
    or infinity was never shown to be met or breached."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def step(level: Level, since: datetime, metrics: dict[str, Any] | None, cfg: Config,
         now: datetime, *, agent: str = "") -> tuple[Level, str]:
    """One night's move for a scope: (new level, why). The ``unknown`` agent is never promoted:
    unattributed PRs are any agent's, so they can't earn a named one autonomy."""
    m = metrics or {}
    breaches = [f"{k.replace('_rate', '').replace('_', ' ')} {_pct(m[k])} > {_pct(t)}"
                for k, t in cfg.thresholds.items() if _measured(m.get(k)) and m[k] > t]
    if breaches:
        if _rank(level) <= _rank(cfg.floor):
            return level, f"held at {level} (the floor): " + "; ".join(breaches)
        return LEVELS[_rank(level) - 1], "demoted: " + "; ".join(breaches)
    if _rank(level) >= _rank(cfg.ceiling):
        return level, f"at the ceiling ({cfg.ceiling})"
    missing = []
    if _agent(agent) == UNKNOWN_AGENT:
        missing.append("PRs credited to no agent earn no autonomy (validate_patch with your own agent token)")
    prs = int(m.get("prs") or 0)
    if prs < cfg.window_prs:
        missing.append(f"{prs} of {cfg.window_prs} mature agent PRs")
    # A threshold with no number (no outcomes observed yet, a renamed key, a partial computation) was never
    # shown to be met: it blocks promotion, though it isn't a breach to demote on.
    unmeasured = [k for k in cfg.thresholds if not _measured(m.get(k))]
    if unmeasured:
        missing.append("no data for " + ", ".join(unmeasured))
    if m.get("unproven"):
        missing.append(f"{m['unproven']} pack(s) resolved without evidence")
    days = (now - since).days
    if days < cfg.min_days_at_level:
        missing.append(f"{days} of {cfg.min_days_at_level} days at {level}")
    if missing:
        return level, "not yet: " + "; ".join(missing)
    return LEVELS[_rank(level) + 1], f"promoted: {prs} PRs within every threshold, {days} days at {level}"


def _parse(ts: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def load_state(output_dir: str | Path) -> dict[str, Any]:
    try:
        data = json.loads((Path(output_dir) / STATE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"scopes": {}}
    return data if isinstance(data, dict) and isinstance(data.get("scopes"), dict) else {"scopes": {}}


def refresh(output_dir: str | Path, *, trust_report: dict[str, Any] | None = None, cfg: Config | None = None,
            now: datetime | None = None) -> dict[str, Any]:
    """Move every scope one step, write ``autonomy.json`` and append to the history."""
    from auditor.trust_metrics import load_report

    out = Path(output_dir)
    cfg = cfg or load_config()
    now = now or datetime.now(UTC)
    report = trust_report if trust_report is not None else (load_report(out) or {})
    by_scope = report.get("by_scope") or {}
    prev = load_state(out)["scopes"]
    scopes: dict[str, Any] = {}
    changes = []
    for key in sorted(set(by_scope) | set(prev)):
        parts = split_scope(key)
        if parts is None:  # a (repo, class) scope from before per-agent scopes: no agent earned it
            changes.append({"scope": key, "from": (prev.get(key) or {}).get("level"), "to": None,
                            "reason": "retired: scopes are per agent now"})
            continue
        repo, cls, agent = parts
        old = prev.get(key) or {}
        level = lvl if is_level(lvl := old.get("level")) else cfg.default
        since = _parse(old.get("since")) or now
        pin = _override(cfg, repo, cls, agent)
        if pin:
            new, why = pin["level"], f"pinned: {pin['reason']}"
        else:
            new, why = step(level, since, by_scope.get(key), cfg, now, agent=agent)
            if _rank(new) > _rank(cfg.ceiling):  # the ceiling was lowered since
                new, why = cfg.ceiling, f"lowered to the ceiling ({cfg.ceiling})"
        if new != level:
            changes.append({"scope": key, "from": level, "to": new, "reason": why})
            since = now
        scopes[key] = {"level": new, "since": since.isoformat(), "reason": why, "metrics": by_scope.get(key)}
    state = {"generated_at": now.isoformat(), "default": cfg.default, "ceiling": cfg.ceiling,
             "window_prs": cfg.window_prs, "scopes": scopes}
    atomic_write_text(out / STATE_NAME, json.dumps(state, indent=1))
    with (out / HISTORY_NAME).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": now.isoformat(), "changes": changes,
                             "levels": dict(Counter(s["level"] for s in scopes.values()))}) + "\n")
    return state


def refresh_quietly(output_dir: str | Path) -> dict[str, Any]:
    """Pipeline tail: never fails the run. A bad config keeps yesterday's levels and says why."""
    try:
        state = refresh(output_dir)
    except Exception as exc:  # noqa: BLE001 — the levels stay as they were; the log says why
        logger.warning("autonomy refresh failed: %s", exc)
        return {"error": str(exc)[:300]}
    return {"scopes": len(state["scopes"]),
            "levels": dict(Counter(s["level"] for s in state["scopes"].values()))}


# ── asking ───────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Decision:
    level: Level
    reason: str
    scope: str
    irreversible: bool = False

    @property
    def may_open_pr(self) -> bool:
        return _rank(self.level) >= _rank("draft_pr")

    @property
    def draft(self) -> bool:
        return self.level == "draft_pr"


# The rules that decide whether an agent may merge (fnmatch globs, any repo): a PR touching one waits for a person.
POLICY_PATHS: tuple[str, ...] = (
    "autonomy.yaml", "*/autonomy.yaml", "guard_seeds.yaml", "*/guard_seeds.yaml",
    "auditor/autonomy.py", "auditor/evidence.py", "auditor/reland.py", "auditor/suspension.py",
    "auditor/house_rules.md", "auditor/merge_trust.py",
)


def policy_reason(paths: list[str] | tuple[str, ...]) -> str:
    """Why a change touches the merge policy itself (``POLICY_PATHS``), or ""."""
    for p in paths:
        p = p.strip().removeprefix("./")
        hit = next((g for g in POLICY_PATHS if fnmatch.fnmatch(p.lower(), g)), None)
        if hit:
            return f"{p} matches {hit}"
    return ""


def irreversible_reason(cfg: Config, finding_class: str, paths: list[str] | tuple[str, ...], title: str) -> str:
    """Why a change counts as irreversible (auth, secrets, migrations, data deletion), or ""."""
    if finding_class in cfg.irreversible_classes:
        return f"class {finding_class}"
    for p in paths:
        hit = next((g for g in cfg.irreversible_paths if fnmatch.fnmatch(p.lower(), g.lower())), None)
        if hit:
            return f"{p} matches {hit}"
    for pat in cfg.irreversible_titles:
        if pat.search(title or ""):
            return f"title matches {pat.pattern}"
    return ""


def decide(repo: str, finding_class: str = "", *, agent: str = "", paths: list[str] | tuple[str, ...] = (),
           title: str = "", output_dir: str | Path | None = None, cfg: Config | None = None) -> Decision:
    """The level *agent* may act at for this change, and why. Without an agent the answer is the
    ``unknown`` scope's, which is never promoted."""
    cfg = cfg or load_config()
    key = scope_key(repo, finding_class, agent)
    # The kill switch (#273) wins over everything: a suspended scope opens nothing.
    from auditor import suspension

    _, cls_k, agent_k = key.split("/", 2)
    if sus := suspension.covering(repo, cls_k, agent_k, output_dir=output_dir):
        return Decision("report", f"suspended ({sus['id']}): {sus['reason']}", key, False)
    pin = _override(cfg, repo, finding_class, agent)
    if pin:
        level, why = pin["level"], f"pinned: {pin['reason']}"
    else:
        cur = load_state(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")["scopes"].get(key) or {}
        level = lvl if is_level(lvl := cur.get("level")) else cfg.default
        why = str(cur.get("reason") or f"{cfg.default} (default: no measured history yet)")
        if _rank(level) > _rank(cfg.ceiling):
            level, why = cfg.ceiling, f"capped at the ceiling ({cfg.ceiling})"
    irr = irreversible_reason(cfg, finding_class, paths, title)
    if irr and _rank(level) > _rank("draft_pr"):
        return Decision("draft_pr", f"irreversible ({irr}): never above draft_pr", key, True)
    if (pol := policy_reason(paths)) and _rank(level) > _rank("ready_pr"):
        return Decision("ready_pr", f"merge policy ({pol}): a person merges it", key, bool(irr))
    return Decision(level, why, key, bool(irr))



def _capped(d: Decision, level: Level, why: str) -> Decision:
    """*d*, held to at most *level*, with *why* in front of its reason."""
    if _rank(d.level) <= _rank(level):
        return Decision(d.level, f"{why}; {d.reason}", d.scope, d.irreversible)
    return Decision(level, f"{why}: never above {level}", d.scope, d.irreversible)


def decide_pr(repo: str, pr: int, *, output_dir: str | Path | None = None, cfg: Config | None = None,
              fetch: Any = None) -> tuple[Decision, Any]:
    """The level the agent behind PR *pr* may act at, from server-side records only (``merge_trust.derive``),
    and what was derived. With several finding classes the lowest level wins."""
    from auditor import merge_trust

    cfg = cfg or load_config()
    got = merge_trust.derive(repo, pr, output_dir, fetch=fetch)
    if got.paths is None:  # nothing is known about the change, not even whether it is irreversible
        return _capped(decide(repo, output_dir=output_dir, cfg=cfg), "draft_pr",
                       f"fail closed (the PR couldn't be read: {got.problem})"), got
    picks = [decide(repo, cls, agent=got.agent, paths=got.paths, title=got.title, output_dir=output_dir, cfg=cfg)
             for cls in (got.classes or [""])]
    d = min(picks, key=lambda x: _rank(x.level))
    if got.problem:
        d = _capped(d, "ready_pr", f"human review ({got.problem})")
    if got.draft:
        d = _capped(d, "ready_pr", "the PR is a draft")
    return d, got
