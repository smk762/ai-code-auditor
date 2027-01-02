"""What each model of a mix found in the batch review, for a person deciding on its shares (#1636).
``ai-audit mix report``, ``GET /audit/trust/finders.json``. Read-only, calls no model, and nothing that ranks, gates or
routes work imports it.

**Which units.** Units dealt by the mix (the review cache's ``deals``) whose repo every model of the mix may see. The
deal is random by unit, so the models got comparable work. A model is judged only on units it was dealt *first*. When
one's provider is offline or out of credit, others review its units (until 2026-12-23, also when our own limit on it was
used up; now those wait): those are shown per model as handed over and taken on, and
compared with nothing. Left out too: units of repos closed to outside models (counted), packs a model found before the mix or outside the batch review (their ``found_by`` holds no review key of
these units), and packs an earlier scan already held (a re-report keeps its first finder).

**What becomes of a finding.** A finding that is new becomes a pack. *Confirmed*: resolved with a test that fails on dev
and passes with the fix. *Fixed, not proven*: resolved on weaker evidence. *Wrong*: closed as wontfix, but not as a
duplicate. These three are *judged*. *No verdict*: obsolete or a duplicate, which says nothing about the finding, or
closed by a person who said it is real and not worth fixing (``pack_decisions``): not wrong, and no test proves it.
Everything else is *undecided*: shown, and never counted as wrong.

**Per pair**, three measures, each ``better``, ``worse`` or ``not_enough_data`` (:data:`MEASURES`). The first decides the
pair's verdict: the share of reviewed units with a confirmed finding. It is the one a timid model can't win by staying
silent. Precision (the wrong share) alone would favour that model.

* The intervals shown are 95%. A verdict needs the interval at 5% *over all pairs together* to exclude zero, or 21 pairs
  of equal models would show about one false gap per measure.
* **Nights.** A pair is compared over the nights both reviewed units of their own, so a model that was out for part of
  the week is not set against nights it had no part in.
* **Balance.** A model short of budget reviews security-relevant units first, so its units can differ from the others'. A
  pair is therefore compared within risk groups whenever one of the two left units of those nights unreviewed.
  Each model's reviewed units are checked against all of them on risk, size, night and repo
  (:func:`balance`). A pair is compared within the groups of any other factor only when the check fails for one of the
  two, and then only over groups both reviewed.
* **Decision speed.** Undecided packs count as not confirmed *yet*, for every model alike. That is fair only if the
  models' packs are decided equally fast, so a pair whose shares decided within :data:`SPEED_DAYS` days differ, or are
  too few to compare, gets no verdict.
* **One set of units.** Hits, dollars, decision speed and the :data:`MIN_UNITS` minimum all come from the units left after
  both steps: the shared nights, and the groups both models reviewed.
* A model that reviewed under :data:`MIN_REVIEWED_SHARE` of its units of those nights gets no verdict either.

``deal_nights``, ``deals.risky`` and ``deals.chars`` come from the batch review. Where a cache lacks one, the report names
it in ``missing`` and gives no verdict.
"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from auditor.contracts import Finding

from auditor import binomial, cost_efficiency
from auditor.comparison_report import MIN_PER_ARM, detectable_gap

logger = logging.getLogger(__name__)

REPORT_NAME = "finder_report.json"
LANE = "audit_batch"
ALPHA = 0.05
CONF = 1 - ALPHA / 2  # each bound's, for a 95% interval
SPEED_DAYS = 3
MIN_UNITS = 100  # reviewed by each of a pair
MIN_REVIEWED_SHARE = 0.5
IMBALANCE = 0.1  # a standardised difference above this, and not by chance, is adjusted for
MIN_REPO_SHARE = 0.05  # smaller repos are one group
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")
MEASURES = {
    "confirmed_units": "share of reviewed units with a confirmed finding (more is better; decides the pair)",
    "wrong_share": "share of judged findings closed as wrong (less is better)",
    "usd_per_confirmed": "dollars per unit with a confirmed finding, as a ratio (less is better)",
}
LIMITS = (
    "Each unit is reviewed by one model, so nobody knows what a model missed. The split can show that one model confirms "
    "more per unit than another; which bugs only one of them finds needs the paired sample (ai-audit mix paired).",
    "Precision alone favours a timid model: one that reports only what it is sure of is seldom wrong and finds little. "
    "Read the wrong share only beside the confirmed share.",
    "The backlog was found mostly by the model that reviewed before the mix. A bug it already reported gives no model "
    "credit now, so models that find the same kind of bug as it does (itself above all) gain less.",
    "The model that wrote a finding also set its severity, and severity decides which model fixes the pack. So who judges "
    "a finding is not independent of who found it. judged_by shows the split; own is what a model judged itself.",
    "A wrong finding is an agent's judgement, not a proof. A confirmed one is proven by a test.",
    "Each measure is held to 5% over all pairs, but the three are not corrected together. In simulated reports on equal "
    "models, 3.5 to 7% gave a false verdict on at least one measure, and 1 to 2.7% on the one that decides the pair.",
    "A call that timed out is charged at an estimate, so the cost of a model that times out often is less certain.",
    "Grok alone is asked a second time when its first reply holds no findings list (asked_again), because it sometimes "
    "stops early. Its numbers are for that treatment, both calls charged; no other model gets a second try the same night.",
    "A model that ran out during a night is compared only within the risk groups it reviewed. Units another model took on "
    "for it are in no comparison.",
)


# ── the records ──────────────────────────────────────────────────────────────

@dataclass
class Unit:
    key: str  # of its review; of its latest deal while it has none
    unit: str  # the same whichever model reviews it
    repo: str
    model: str  # whose review the key names
    first: str  # the model the hash gave it
    reason: str  # why that isn't *model*, or ""
    opted_in: bool
    dealt_at: float
    risky: bool | None = None
    chars: int | None = None
    nights: list[tuple[float, str, str]] = field(default_factory=list)  # (at, state, why), oldest first
    reply: str | None = None
    reviewed_at: float | None = None
    findings: list[Finding] = field(default_factory=list)
    keys: set[str] = field(default_factory=set)  # every key whose charges are this unit's
    again: set[str] = field(default_factory=set)  # keys of later reviews of it, which don't count
    usd: float | None = None

    @property
    def own(self) -> bool:
        return self.model == self.first

    @property
    def night(self) -> date:
        return datetime.fromtimestamp(self.dealt_at, UTC).date()

    @property
    def state(self) -> str:
        return "reviewed" if self.reviewed_at is not None else self.nights[-1][1] if self.nights else "unknown"


@dataclass
class Pack:
    id: str
    unit: str
    severity: str
    outcome: str  # confirmed | fixed | wrong | no_verdict | undecided
    found_at: float
    decided_at: float | None = None
    decider: str = ""  # the agent that closed it, "" unknown
    false_positive: bool = False  # an agent said the code is fine as it is


JUDGED = ("confirmed", "fixed", "wrong")
WANTED = {"deals": ("risky", "chars"), "deal_nights": ("key", "at", "state", "why")}


def read_units(cache_path: str | Path, mix: str, start: float | None = None,
               end: float | None = None) -> tuple[list[Unit], list[str]]:
    """The units *mix* first dealt in [start, end), as the review cache holds them, and what the cache doesn't record.
    A review or a night from *end* on is not read.

    A cached review counts only when it is not older than the unit's deal. The cache keeps expired reviews, and the model
    that reviewed before the mix wrote them under the same keys, so a unit it deferred this week can still have one. The
    time of the deal is kept when a unit is dealt again and a review is stamped when it is read back, so this holds for a
    batch that ends on a later night. A ``reviewed`` row in ``deal_nights`` would say the same, but a night that stopped
    before writing its rows would lose its reviews for good: they are cached, so no later night deals those units."""
    path = Path(cache_path)
    if not path.is_file():
        return [], [f"no review cache at {path.name}"]
    end = math.inf if end is None else end
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)) as db:
        have = {t: {r[1] for r in db.execute(f"PRAGMA table_info({t})")} for t in WANTED}
        missing = [f"{t}.{c}" for t, cols in WANTED.items() for c in cols if c not in have[t]]
        if not have["deals"]:
            return [], missing
        extra = ", ".join(c if c in have["deals"] else "NULL" for c in WANTED["deals"])
        units, first = {}, {}
        for key, unit, repo, model, dealt_first, reason, opted, at, risky, chars in db.execute(
                f"SELECT key, unit, repo, model, first, reason, opted_in, dealt_at, {extra} FROM deals WHERE mix = ?", (mix,)):
            units[key] = Unit(key, unit, repo, model, dealt_first, reason or "", bool(opted), float(at), None if risky is None else bool(risky), chars)
            first[key] = float(at)
        if not any(m.startswith("deal_nights") for m in missing):
            for key, at, state, why in db.execute("SELECT key, at, state, why FROM deal_nights ORDER BY at, rowid"):
                if key in units and at < end:
                    units[key].nights.append((float(at), str(state), str(why or "")))
                    first[key] = min(first[key], float(at))
        for key, reply, at in db.execute("SELECT r.key, r.response, r.created_at FROM reviews r JOIN deals d "
                                         "ON d.key = r.key WHERE d.mix = ?", (mix,)):
            if units[key].dealt_at <= at < end:
                units[key].reply, units[key].reviewed_at = reply, float(at)
    same: dict[tuple[str, str, str], list[Unit]] = defaultdict(list)
    for u in units.values():
        same[u.unit, u.model, u.first].append(u)
    out = []
    for them in same.values():
        dealt = min(first[u.key] for u in them)
        if (start is None or dealt >= start) and dealt < end:
            out.append(_one(them))
    return out, missing


def _one(them: list[Unit]) -> Unit:
    """One unit from the rows one model has for it: a changed prompt or effort gives the same code a new review key. Its
    first review counts, a later one doesn't."""
    read = sorted((u for u in them if u.reviewed_at is not None), key=lambda u: u.reviewed_at or 0)
    kept = read[0] if read else max(them, key=lambda u: u.dealt_at)
    kept.again = {u.key for u in read[1:]}
    kept.keys = {u.key for u in them} - kept.again
    kept.dealt_at = min(u.dealt_at for u in them)
    kept.nights = sorted((n for u in them for n in u.nights), key=lambda n: n[0])
    return kept


