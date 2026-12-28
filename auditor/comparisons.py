"""Hash-split comparisons (#546 task 6): which agent the pack loop gives each pack of a risk tier, declared in one
place (``config/comparisons.yaml``), so agents can be compared on like work without an exclusive lane.

A **comparison** has a name, a tier (``LOW``, ``MEDIUM`` or ``HIGH``), a salt, two or more arms (an agent id as the server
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
and one none deals goes to the tier's model. CRITICAL packs and every security or sensitive pack never reach a
comparison: the tiers rule sends them to Opus first. A ``HIGH`` comparison deals only HIGH packs
(:data:`TIER_SEVERITIES`), and a HIGH pack none deals goes to Opus (owner's call, 2026-12-13). This one deal is the
pack loop's only split: the LOW Haiku/Sonnet trial and the outside models' shares (``pack_loop.outside`` in
config/limits.yaml before this) are comparisons here, with the salts they had, so no pack changed arm.

A comparison may also name a **fixed sample** (``sample: samples/<name>.json``, beside the config): the ids it may
deal, drawn once by ``ai-audit compare draw`` from packs the loop would pick. The hash still deals every one of them
(loading checks the file's arms against :func:`deal`, so the file can't move a pack), and a pack outside the sample
falls through. ``ai-audit compare run`` works what is left of it, each pack once, so an arm stops at its sample size.

An arm may carry a **stop** date: from that day (UTC) it deals nothing new, and a pack the hash gives it goes on
to the next comparison as if the arm were held. The hash and the sample are unchanged, so the sample file still
loads and what the arm did before the date is still reported. This is how an arm leaves a running comparison.

A pack whose model is down for the night goes to another model of its tier (:func:`tier_mix`, ``pack_loop``). That session
belongs to no comparison: its run-log line keeps the first model, its comparison and the reason (``handed``), and the
report shows it apart. A fixed sample's packs are never handed over: they wait for their arm.

Nothing here reads or moves a rank: a comparison informs a person (``auditor/comparison_report.py``).
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from auditor.hash_deal import BAND_POINTS, band, hash_int, point

if TYPE_CHECKING:
    from auditor.model_registry import Mix

logger = logging.getLogger(__name__)

CONFIG_PATH = "config/comparisons.yaml"
ENV = "AI_AUDIT_COMPARISONS_CONFIG"  # another file, for a test or a trial run
SPLIT_TIERS = ("LOW", "MEDIUM", "HIGH")
# The severities a comparison of each tier deals. HIGH is risk's HIGH tier without CRITICAL: CRITICAL packs go to
# Opus by the tiers rule (pack_loop.route), never split.
TIER_SEVERITIES: dict[str, tuple[str, ...]] = {"LOW": ("LOW", "INFO"), "MEDIUM": ("MEDIUM",), "HIGH": ("HIGH",)}
_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9.]+)*")
_ARM_KEYS = {"agent", "model", "share_pct", "stop"}
_KEYS = {"name", "tier", "salt", "start", "arms", "note", "sample"}


class ComparisonsError(ValueError):
    """config/comparisons.yaml holds something this module refuses."""


@dataclass(frozen=True)
class Arm:
    agent: str  # canonical agent id (trailers.parse_agent), as the server credits the arm's validations
    model: str  # what the pack loop runs the arm on (pack_loop.session_agent(model) == agent)
    share_pct: float | None = None
    stop: date | None = None  # from this day (UTC) the arm deals nothing new: its packs go on to the next comparison

    def stopped(self, today: date) -> bool:
        return self.stop is not None and today >= self.stop


@dataclass(frozen=True)
class Comparison:
    name: str
    tier: str
    salt: str
    arms: tuple[Arm, ...]
    start: date | None = None
    note: str = ""
    source: str = CONFIG_PATH
    sample: str = ""  # the fixed sample's file, as the config names it ("" none: every pack of the tier)
    sample_ids: tuple[tuple[str, str], ...] = ()  # (pack id, agent), in the file's order

    def in_sample(self, pack_id: str) -> bool:
        return not self.sample or any(pid == pack_id for pid, _ in self.sample_ids)

    def __post_init__(self) -> None:
        # Checked where every Comparison is built, not only on load: the deal rule is read from the arms, so
        # a mix of set and unset shares would give a rule that describes only some of them.
        where = f"{self.source}: comparisons[{self.name}]"
        shares = [a.share_pct is not None for a in self.arms]
        if any(shares) and not all(shares):
            raise ComparisonsError(f"{where}: share_pct on every arm or on none")
        if (total := sum(a.share_pct or 0 for a in self.arms)) > 100:
            raise ComparisonsError(f"{where}: the shares add up to {total:g}%, more than every pack")

    @property
    def deal_rule(self) -> str:
        """``even`` or ``shares``."""
        return "shares" if self.arms and all(a.share_pct is not None for a in self.arms) else "even"

    @property
    def covers_pct(self) -> float:
        """The percent of the tier's packs this comparison deals an arm (the rest fall through)."""
        return 100.0 if self.deal_rule == "even" else round(sum(a.share_pct or 0 for a in self.arms), 4)

    def started(self, today: date) -> bool:
        return self.start is None or today >= self.start

    def rule_text(self) -> str:
        if self.deal_rule == "even":
            return (f"sha256({self.salt}:<pack id>) mod {len(self.arms)} indexes the arms: every "
                    f"{'sampled ' if self.sample else ''}{self.tier} pack gets one")
        return (f"sha256({self.salt}:<pack id>) mod {BAND_POINTS} / 100 falls in an arm's band, in order; past "
                f"{self.covers_pct:g}% the pack falls through")

    def sample_text(self) -> str:
        if not self.sample:
            return ""
        per = {a.agent: sum(1 for _, g in self.sample_ids if g == a.agent) for a in self.arms}
        return (f"only the {len(self.sample_ids)} packs of the fixed sample {self.sample} "
                f"({', '.join(f'{n}' for n in per.values())} per arm), each worked once")

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "tier": self.tier, "salt": self.salt, "deal": self.deal_rule,
                "start": self.start.isoformat() if self.start else None, "covers_pct": self.covers_pct,
                "rule": self.rule_text() + (f"; {self.sample_text()}" if self.sample else ""), "note": self.note,
                "source": f"{self.source}: comparisons[{self.name}]", "sample": self.sample or None,
                "sample_per_arm": {a.agent: sum(1 for _, g in self.sample_ids if g == a.agent)
                                   for a in self.arms} if self.sample else None,
                "arms": [{"agent": a.agent, "model": a.model, "share_pct": a.share_pct,
                          "stop": a.stop.isoformat() if a.stop else None,
                          "source": f"{self.source}: comparisons[{self.name}].arms"} for a in self.arms]}


