"""Hash-split comparisons (#546 task 6): which agent the pack loop gives each pack of a risk tier, declared in one
place (``config/comparisons.yaml``), so agents can be compared on like work without an exclusive lane.

A **comparison** has a name, a tier (``LOW`` or ``MEDIUM``), a salt, two or more arms (an agent id as the server
credits it and the model the pack loop runs it on) and an optional start date. Each pack is dealt to one arm by a
hash of its id (:func:`deal`), so the arms get comparable work, a pack keeps its arm on every retry and every night,
and the deal can be checked by anyone with the id (:func:`explain`, ``ai-audit compare assign``,
``GET /audit/trust/comparisons/assign``):

* **even** (no ``share_pct``): ``sha256("<salt>:<pack id>") mod len(arms)`` indexes the arms. Every pack of the
  tier gets an arm.
* **shares** (``share_pct`` on every arm): the pack's point, ``sha256(...) mod 10000 / 100``, falls in an arm's band,
  in the order listed; past the last band the pack falls through.

``pack_loop.route`` walks the comparisons of a pick's tier in order: the first that deals it an arm the pick may go
to (:func:`auditor.pack_loop.arm_hold`) wins; a pack that falls through, or whose arm is held, goes on to the next,
and one none deals goes to the tier's model. HIGH packs and every security or sensitive pack never reach a
comparison: the tiers rule sends them to Opus first, and a HIGH comparison is refused on load. This one deal is the
pack loop's only split: the LOW Haiku/Sonnet trial and the outside models' shares (``pack_loop.outside`` in
config/limits.yaml before this) are comparisons here, with the salts they had, so no pack changed arm.

Nothing here reads or moves a rank: a comparison informs a person (``auditor/comparison_report.py``).
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

CONFIG_PATH = "config/comparisons.yaml"
ENV = "AI_AUDIT_COMPARISONS_CONFIG"  # another file, for a test or a trial run
SPLIT_TIERS = ("LOW", "MEDIUM")  # HIGH goes to Opus by the tiers rule: never split
BAND_POINTS = 10000  # a pack's point in a shares split: sha256 mod this, / 100, in percent
_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9.]+)*")
_ARM_KEYS = {"agent", "model", "share_pct"}
_KEYS = {"name", "tier", "salt", "start", "arms", "note"}


class ComparisonsError(ValueError):
    """config/comparisons.yaml holds something this module refuses."""


@dataclass(frozen=True)
class Arm:
    agent: str  # canonical agent id (trailers.parse_agent), as the server credits the arm's validations
    model: str  # what the pack loop runs the arm on (pack_loop.agent_for(model) == agent)
    share_pct: float | None = None


@dataclass(frozen=True)
class Comparison:
    name: str
    tier: str
    salt: str
    arms: tuple[Arm, ...]
    start: date | None = None
    note: str = ""
    source: str = CONFIG_PATH

    @property
    def deal_rule(self) -> str:
        """``even`` or ``shares``."""
        return "shares" if self.arms and self.arms[0].share_pct is not None else "even"

    @property
    def covers_pct(self) -> float:
        """The percent of the tier's packs this comparison deals an arm (the rest fall through)."""
        return 100.0 if self.deal_rule == "even" else round(sum(a.share_pct or 0 for a in self.arms), 4)

    def started(self, today: date) -> bool:
        return self.start is None or today >= self.start

    def rule_text(self) -> str:
        if self.deal_rule == "even":
            return f"sha256({self.salt}:<pack id>) mod {len(self.arms)} indexes the arms: every {self.tier} pack gets one"
        return (f"sha256({self.salt}:<pack id>) mod {BAND_POINTS} / 100 falls in an arm's band, in order; past "
                f"{self.covers_pct:g}% the pack falls through")

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "tier": self.tier, "salt": self.salt, "deal": self.deal_rule,
                "start": self.start.isoformat() if self.start else None, "covers_pct": self.covers_pct,
                "rule": self.rule_text(), "note": self.note, "source": f"{self.source}: comparisons[{self.name}]",
                "arms": [{"agent": a.agent, "model": a.model, "share_pct": a.share_pct,
                          "source": f"{self.source}: comparisons[{self.name}].arms"} for a in self.arms]}


def hash_int(salt: str, pack_id: str) -> int:
    """The one hash every deal uses: ``sha256("<salt>:<pack id>")`` as an integer."""
    return int(hashlib.sha256(f"{salt}:{pack_id}".encode()).hexdigest(), 16)


def point(salt: str, pack_id: str) -> float:
    """A pack's point in 0-100 for a shares split."""
    return hash_int(salt, pack_id) % BAND_POINTS / 100