def _parse_replies(units: Iterable[Unit]) -> None:
    from auditor.contracts import CodeUnit
    from auditor.llm_client import _parse_findings_json

    for u in units:
        # The cache records this unit's id and repo, not its file, symbol or source. Parse against those, not a
        # shared placeholder, so a finding can be traced to the unit that produced the reply.
        u.findings = _parse_findings_json(u.reply or "[]", CodeUnit(
            id=u.unit, repo=u.repo, file_path="", symbol="", kind="", language="", start_line=0, end_line=0,
        )) or []


def _ts(v: Any) -> float | None:
    try:
        at = datetime.fromisoformat(str(v))
    except ValueError:
        return None
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).timestamp()


def outcome(pack: dict[str, Any], duplicate_of: str = "", real: bool = False) -> str:
    """*real*: a person said the finding is real, so closing it does not make it wrong."""
    status = str(pack.get("status") or "open")
    if status == "resolved":
        ev = (pack.get("verification") or {}).get("evidence") or {}
        return "confirmed" if ev.get("kind") == "repro" and not ev.get("waiver") else "fixed"
    if status == "wontfix":
        return "no_verdict" if duplicate_of or real else "wrong"
    return "no_verdict" if status == "obsolete" else "undecided"


def read_packs(output_dir: str | Path, units: dict[str, Unit]) -> list[Pack]:
    """The packs whose finding came from the review of one of *units*."""
    from auditor import pack_feedback, work
    from auditor.agent_pack import load_pack

    if not units:
        return []
    out = Path(output_dir)
    since = min(u.reviewed_at for u in units.values() if u.reviewed_at is not None) if any(
        u.reviewed_at is not None for u in units.values()) else math.inf
    packs = []
    for e in work._index_entries(out):
        if (_ts(e.get("detected_at")) or 0) < since:
            continue
        doc = load_pack(out, str(e.get("id"))) or {}
        prov = doc.get("provenance") or {}
        key = str((prov.get("found_by") or {}).get("key") or "")
        if key not in units:
            continue
        said = pack_feedback.for_pack(out, str(e["id"]))
        got = outcome(doc, str(e.get("duplicate_of") or ""), pack_feedback.said_real(said))
        # a finding reported again adds an entry without a status, which decides nothing
        last: dict[str, Any] = next((h for h in reversed(doc.get("status_history") or []) if h.get("status")), {})
        packs.append(Pack(
            str(e["id"]), key, str(e.get("severity") or "").upper(), got,
            _ts(prov.get("first_detected_at") or prov.get("detected_at")) or since,
            _ts(doc.get("status_updated_at")) if got != "undecided" else None,
            str(last.get("agent") or "") if got != "undecided" else "",
            got == "wrong" and any(r.get("category") == "false_positive" for r in said)))
    return packs