def deal(c: Comparison, pack_id: str) -> Arm | None:
    """The arm *c* deals *pack_id*, or None when it falls past the last band. Deterministic: the salt and the id
    alone decide it, never the date, the order of packs or anything stored."""
    if c.deal_rule == "even":
        return c.arms[hash_int(c.salt, pack_id) % len(c.arms)]
    i = band([a.share_pct or 0 for a in c.arms], point(c.salt, pack_id))
    return None if i is None else c.arms[i]


# ── the config ───────────────────────────────────────────────────────────────

def config_file() -> Path:
    """The file :func:`load` reads: ``AI_AUDIT_COMPARISONS_CONFIG``, else the profile's or the suite's."""
    from auditor.profile import config_path

    return Path(os.getenv(ENV, "").strip() or config_path("comparisons.yaml", CONFIG_PATH))


def _date(v: Any, where: str, key: str = "start") -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v))
    except ValueError:
        raise ComparisonsError(f"{where}: {key} must be a date (YYYY-MM-DD), got {v!r}") from None


def _arm(raw: Any, where: str) -> Arm:
    from auditor.trailers import parse_agent, session_agent

    if not isinstance(raw, dict):
        raise ComparisonsError(f"{where}: an arm is {{agent, model}}, got {raw!r}")
    if extra := set(raw) - _ARM_KEYS:
        raise ComparisonsError(f"{where}: unknown key(s) {', '.join(sorted(map(str, extra)))}")
    model, agent = str(raw.get("model") or "").strip(), parse_agent(str(raw.get("agent") or ""))
    if not model or not agent:
        raise ComparisonsError(f"{where}: an arm needs an agent id (<tool>:<model>) and a model")
    try:
        runs_as = session_agent(model)
    except ValueError as exc:
        raise ComparisonsError(f"{where}: model {model!r}: {exc}") from None
    if runs_as != agent:
        raise ComparisonsError(f"{where}: agent {agent!r} is not the agent model {model!r} runs as ({runs_as}): the "
                               "report credits an arm by the agent its sessions' tokens name")
    share = raw.get("share_pct")
    if share is not None and (isinstance(share, bool) or not isinstance(share, (int, float)) or not 0 < share <= 100):
        raise ComparisonsError(f"{where}: share_pct must be a percentage, more than 0 and at most 100, got {share!r}")
    return Arm(agent=agent, model=model, share_pct=None if share is None else float(share),
               stop=_date(raw.get("stop"), where, "stop"))