def deal(c: Comparison, pack_id: str) -> Arm | None:
    """The arm *c* deals *pack_id*, or None when it falls past the last band. Deterministic: the salt and the id
    alone decide it, never the date, the order of packs or anything stored."""
    h = hash_int(c.salt, pack_id)
    if c.deal_rule == "even":
        return c.arms[h % len(c.arms)]
    p = h % BAND_POINTS / 100
    edge = 0.0
    for a in c.arms:
        lo, edge = edge, edge + float(a.share_pct or 0)
        if lo <= p < edge:
            return a
    return None


# ── the config ───────────────────────────────────────────────────────────────

def config_file() -> Path:
    """The file :func:`load` reads: ``AI_AUDIT_COMPARISONS_CONFIG``, else the profile's or the suite's."""
    from auditor.profile import config_path

    return Path(os.getenv(ENV, "").strip() or config_path("comparisons.yaml", CONFIG_PATH))


def _date(v: Any, where: str) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v))
    except ValueError:
        raise ComparisonsError(f"{where}: start must be a date (YYYY-MM-DD), got {v!r}") from None


def _arm(raw: Any, where: str) -> Arm:
    from auditor.trailers import agent_for, parse_agent

    if not isinstance(raw, dict):
        raise ComparisonsError(f"{where}: an arm is {{agent, model}}, got {raw!r}")
    if extra := set(raw) - _ARM_KEYS:
        raise ComparisonsError(f"{where}: unknown key(s) {', '.join(sorted(map(str, extra)))}")
    model, agent = str(raw.get("model") or "").strip(), parse_agent(str(raw.get("agent") or ""))
    if not model or not agent:
        raise ComparisonsError(f"{where}: an arm needs an agent id (<tool>:<model>) and a model")
    try:
        runs_as = agent_for(model)
    except ValueError as exc:
        raise ComparisonsError(f"{where}: model {model!r}: {exc}") from None
    if runs_as != agent:
        raise ComparisonsError(f"{where}: agent {agent!r} is not the agent model {model!r} runs as ({runs_as}): the "
                               "report credits an arm by the agent its sessions' tokens name")
    share = raw.get("share_pct")
    if share is not None and (isinstance(share, bool) or not isinstance(share, (int, float)) or not 0 < share <= 100):
        raise ComparisonsError(f"{where}: share_pct must be a percentage, more than 0 and at most 100, got {share!r}")
    return Arm(agent=agent, model=model, share_pct=None if share is None else float(share))


def _comparison(raw: Any, i: int, source: str) -> Comparison:
    where = f"{source}: comparisons[{i}]"
    if not isinstance(raw, dict):
        raise ComparisonsError(f"{where} must be a mapping")
    if extra := set(raw) - _KEYS:
        raise ComparisonsError(f"{where}: unknown key(s) {', '.join(sorted(map(str, extra)))}")
    name = str(raw.get("name") or "")
    if not _NAME_RE.fullmatch(name):
        raise ComparisonsError(f"{where}: name must be lowercase words and digits joined by '-', got {name!r}")
    where = f"{source}: comparisons[{name}]"
    tier = str(raw.get("tier") or "").upper()
    if tier == "HIGH":
        raise ComparisonsError(f"{where}: HIGH packs go to Opus by the tiers rule (pack_loop.route) and are never "
                               "split; a person changes that rule before a HIGH comparison can run")
    if tier not in SPLIT_TIERS:
        raise ComparisonsError(f"{where}: tier must be one of {', '.join(SPLIT_TIERS)}, got {raw.get('tier')!r}")
    arms_raw = raw.get("arms")
    if not isinstance(arms_raw, list) or not arms_raw:
        raise ComparisonsError(f"{where}: arms must be a list")
    arms = tuple(_arm(a, f"{where}.arms[{j}]") for j, a in enumerate(arms_raw))
    shares = [a.share_pct is not None for a in arms]
    if any(shares) and not all(shares):
        raise ComparisonsError(f"{where}: share_pct on every arm or on none")
    if not any(shares) and len(arms) < 2:
        raise ComparisonsError(f"{where}: an even split needs two or more arms")
    if (total := sum(a.share_pct or 0 for a in arms)) > 100:
        raise ComparisonsError(f"{where}: the shares add up to {total:g}%, more than every pack")
    if len({a.model for a in arms}) != len(arms):
        raise ComparisonsError(f"{where}: an arm is listed twice")
    salt = str(raw.get("salt") or name).strip()
    return Comparison(name=name, tier=tier, salt=salt, arms=arms, start=_date(raw.get("start"), where),
                      note=str(raw.get("note") or ""), source=source)