def read_costs(units: Iterable[Unit], start: float, end: float) -> dict[str, float]:
    """Sets each unit's ``usd``: every charge whose ledger key (``...:<review key>``) names it, failed calls included.
    Returns the lane's whole spend in [start, end) by what it went on; only ``own`` is in the models' numbers."""
    from auditor.spend_ledger import get_ledger

    units = list(units)  # read twice below: a generator would leave ``again`` empty
    by_key = {k: u for u in units for k in u.keys}
    again = {k for u in units for k in u.again}
    spend = dict.fromkeys(("own", "taken_on", "closed_repos", "reviewed_again", "not_matched"), 0.0)
    for request, cost in get_ledger().lane_costs(LANE, start, end):
        key = (request or "").rsplit(":", 1)[-1]
        u = by_key.get(key)
        if u is None:
            spend["reviewed_again" if key in again else "not_matched"] += cost
            continue
        u.usd = (u.usd or 0.0) + cost
        spend["closed_repos" if not u.opted_in else "own" if u.own else "taken_on"] += cost
    return spend


# ── statistics: one estimate per model, over the groups being compared ───────

Estimate = tuple[float, float, float]  # value, low, high
Item = tuple[tuple[Any, ...], bool]  # the group it is in, and whether it counts


@lru_cache(maxsize=65536)
def _exact(k: int, n: int, conf: float) -> tuple[float, float]:
    return binomial.interval(k, n, conf)


def standardised(items: Sequence[Item], weights: dict[tuple[Any, ...], float], conf: float) -> Estimate:
    """The share of *items* that count, each group weighted by *weights* (which must name only groups *items* has).

    With one group this is the exact binomial interval. With several, each bound is the weighted sum of that
    group's exact endpoint, not a root-sum-square of the deviations from the share. The standardised share lies
    in the combined interval whenever every group's true share lies in its own, so the level of those intervals
    is kept without assuming the groups' errors are symmetric or cancel."""
    n, k = Counter(g for g, _ in items), Counter(g for g, hit in items if hit)
    missing = [g for g in weights if g not in n]
    if missing:
        raise ValueError(f"every key in weights must appear in items, missing: {missing}")
    total = sum(weights.values())
    if not total > 0:
        raise ValueError(f"weights must sum to greater than zero, got {total}")
    p = lo = hi = 0.0
    for g, w in weights.items():
        share, (a, b) = k[g] / n[g], _exact(k[g], n[g], conf)
        w /= total
        p += w * share
        lo += w * a
        hi += w * b
    return p, max(0.0, lo), min(1.0, hi)


def ratio_bounds(a: Estimate, b: Estimate) -> tuple[float, float] | None:
    """The interval on a / b, or None when a bound of either is zero."""
    if min(*a, *b) <= 0:
        return None
    log = math.log
    lo, hi = cost_efficiency.diff_bounds((log(a[0]), log(a[1]), log(a[2])), (log(b[0]), log(b[1]), log(b[2])))
    return math.exp(lo), math.exp(hi)