def _sample(c: Comparison, rel: str, base: Path | None, where: str) -> tuple[tuple[str, str], ...]:
    """The fixed sample's (pack id, agent) pairs, checked: the file names this comparison, its arms are this
    comparison's, every id once, and each id's arm is the one :func:`deal` gives it (a file can't move a pack)."""
    import json

    path = Path(rel) if Path(rel).is_absolute() else (base or Path.cwd()) / rel
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ComparisonsError(f"{where}: sample {rel} can't be read: {exc} (draw it: ai-audit compare draw "
                               f"{c.name} --per-arm N --write)") from None
    if not isinstance(doc, dict) or doc.get("comparison") != c.name or not isinstance(doc.get("arms"), dict):
        raise ComparisonsError(f"{where}: sample {rel} isn't a sample of {c.name}")
    agents = {a.agent: a for a in c.arms}
    pairs: list[tuple[str, str]] = []
    for agent, ids in doc["arms"].items():
        if agent not in agents or not isinstance(ids, list):
            raise ComparisonsError(f"{where}: sample {rel} names {agent!r}, not an arm of {c.name}")
        for pid in ids:
            dealt = deal(c, str(pid))
            if dealt is None or dealt.agent != agent:
                raise ComparisonsError(f"{where}: sample {rel} puts {pid} on {agent}, but the hash deals it "
                                       f"{dealt.agent if dealt else 'no arm'}: draw it again")
            pairs.append((str(pid), agent))
    ids = [p for p, _ in pairs]
    if len(set(ids)) != len(ids):
        raise ComparisonsError(f"{where}: sample {rel} lists a pack twice")
    return tuple(pairs)


def _comparison(raw: Any, i: int, source: str, base: Path | None = None) -> Comparison:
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
    if tier not in SPLIT_TIERS:
        raise ComparisonsError(f"{where}: tier must be one of {', '.join(SPLIT_TIERS)}, got {raw.get('tier')!r}")
    arms_raw = raw.get("arms")
    if not isinstance(arms_raw, list) or not arms_raw:
        raise ComparisonsError(f"{where}: arms must be a list")
    arms = tuple(_arm(a, f"{where}.arms[{j}]") for j, a in enumerate(arms_raw))
    if not any(a.share_pct is not None for a in arms) and len(arms) < 2:
        raise ComparisonsError(f"{where}: an even split needs two or more arms")
    if len({a.model for a in arms}) != len(arms):
        raise ComparisonsError(f"{where}: an arm is listed twice")
    # Strip before the fallback: a spaces-only salt is truthy, then strips to "" and every such comparison would share it.
    salt = str(raw.get("salt") or "").strip() or name
    c = Comparison(name=name, tier=tier, salt=salt, arms=arms, start=_date(raw.get("start"), where),
                   note=str(raw.get("note") or ""), source=source)
    if sample := str(raw.get("sample") or "").strip():
        if c.deal_rule != "even":
            raise ComparisonsError(f"{where}: a fixed sample is for an even split")
        c = replace(c, sample=sample, sample_ids=_sample(c, sample, base, where))
    return c


def parse(raw: Any, source: str = CONFIG_PATH, base: Path | None = None) -> list[Comparison]:
    """The comparisons in a loaded YAML document. Raises :class:`ComparisonsError` on anything it refuses. *base*:
    the config file's directory, which a ``sample`` path is relative to."""
    if raw is None:
        return []
    if not isinstance(raw, dict) or set(raw) - {"comparisons"}:
        raise ComparisonsError(f"{source}: want one key, comparisons: a list")
    items = raw.get("comparisons") or []
    if not isinstance(items, list):
        raise ComparisonsError(f"{source}: comparisons must be a list")
    out = [_comparison(c, i, source, base) for i, c in enumerate(items)]
    names = [c.name for c in out]
    if dup := sorted({n for n in names if names.count(n) > 1}):
        raise ComparisonsError(f"{source}: comparison name(s) used twice: {', '.join(dup)}")
    return out