def parse(raw: Any, source: str = CONFIG_PATH) -> list[Comparison]:
    """The comparisons in a loaded YAML document. Raises :class:`ComparisonsError` on anything it refuses."""
    if raw is None:
        return []
    if not isinstance(raw, dict) or set(raw) - {"comparisons"}:
        raise ComparisonsError(f"{source}: want one key, comparisons: a list")
    items = raw.get("comparisons") or []
    if not isinstance(items, list):
        raise ComparisonsError(f"{source}: comparisons must be a list")
    out = [_comparison(c, i, source) for i, c in enumerate(items)]
    names = [c.name for c in out]
    if dup := sorted({n for n in names if names.count(n) > 1}):
        raise ComparisonsError(f"{source}: comparison name(s) used twice: {', '.join(dup)}")
    return out


_cache: tuple[str, int, list[Comparison]] | None = None


def load(path: str | Path | None = None) -> list[Comparison]:
    """Every comparison, in config order. A missing file is none (every pack goes to its tier's model, with a
    warning); a bad one raises :class:`ComparisonsError`, as a bad limits file does."""
    global _cache
    p = Path(path) if path is not None else config_file()
    try:
        mtime = p.stat().st_mtime_ns
    except OSError:
        logger.warning("no %s: no comparison deals a pack, every one goes to its tier's model", p)
        return []
    if _cache is not None and _cache[0] == str(p) and _cache[1] == mtime:
        return _cache[2]
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ComparisonsError(f"{p}: can't be read: {exc}") from exc
    try:
        rel = str(p.resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        rel = str(p)
    got = parse(raw, rel)
    _cache = (str(p), mtime, got)
    return got


def for_tier(tier: str, comparisons: list[Comparison] | None = None) -> list[Comparison]:
    return [c for c in (load() if comparisons is None else comparisons) if c.tier == tier]


def by_name(name: str, comparisons: list[Comparison] | None = None) -> Comparison | None:
    return next((c for c in (load() if comparisons is None else comparisons) if c.name == name), None)


def models(comparisons: list[Comparison] | None = None) -> list[str]:
    """Every model an arm runs on, once each, in config order (the watchdog prices them)."""
    return list(dict.fromkeys(a.model for c in (load() if comparisons is None else comparisons) for a in c.arms))


# ── where one pack goes, and why ─────────────────────────────────────────────

@dataclass
class Step:
    """One comparison's say on one pack."""
    comparison: str
    outcome: str  # dealt | held | falls_through | not_started
    arm: Arm | None = None
    why: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"comparison": self.comparison, "outcome": self.outcome,
                "agent": self.arm.agent if self.arm else None, "model": self.arm.model if self.arm else None,
                "why": self.why}


@dataclass
class Assignment:
    """Where a pack of *tier* goes: the comparison and arm that took it (None: the tier's model), and every step."""
    tier: str
    comparison: Comparison | None = None
    arm: Arm | None = None
    steps: list[Step] = field(default_factory=list)


def walk(pack_id: str, tier: str, *, hold: Any = None, today: date | None = None,
         comparisons: list[Comparison] | None = None) -> Assignment:
    """Walk *tier*'s comparisons for *pack_id*: the first that deals it an arm *hold* (``arm -> why, or ""``)
    doesn't hold back takes it. *today* decides only whether a comparison has started."""
    today = today or datetime.now(UTC).date()
    got = Assignment(tier=tier)
    for c in for_tier(tier, comparisons):
        if not c.started(today):
            got.steps.append(Step(c.name, "not_started", why=f"starts {c.start}"))
            continue
        arm = deal(c, pack_id)
        if c.deal_rule == "even":
            idx = hash_int(c.salt, pack_id) % len(c.arms)
            how = f"sha256({c.salt}:{pack_id}) mod {len(c.arms)} = {idx}"
        else:
            how = f"point {point(c.salt, pack_id):.2f} of 100 ({c.salt})"
        if arm is None:
            got.steps.append(Step(c.name, "falls_through", why=f"{how}: past the {c.covers_pct:g}% the arms share"))
            continue
        held = hold(arm) if hold else ""
        if held:
            got.steps.append(Step(c.name, "held", arm, f"{how}: {arm.agent}'s, held: {held}"))
            continue
        share = f", a {arm.share_pct:g}% share" if arm.share_pct is not None else ""
        got.steps.append(Step(c.name, "dealt", arm, f"{how}: {arm.agent}{share}"))
        got.comparison, got.arm = c, arm
        return got
    return got