def per_unit(counts: Sequence[int]) -> tuple[float, list[float]] | None:
    """The mean of a count per unit with a 95% interval: the wider of the normal one and the exact one on the share of
    units with any, so neither a handful of hits nor several on one unit makes it too narrow."""
    if not counts:
        return None
    hits = sum(c > 0 for c in counts)
    lo, hi = _exact(hits, len(counts), CONF)
    mean, normal = cost_efficiency.mean_interval([float(c) for c in counts])
    each = sum(counts) / hits if hits else 1.0
    normal = normal or [mean, mean]
    return mean, [min(lo * each, normal[0]), max(hi * each, normal[1])]


# ── is a model's work like the others'? ──────────────────────────────────────

def _factors(units: Sequence[Unit]) -> dict[str, Callable[[Unit], Any]]:
    """What a unit is grouped by, per factor. The cuts come from all the reviewed units."""
    chars = sorted(u.chars or 0 for u in units)
    small, large = chars[len(chars) // 3], chars[2 * len(chars) // 3]
    repos = {r for r, n in Counter(u.repo for u in units).items() if n >= MIN_REPO_SHARE * len(units)}

    return {"risk": lambda u: bool(u.risky),
            "size": lambda u: ((u.chars or 0) >= small) + ((u.chars or 0) >= large),
            "night": lambda u: u.night,  # not the hour: within a night that only says when each model's batch came back
            "repo": lambda u: u.repo if u.repo in repos else "other"}


def balance(mine: Sequence[Unit], everyone: Sequence[Unit], factors: dict[str, Callable[[Unit], Any]]) -> dict[str, Any]:
    """Per factor, the group whose share in *mine* is furthest from its share in *everyone*, as a standardised
    difference; ``off`` when that is over :data:`IMBALANCE` and further than chance explains (1%, over the factor's
    groups). Nothing to compare (either side empty) is no difference."""
    out: dict[str, Any] = {}
    if not mine or not everyone:
        return {name: {"difference": 0.0, "group": "", "off": False} for name in factors}
    for name, group in factors.items():
        a, b = Counter(map(group, mine)), Counter(map(group, everyone))
        z = statistics.NormalDist().inv_cdf(1 - 0.005 / len(b))
        worst: tuple[float, bool, str] = (0.0, False, "")
        for g, n in b.items():
            p, q = a[g] / len(mine), n / len(everyone)
            sd = math.sqrt(q * (1 - q))
            if not sd:
                continue
            smd = (p - q) / sd
            off = abs(smd) > IMBALANCE and abs(smd) * math.sqrt(len(mine)) > z
            if (off, abs(smd)) > (worst[1], abs(worst[0])):
                worst = smd, off, str(g)
        out[name] = {"difference": round(worst[0], 3), "group": worst[2], "off": worst[1]}
    return out


# ── per model ────────────────────────────────────────────────────────────────

def _r(v: float | None, digits: int = 4) -> float | None:
    return None if v is None or not math.isfinite(v) else round(v, digits)


def _share(k: int, n: int) -> dict[str, Any]:
    return {"k": k, "n": n, "share": round(k / n, 4) if n else None,
            "interval": cost_efficiency.share_interval(k, n, CONF)}


def _per(usd: float | None, n: int, rate: tuple[float, list[float]] | None) -> dict[str, Any]:
    """Dollars per event, from the dollars per unit (held fixed) and the events per unit."""
    if usd is None or rate is None or not rate[0]:
        return {"usd": None, "interval": None}
    lo, hi = rate[1]
    return {"usd": _r(usd / n / rate[0]), "interval": [_r(usd / n / hi), _r(usd / n / lo) if lo > 0 else None]}


def _same_model(agent: str, model: str) -> bool:
    """Whether *agent* (``<tool>:<model>``) runs *model*: ids spell a version with a dot or a dash."""
    return agent.partition(":")[2].replace(".", "-") == model.replace(".", "-")


def _verdicts(packs: Sequence[Pack]) -> dict[str, int]:
    c = Counter(p.outcome for p in packs)
    return {o: c[o] for o in JUDGED}


def _decided_fast(packs: Sequence[Pack], now: float) -> tuple[int, int]:
    old = [p for p in packs if now - p.found_at >= SPEED_DAYS * 86400]
    return sum(p.decided_at is not None and p.decided_at - p.found_at <= SPEED_DAYS * 86400 for p in old), len(old)


def handed_over(model: str, units: Iterable[Unit]) -> dict[str, str]:
    """The units first dealt to *model* that ended with another, and why. One whose taker was out too went back to its own
    model: that one waits, and is not handed over."""
    mine = [u for u in units if u.opted_in and u.first == model]
    why = {u.unit: u.reason for u in mine if not u.own}
    return {u.unit: why[u.unit] for u in mine if u.own and u.state == "delegated" and u.unit in why}


def arm(model: str, share_pct: float, units: Sequence[Unit], packs: Sequence[Pack], taken_packs: Sequence[Pack],
        usd: float | None, now: float, checked: dict[str, Any]) -> dict[str, Any]:
    """*units*: every unit of the mix. *packs* are those of the model's own units, *taken_packs* of units it took on."""
    over = handed_over(model, units)
    open_ = [u for u in units if u.opted_in and u.own and u.model == model and u.unit not in over]
    taken = [u for u in units if u.opted_in and not u.own and u.model == model and u.state not in ("delegated", "unknown")]
    done = [u for u in open_ if u.reviewed_at is not None]
    waited = [n for u in open_ for n in u.nights if n[1] == "deferred"]
    n = len(done)
    severities = Counter(f.severity.upper() for u in done for f in u.findings)
    confirmed = Counter(p.unit for p in packs if p.outcome == "confirmed")
    found_rate, confirmed_rate = per_unit([len(u.findings) for u in done]), per_unit([confirmed[u.key] for u in done])
    outcomes = Counter(p.outcome for p in packs)
    judged = [p for p in packs if p.outcome in JUDGED]
    waits = [(p.decided_at - p.found_at) / 86400 for p in packs if p.decided_at is not None]
    own = [p for p in judged if _same_model(p.decider, model)]

    def per_100(rate: tuple[float, list[float]] | None) -> dict[str, Any]:
        return {"n": n, "rate": _r(rate[0] * 100, 2) if rate else None,
                "interval": [round(x * 100, 2) for x in rate[1]] if rate else None}

    return {
        "model": model, "share_pct": share_pct,
        "units": {"dealt": len(open_) + len(over), "reviewed": n,
                  "closed_left_out": sum(u.model == model and not u.opted_in for u in units),
                  "nights": len({u.night for u in done}),
                  "reviewed_share": _share(n, len(open_) + len(over)),
                  "not_reviewed": dict(Counter(u.state for u in open_ if u.reviewed_at is None).most_common()),
                  "deferred_ever": len({u.key for u in open_ if any(s == "deferred" for _, s, _ in u.nights)}),
                  "asked_again": sum(any("asked again" in why for *_, why in u.nights) for u in open_),
                  "nights_deferred": len(waited), "why": dict(Counter(w for *_, w in waited).most_common())},
        "delegated": {"handed_over": len(over), "why": dict(Counter(over.values()).most_common()),
                      "taken_on": len(taken), "taken_reviewed": sum(u.reviewed_at is not None for u in taken),
                      "taken_new_packs": len(taken_packs),
                      "taken_confirmed": sum(p.outcome == "confirmed" for p in taken_packs)},
        "findings": {"total": sum(severities.values()), "by_severity": {s: severities[s] for s in SEVERITIES},
                     "per_100_units": per_100(found_rate)},
        "packs": {"new": len(packs), **{o: outcomes[o] for o in (*JUDGED, "no_verdict", "undecided")},
                  "false_positive": sum(p.false_positive for p in packs),
                  "confirmed_medium_up": sum(p.outcome == "confirmed" and p.severity in SEVERITIES[:3] for p in packs),
                  "decided_share": _share(len(packs) - outcomes["undecided"], len(packs)),
                  "confirmed_share": _share(outcomes["confirmed"], len(judged)),
                  "wrong_share": _share(outcomes["wrong"], len(judged)),
                  "confirmed_per_100_units": per_100(confirmed_rate)},
        "cost": {"usd": _r(usd), "per_unit": _r(usd / n) if usd is not None and n else None,
                 "per_finding": _per(usd, n, found_rate), "per_confirmed": _per(usd, n, confirmed_rate)},
        "speed": {"days": SPEED_DAYS, "decided_in_time": _share(*_decided_fast(packs, now)),
                  "median_days": _r(statistics.median(waits), 1) if waits else None},
        "judged_by": dict(Counter(p.decider or "not recorded" for p in judged).most_common()),
        "own": _verdicts(own), "others": _verdicts([p for p in judged if p not in own]),
        "balance": checked,
    }


# ── per pair ─────────────────────────────────────────────────────────────────

@dataclass
class Side:
    row: dict[str, Any]
    units: list[Unit]  # its own, reviewed
    packs: list[Pack]  # theirs
    nights: Counter[date] = field(default_factory=Counter)  # the units first dealt to it, by night
    fast: tuple[int, int] = (0, 0)  # of its packs old enough, those decided in time
    failed: list[Unit] = field(default_factory=list)  # its own, charged for and not reviewed

    def only(self, keep: Callable[[Unit], bool], now: float) -> Side:
        units = [u for u in self.units if keep(u)]
        keys = {u.key for u in units}
        packs = [p for p in self.packs if p.unit in keys]
        return Side(self.row, units, packs, Counter(self.nights), _decided_fast(packs, now), [u for u in self.failed if keep(u)])

    def over(self, nights: set[date], now: float) -> Side:
        side = self.only(lambda u: u.night in nights, now)
        side.nights = Counter({n: self.nights[n] for n in nights})
        return side

    @property
    def dealt(self) -> int:
        return sum(self.nights.values())


def _items(side: Side, measure: str, group: Callable[[Unit], tuple[Any, ...]]) -> list[Item]:
    if measure == "wrong_share":
        by_key = {u.key: u for u in side.units}
        return [(group(by_key[p.unit]), p.outcome == "wrong") for p in side.packs if p.outcome in JUDGED]
    hit = {p.unit for p in side.packs if p.outcome == "confirmed"}
    return [(group(u), u.key in hit) for u in side.units]


def _cost(side: Side, weights: dict[tuple[Any, ...], float], group: Callable[[Unit], tuple[Any, ...]]) -> float:
    """Dollars per reviewed unit, each group weighted as its hits are. What failed units of the group cost is in it."""
    n = Counter(map(group, side.units))
    usd: dict[tuple[Any, ...], float] = defaultdict(float)
    for u in (*side.units, *side.failed):
        usd[group(u)] += u.usd or 0.0
    return sum(w * usd[g] / n[g] for g, w in weights.items()) / sum(weights.values())


def _held(shared: tuple[Side, Side], compared: tuple[Side, Side], missing: list[str]) -> str:
    """Why no measure of this pair can be judged, or "". *shared* is all of both models' units on the shared nights,
    *compared* those of the groups both reviewed."""
    if missing:
        return f"the review cache doesn't record {', '.join(missing)}"
    for s, c in zip(shared, compared, strict=True):
        name, n = s.row["model"], len(s.units)
        if n < MIN_REVIEWED_SHARE * s.dealt:
            return f"{name} reviewed only {n} of its {s.dealt} units; the rest still wait or went to other models"
        if len(c.units) < MIN_UNITS:
            return f"{name} has {len(c.units)} reviewed units to compare, under {MIN_UNITS}"
    fast = [s.fast for s in compared]
    if min(n for _, n in fast) < MIN_PER_ARM:
        return (f"under {MIN_PER_ARM} packs of one model are {SPEED_DAYS} days old, so nobody can tell whether both models' "
                "packs are decided equally fast")
    lo, hi = cost_efficiency.diff_bounds(*((k / n, *_exact(k, n, CONF)) for k, n in fast))
    if lo > 0 or hi < 0:
        return (f"their packs are not decided equally fast ({fast[0][0] / fast[0][1]:.0%} and "
                f"{fast[1][0] / fast[1][1]:.0%} within "
                f"{SPEED_DAYS} days), so what is confirmed so far doesn't compare")
    return ""


def pair(a: Side, b: Side, *, pairs: int, factors: dict[str, Callable[[Unit], Any]], missing: list[str],
         now: float) -> dict[str, Any]:
    """*a* against *b* on each of :data:`MEASURES`, over the nights both reviewed units of their own. ``better`` means
    *a* is."""
    mine, theirs = {u.night for u in a.units}, {u.night for u in b.units}
    shared = mine & theirs
    a, b = a.over(shared, now), b.over(shared, now)
    off = [f for f in factors if any(s.row["balance"].get(f, {}).get("off") for s in (a, b))
           or f == "risk" and any(len(s.units) < s.dealt for s in (a, b))]
    strict = 1 - ALPHA / 2 / pairs

    def group(u: Unit) -> tuple[Any, ...]:
        return tuple(factors[f](u) for f in off)

    common = set(map(group, a.units)) & set(map(group, b.units))
    whole = a, b
    a, b = (s.only(lambda u: group(u) in common, now) for s in whole)
    held = _held(whole, (a, b), missing)
    out: dict[str, Any] = {"a": a.row["model"], "b": b.row["model"], "adjusted_for": off,
                           "nights": {"a": len(mine), "b": len(theirs), "shared": len(shared)}, "measures": {}}
    for measure in MEASURES:
        source = "confirmed_units" if measure == "usd_per_confirmed" else measure
        x, y = _items(a, source, group), _items(b, source, group)
        both = {g for g, _ in x} & {g for g, _ in y}
        weights = {g: float(n) for g, n in Counter(g for g, _ in (*x, *y)).items() if g in both}
        x, y = [i for i in x if i[0] in both], [i for i in y if i[0] in both]
        m: dict[str, Any] = {"state": "not_enough_data", "a": None, "b": None, "n_a": len(x), "n_b": len(y), "gap": None,
                             "interval": None, "detectable": None, "covers": None, "why": ""}
        out["measures"][measure] = m
        if not x or not y:
            m["why"] = held or "nothing to compare yet"
            continue
        m["covers"] = round((len(x) + len(y)) / sum(len(_items(s, source, group)) for s in whole), 4)
        bounds: list[tuple[float, float] | None] = []
        for conf in (CONF, strict):
            ea, eb = standardised(x, weights, conf), standardised(y, weights, conf)
            if measure == "usd_per_confirmed":
                ua, ub = _cost(a, weights, group), _cost(b, weights, group)
                if not ua or not ub:
                    bounds.append(None)
                    continue
                r = ratio_bounds(eb, ea)  # dollars per hit is the inverse of hits per dollar
                bounds.append(None if r is None else (ua / ub * r[0], ua / ub * r[1]))
                if ea[0] and eb[0]:
                    m.update(a=_r(ua / ea[0]), b=_r(ub / eb[0]), gap=_r(ua / ub * eb[0] / ea[0]))
            else:
                bounds.append(cost_efficiency.diff_bounds(ea, eb))
                m.update(a=_r(ea[0]), b=_r(eb[0]), gap=_r(ea[0] - eb[0]))
        if bounds[0]:
            m["interval"] = [_r(v) for v in bounds[0]]
        if measure != "usd_per_confirmed":
            m["detectable"] = detectable_gap(len(x), len(y), sum(h for _, h in (*x, *y)) / (len(x) + len(y)),
                                             alpha=ALPHA / pairs)
        if held:
            m["why"] = held
        elif measure == "wrong_share" and min(len(x), len(y)) < MIN_PER_ARM:
            m["why"] = f"under {MIN_PER_ARM} judged findings on one side"
        elif bounds[1] is None:
            m["why"] = "no cost, or too few confirmed findings, on one side"
        else:
            zero = 1.0 if measure == "usd_per_confirmed" else 0.0
            lo, hi = bounds[1]
            if lo <= zero <= hi:
                m["why"] = "the interval over all pairs includes no difference"
            else:
                more = lo > zero
                m["state"] = "better" if more == (measure == "confirmed_units") else "worse"
    out["verdict"] = out["measures"]["confirmed_units"]["state"]
    return out


# ── the report ───────────────────────────────────────────────────────────────

def _hunt(output_dir: Path, models: Sequence[str], mix: str) -> dict[str, Any]:
    from conductor.weekly_hunt import _turns

    turns = _turns(output_dir, mix)
    return {"tasks": {m: turns.get(m, 0) for m in models},
            "text": "The weekly hunt deals about six tasks a week, which is not enough data to compare models."}


def _day(at: float | None) -> str | None:
    return None if at is None or not math.isfinite(at) else datetime.fromtimestamp(at, UTC).isoformat(timespec="seconds")


def build(output_dir: str | Path, *, mix: str = "finders", start: date | None = None, end: date | None = None,
          now: datetime | None = None, cache_path: str | Path | None = None) -> dict[str, Any]:
    """The report on units *mix* first dealt from *start* to *end* (UTC days, both included; default: every night there
    is). Reviews count up to *end*, what became of their findings up to *now*. KeyError on an unknown mix."""
    from auditor.llm_cache import DEFAULT_PATH
    from auditor.model_registry import REGISTRY

    arms = REGISTRY.mixes[mix].arms
    now = now or datetime.now(UTC)
    since = datetime.combine(start, time(), UTC).timestamp() if start else None
    until = datetime.combine(end + timedelta(days=1), time(), UTC).timestamp() if end else now.timestamp() + 1
    cache = os.getenv("AI_AUDIT_LLM_CACHE_PATH", DEFAULT_PATH) if cache_path is None else cache_path
    units, missing = read_units(cache, mix, since, until)
    read = {u.key: u for u in units if u.opted_in and u.reviewed_at is not None}
    done = [u for u in read.values() if u.own]
    _parse_replies(done)
    packs = read_packs(output_dir, read)
    if done and any(u.findings for u in done) and not packs:
        missing = [*missing, "found_by.key (or no finding became a pack)"]
    began = min((u.dealt_at for u in units), default=None)  # before the night's calls; its deal_nights come after them
    spend = read_costs(units, until if began is None else began, until)
    factors = _factors(done) if done else {}
    sides = []
    for a in arms:
        mine = [u for u in done if u.model == a.model]
        theirs = [p for p in packs if read[p.unit].model == a.model]
        own = [p for p in theirs if read[p.unit].own]
        charged = [u for u in units if u.opted_in and u.own and u.model == a.model and u.usd is not None]
        row = arm(a.model, a.share_pct, units, own, [p for p in theirs if not read[p.unit].own],
                  sum(u.usd or 0.0 for u in charged) if charged else None,
                  now.timestamp(), balance(mine, done, factors) if mine else {})
        first: dict[str, date] = {}
        for u in units:  # a unit handed over on a later night still belongs to the night it was dealt
            if u.opted_in and u.first == a.model:
                first[u.unit] = min(u.night, first.get(u.unit, u.night))
        sides.append(Side(row, mine, own, Counter(first.values()), failed=[u for u in charged if u.reviewed_at is None]))
    n = len(sides) * (len(sides) - 1) // 2
    pairs = [pair(sides[i], sides[j], pairs=n, factors=factors, missing=missing, now=now.timestamp())
             for i in range(len(sides)) for j in range(i + 1, len(sides))]
    return {"generated_at": now.isoformat(timespec="seconds"), "mix": mix, "from": _day(began),
            "to": _day(min(until - 1, now.timestamp())), "missing": missing,
            "arms": [s.row for s in sides], "spend": {k: round(v, 4) for k, v in spend.items()}, "pairs": pairs, "measures": MEASURES, "hunt": _hunt(Path(output_dir), [
                a.model for a in arms], mix), "limits": list(LIMITS)}


def refresh(output_dir: str | Path, **kw: Any) -> dict[str, Any]:
    """Build the report and store it for the API, which never builds it: it reads every reply and pack of the window."""
    from auditor.fsutil import atomic_write_text

    rep = build(output_dir, **kw)
    atomic_write_text(Path(output_dir) / REPORT_NAME, json.dumps(rep) + "\n")
    return rep


def refresh_quietly(output_dir: str | Path) -> dict[str, Any]:
    """The nightly audit's tail: a report must not fail the night."""
    try:
        rep = refresh(output_dir)
    except Exception as exc:
        logger.warning("finder report not built", exc_info=True)
        return {"error": f"{type(exc).__name__}: {exc}"[:300]}
    return {"reviewed": {a["model"]: a["units"]["reviewed"] for a in rep["arms"]}, "missing": rep["missing"]}


def load_report(output_dir: str | Path) -> dict[str, Any] | None:
    try:
        data = json.loads((Path(output_dir) / REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ── text ─────────────────────────────────────────────────────────────────────

def _pct(s: dict[str, Any]) -> str:
    if s["share"] is None:
        return "- (n=0)"
    lo, hi = s["interval"]
    return f"{s['share']:.0%} [{lo:.0%} to {hi:.0%}] (n={s['n']})"


def _rate(s: dict[str, Any]) -> str:
    return "-" if s["rate"] is None else f"{s['rate']:g} [{s['interval'][0]:g} to {s['interval'][1]:g}] (n={s['n']})"


def _money(s: dict[str, Any]) -> str:
    if s["usd"] is None:
        return "-"
    lo, hi = s["interval"]
    return f"${s['usd']:.3f} [${lo:.3f} to " + (f"${hi:.3f}]" if hi is not None else "no upper bound]")


def render(rep: dict[str, Any]) -> str:
    lines = [f"Finder models of the {rep['mix']} mix, {rep['from'] or 'no night yet'} to {rep['to']}. Models are in the "
             "mix's order, which is not a ranking. Intervals are 95%."]
    if rep["missing"]:
        lines.append(f"Not recorded, so no verdict: {', '.join(rep['missing'])}")
    for a in rep["arms"]:
        u, f, p, c = a["units"], a["findings"], a["packs"], a["cost"]
        lines += ["", f"{a['model']} ({a['share_pct']:g}%)",
                  f"  units: {u['reviewed']} reviewed of {u['dealt']} dealt; {u['closed_left_out']} of closed repos left out",
                  "  not reviewed: " + (", ".join(f"{n} {s}" for s, n in u["not_reviewed"].items()) or "none")
                  + f"; {u['deferred_ever']} units deferred over {u['nights_deferred']} unit-nights"
                  + (f"; {u['asked_again']} asked a second time" if u["asked_again"] else "")]
        lines += [f"    {n} x {why or 'no reason recorded'}" for why, n in u["why"].items()]
        if (d := a["delegated"])["handed_over"] or d["taken_on"]:
            lines.append(f"  handed over {d['handed_over']} units ("
                         + (", ".join(f"{n} {why or 'no reason recorded'}" for why, n in d["why"].items()) or "none")
                         + f"); took on {d['taken_on']}, reviewed {d['taken_reviewed']}, {d['taken_confirmed']} of "
                         f"{d['taken_new_packs']} new packs confirmed (not in the numbers below)")
        lines += [f"  findings: {f['total']} (" + ", ".join(f"{n} {s}" for s, n in f["by_severity"].items() if n)
                  + f"); per 100 units {_rate(f['per_100_units'])}",
                  f"  new packs: {p['new']}; {p['confirmed']} confirmed, {p['fixed']} fixed but not proven, {p['wrong']} wrong "
                  f"({p['false_positive']} called a false positive), {p['no_verdict']} closed without a verdict, "
                  f"{p['undecided']} undecided",
                  f"    decided {_pct(p['decided_share'])}; of the judged, confirmed {_pct(p['confirmed_share'])}, wrong "
                  f"{_pct(p['wrong_share'])}",
                  f"    confirmed per 100 units {_rate(p['confirmed_per_100_units'])}",
                  f"  cost: {'-' if c['usd'] is None else '$%.2f' % c['usd']}; per unit "
                  f"{'-' if c['per_unit'] is None else '$%.4f' % c['per_unit']}, per finding {_money(c['per_finding'])}, per "
                  f"confirmed finding {_money(c['per_confirmed'])}",
                  f"  decided within {a['speed']['days']} days: {_pct(a['speed']['decided_in_time'])}; judged by itself: "
                  f"{sum(a['own'].values())} of {sum(a['own'].values()) + sum(a['others'].values())}"]
        if off := [f"{k} ({v['group']} {v['difference']:+.2f})" for k, v in a["balance"].items() if v["off"]]:
            lines.append(f"  its units differ from the rest in {', '.join(off)}: its pairs are compared within groups")
    s = rep["spend"]
    lines += ["", f"The lane's spend: ${s['own']:.2f} is in the numbers above. Not in them: ${s['taken_on']:.2f} for units "
              f"taken on, ${s['closed_repos']:.2f} for closed repos, ${s['reviewed_again']:.2f} for units reviewed again "
              "after a prompt or effort change",
              f"  ${s['not_matched']:.2f} not matched to a unit of this report"]
    lines += ["", "Pairs: is the first model better than the second?"]
    for pr in rep["pairs"]:
        lines.append(f"  {pr['a']} against {pr['b']}: {pr['verdict'].replace('_', ' ')}"
                     + f" ({pr['nights']['shared']} nights in common"
                     + (f"; within groups of {', '.join(pr['adjusted_for'])}" if pr["adjusted_for"] else "") + ")")
        for name, m in pr["measures"].items():
            unit = "x" if name == "usd_per_confirmed" else " points"
            scale = 1 if unit == "x" else 100
            gap = "" if m["gap"] is None else f", {'ratio' if unit == 'x' else 'gap'} {m['gap'] * scale:.3g}{unit}"
            if m["interval"]:
                gap += f" [{m['interval'][0] * scale:.3g} to {m['interval'][1] * scale:.3g}]"
            if m["detectable"] is not None:
                gap += f", could show {m['detectable'] * 100:.2g} points"
            lines.append(f"    {name}: {m['state'].replace('_', ' ')}{gap} (n={m['n_a']} and {m['n_b']})"
                         + (f": {m['why']}" if m["why"] else ""))
    lines += ["", rep["hunt"]["text"] + " Tasks dealt so far: " + ", ".join(f"{m} {n}" for m, n in rep["hunt"]["tasks"].items()),
              "", "Limits"]
    return "\n".join(lines + [f"  - {t}" for t in rep["limits"]])