# path, mtime, the samples' mtimes, the comparisons, and their digest: one tuple, so a reader never pairs one
# config's comparisons with another's digest
_cache: tuple[str, int, tuple[int, ...], list[Comparison], str] | None = None


def digest() -> str:
    """Which config the deals come from: the sha256 prefix of the file :func:`load` read and of every fixed sample
    it names ("" with none). The shares change by hand, so a deal is read against the config that made it, not
    today's. A deal's own digest is :attr:`Assignment.config`, taken with the comparisons that made it."""
    return _loaded()[1]


def _sample_path(p: Path, sample: str) -> Path:
    return Path(sample) if Path(sample).is_absolute() else p.parent / sample


def _digest_of(text: str, p: Path, comps: list[Comparison]) -> str:
    h = hashlib.sha256(text.encode())
    for c in comps:
        if c.sample:
            h.update(b"\0" + c.sample.encode() + b"\0")
            try:
                h.update(_sample_path(p, c.sample).read_bytes())
            except OSError:
                h.update(b"\0missing")
    return h.hexdigest()[:12]


def _sample_stamp(p: Path, comps: list[Comparison]) -> tuple[int, ...]:
    """The fixed samples' mtimes: an edited sample file is read again, as an edited config is."""
    out = []
    for c in comps:
        if c.sample:
            try:
                out.append(_sample_path(p, c.sample).stat().st_mtime_ns)
            except OSError:
                out.append(-1)
    return tuple(out)


def load(path: str | Path | None = None) -> list[Comparison]:
    """Every comparison, in config order. A missing file is none (every pack goes to its tier's model, with a
    warning); a bad one, or a bad sample file, raises :class:`ComparisonsError`, as a bad limits file does."""
    return _loaded(path)[0]


def _loaded(path: str | Path | None = None) -> tuple[list[Comparison], str]:
    """:func:`load`'s comparisons with the digest of the files they came from."""
    global _cache
    p = Path(path) if path is not None else config_file()
    try:
        mtime = p.stat().st_mtime_ns
    except OSError:
        logger.warning("no %s: no comparison deals a pack, every one goes to its tier's model", p)
        return [], ""
    cached = _cache
    if (cached is not None and cached[0] == str(p) and cached[1] == mtime
            and cached[2] == _sample_stamp(p, cached[3])):
        return cached[3], cached[4]
    try:
        text = p.read_text(encoding="utf-8")
        raw = yaml.safe_load(text)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ComparisonsError(f"{p}: can't be read: {exc}") from exc
    try:
        rel = str(p.resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        rel = str(p)
    got = parse(raw, rel, p.parent)
    dig = _digest_of(text, p, got)
    _cache = (str(p), mtime, _sample_stamp(p, got), got, dig)
    return got, dig


def for_tier(tier: str, comparisons: list[Comparison] | None = None) -> list[Comparison]:
    return [c for c in (load() if comparisons is None else comparisons) if c.tier == tier]


def by_name(name: str, comparisons: list[Comparison] | None = None) -> Comparison | None:
    return next((c for c in (load() if comparisons is None else comparisons) if c.name == name), None)


def models(comparisons: list[Comparison] | None = None) -> list[str]:
    """Every model an arm runs on, once each, in config order (the watchdog prices them)."""
    return list(dict.fromkeys(a.model for c in (load() if comparisons is None else comparisons) for a in c.arms))


def tier_mix(tier: str, default: str, *, today: date | None = None,
             comparisons: list[Comparison] | None = None) -> Mix:
    """The models that work *tier* and the percent of its packs each is given, as the mix a pack is handed over in when
    its model is down (``pack_loop``): the arms of the tier's running comparisons and *default*, the tier's own model. A
    comparison's shares are of the packs that reach it, a stopped arm's go on, and what none deals is *default*'s. A
    fixed sample's arms aren't in it: they share the sample, not the tier."""
    from auditor.model_registry import Mix, MixArm

    today = today or datetime.now(UTC).date()
    left, pct = 100.0, dict[str, float]()
    for c in for_tier(tier, comparisons):
        if c.sample or not c.started(today):
            continue
        taken = 0.0
        for arm in c.arms:
            if not arm.stopped(today):
                got = left * _share(c, arm)
                pct[arm.model] = pct.get(arm.model, 0.0) + got
                taken += got
        left -= taken
    pct[default] = pct.get(default, 0.0) + left
    return Mix(f"pack-loop-{tier.lower()}", f"pack-loop-{tier.lower()}",
               tuple(MixArm(m, round(p, 6)) for m, p in pct.items() if p > 1e-6))


# ── where one pack goes, and why ─────────────────────────────────────────────

@dataclass
class Step:
    """One comparison's say on one pack."""
    comparison: str
    outcome: str  # dealt | held | falls_through | not_started
    arm: Arm | None = None
    why: str = ""
    # the hash's say, for analysis (#1139): the deal rule (even | shares), the pack's arm index (even) or point in
    # 0-100 (shares), and the configured chance a pack reaching this comparison lands where this one did, 0-1 (the
    # arm's share, or for falls_through the part no arm covers). None where no hash ran (not started, not sampled).
    rule: str | None = None
    position: float | None = None
    share: float | None = None
    # every arm's hold code at this pack, by agent ("" free; see the caller's codes), where a hash ran and codes
    # were asked for: which arms this pack could have reached, whichever one the hash picked
    holds: dict[str, str] | None = None

    def record(self) -> dict[str, Any]:
        """The step as a run log keeps it: what decided it, as numbers as well as words."""
        return {**self.as_dict(), "rule": self.rule, "position": self.position, "share": self.share,
                "holds": self.holds}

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
    config: str = ""  # :func:`digest` of the config these steps came from ("" when the caller passed the list)


def _share(c: Comparison, arm: Arm) -> float:
    return round(1 / len(c.arms) if c.deal_rule == "even" else float(arm.share_pct or 0) / 100, 6)


def sampled_for(pack_id: str, model: str, comps: list[Comparison] | None = None) -> bool:
    """Whether a fixed sample names *pack_id* for an arm on *model*: a person merged that file, so the pack is one a
    person named, which a local model's must be (``pack_loop.arm_hold_code``)."""
    comps = load() if comps is None else comps
    agents = {(c.name, a.agent) for c in comps for a in c.arms if a.model == model}
    return any(pid == pack_id and (c.name, agent) in agents for c in comps for pid, agent in c.sample_ids)


def walk(pack_id: str, tier: str, *, hold: Any = None, codes: Any = None, today: date | None = None,
         comparisons: list[Comparison] | None = None) -> Assignment:
    """Walk *tier*'s comparisons for *pack_id*: the first that deals it an arm *hold* (``arm -> why, or ""``)
    doesn't hold back takes it. *today* decides only whether a comparison has started. *codes* (``arm -> a short
    hold code, or ""``), if given, is asked of every arm of each comparison the hash runs on, a stopped arm being
    ``stopped``: :attr:`Step.holds`."""
    today = today or datetime.now(UTC).date()
    if comparisons is None:
        comparisons, dig = _loaded()
    else:
        dig = ""
    got = Assignment(tier=tier, config=dig)
    for c in for_tier(tier, comparisons):
        if not c.started(today):
            got.steps.append(Step(c.name, "not_started", why=f"starts {c.start}"))
            continue
        if not c.in_sample(pack_id):
            got.steps.append(Step(c.name, "falls_through", why=f"not in the fixed sample {c.sample}"))
            continue
        arm = deal(c, pack_id)
        position: float
        if c.deal_rule == "even":
            idx = hash_int(c.salt, pack_id) % len(c.arms)
            how, position = f"sha256({c.salt}:{pack_id}) mod {len(c.arms)} = {idx}", idx
        else:
            position = point(c.salt, pack_id)
            how = f"point {position:.2f} of 100 ({c.salt})"
        holds = ({a.agent: "stopped" if a.stopped(today) else codes(a) for a in c.arms} if codes is not None
                 else None)
        if arm is None:
            got.steps.append(Step(c.name, "falls_through", why=f"{how}: past the {c.covers_pct:g}% the arms share",
                                  rule=c.deal_rule, position=position, share=round(1 - c.covers_pct / 100, 6),
                                  holds=holds))
            continue
        held = f"the arm stopped on {arm.stop}" if arm.stopped(today) else (hold(arm) if hold else "")
        if held:
            got.steps.append(Step(c.name, "held", arm, f"{how}: {arm.agent}'s, held: {held}", c.deal_rule, position,
                                  _share(c, arm), holds))
            continue
        share = f", a {arm.share_pct:g}% share" if arm.share_pct is not None else ""
        got.steps.append(Step(c.name, "dealt", arm, f"{how}: {arm.agent}{share}", c.deal_rule, position,
                              _share(c, arm), holds))
        got.comparison, got.arm = c, arm
        return got
    return got
