#!/usr/bin/env python3
"""Backtest the trust-rank rules (#546 task 4) on an audit output dir: what each rule would have done.

By default it runs the rule #558 ships (``--rule separated``): harm gates ``merge`` as a run, effectiveness as a
rate (``auditor/autonomy.py``). Per tier it simulates harm alone, effectiveness alone and the two together, and
replays the real history. ``--rule compare`` runs the two earlier candidates side by side instead:

- ``pr``: the first rule on #558. The unit is a merged agent PR, counted in its highest pack's tier. A PR with an
  unproven pack (lint-only, waiver or no evidence) is skipped. Breaks are a revert or a linked, undisputed
  recurrence, and the first break demotes.
- ``pack``: packs, confirmed, two strikes. The unit is a pack resolved with evidence, counted in its own tier.
  - A reverted PR breaks every pack in it.
  - A linked, undisputed recurrence stays pending until a person labels it. Pending blocks promotion and never
    demotes. Once confirmed it resets the run.
  - A second confirmed failure within the last N packs demotes.
  - Confirmation is simulated at the share of linked recurrences a hand check found real (``--confirm``).

The observed inputs are each tier's volume per week, its failure rate per unit, and the lag between a merge and
the recurrence that came back. The simulation starts a unit at ``pr`` and draws Poisson arrivals at the observed
volume. A failure resets the run whenever it shows, an immature unit's too (as ``autonomy.assess`` does), so a run
in practice needs N clean units plus a maturity window's worth of volume. It then reports:

- weeks to the first promotion (capped at a year);
- the share of the next 12 weeks spent at ``merge``;
- demotions in those 12 weeks;
- the 95% upper bound on the per-unit failure rate that holding the rank implies.

Attribution is the PRs' trailers by default, labelled as such. Use ``--attribution verified`` to count only the
PRs the server credits (``trust_metrics.attribute``). Rerun it with ``verified`` as verified history accrues.

It reads the output dir (``agent_packs/``, ``trust_prs.json`` and the ``validate_patch`` record), the repo
mirrors (git log only) and, unless ``--no-db``, the findings DB's scans, all read-only. It writes nothing and
calls no model::

    python scripts/trust_ranks_backtest.py reports --trials 400 [--rule compare] [--json]
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import random
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auditor import risk
from auditor import trust_metrics as tm

ROOT = Path(__file__).resolve().parents[1]

MATURE_DAYS = 7
EXPOSED_DAYS = 2  # a rate counts units merged this long ago: most recurrences show within a day
HOLD_WEEKS = 12
REACH_CAP_WEEKS = 52
NS = {"agreed": {"LOW": 30, "MEDIUM": 60, "HIGH": 150}, "larger": {"LOW": 50, "MEDIUM": 100, "HIGH": 200}}


# ── data ─────────────────────────────────────────────────────────────────────

def gather(out: Path, *, attribution: str = "trailer", use_db: bool = True, now: datetime | None = None,
           ) -> dict[str, Any]:
    """Each merged agent PR with its packs' tiers, evidence, reverts and recurrences. Reads only."""
    from auditor.repo_paths import mirror_paths

    now = now or datetime.now(UTC)
    packs = tm.load_packs(out)
    by_id = {p.id: p for p in packs}
    last_event: dict[str, dict[str, Any]] = {}
    for e in tm.resolution_events(packs):
        last_event[e["pack_id"]] = e
    prs = tm.load_prs_cache(out) or []
    paths = mirror_paths()
    scans: list[Any] = []
    if use_db:
        from auditor.db import db_session

        with db_session() as s:
            scans = tm.load_scans(s)
        tm.attach_code_times(scans, paths)
    since = now - timedelta(days=tm.lookback_days())
    changes = {r: tm.MirrorCommits(p).path_changes(since.isoformat()) for r, p in paths.items()
               if (p / ".git").exists()}
    landed = tm.fix_landings(packs, changes, prs, since=since)
    came_back: dict[str, dict[str, Any]] = {}
    tm.recurrence_metric(packs, scans, landed, came_back=came_back)
    verified = tm.attribute_prs(out, prs, paths) if attribution == "verified" else {}
    git_log = tm.mirror_git_log(paths)

    rows = []
    for pr in prs:
        merged = tm._parse_ts(pr.get("merged_at"))
        if merged is None:
            continue
        if attribution == "verified":
            got = verified.get(str(pr.get("url") or "")) or {}
            if got.get("attribution") != tm.VERIFIED:
                continue
            agent, pids = str(got.get("agent")), [str(x) for x in got.get("packs") or []]
        else:
            claimed = tm.claimed_agents(pr)
            agent = claimed[0] if len(claimed) == 1 else ("mixed" if claimed else "unknown")
            pids = [str(x) for x in pr.get("pack_ids") or []]
        pids = [x for x in pids if x in by_id]
        try:
            commits = git_log(pr["repo"], (merged - timedelta(days=1)).isoformat())
        except Exception as exc:  # noqa: BLE001 — a missing mirror: no revert can be seen; counted in the output
            print(f"no mirror history for {pr.get('url')}: {exc}", file=sys.stderr)
            commits = None
        fu = tm.classify_followups(pr, commits) if commits is not None else {"reverts": [], "fixes": []}
        when = {sha: tm._parse_ts(date) for sha, date, _msg in commits or []}

        def lags(shas: list[str], merged: datetime = merged, when: dict = when) -> list[float]:
            return [max(0.0, (t - merged).total_seconds() / 86400) for sha in shas if (t := when.get(sha))]

        reverted = bool(fu["reverts"])
        out_packs = []
        for x in pids:
            cb = came_back.get(x) or {}
            linked = cb.get("source") == "link" and cb.get("kind") == "regressed"
            at = tm._parse_ts(cb.get("at")) if linked else None
            out_packs.append({"id": x, "tier": risk.tier_of(by_id[x].severity), "proven": not tm._unproven(x, last_event),
                              "linked_undisputed": linked,
                              "lag_days": max(0.0, (at - merged).total_seconds() / 86400) if at else None,
                              "came_back_at": at.isoformat() if at else None})
        rows.append({"url": pr.get("url"), "agent": agent, "merged_at": merged.isoformat(), "reverted": reverted,
                     "revert_lags": lags(fu["reverts"]), "fix_lags": lags(fu.get("fixes") or []),
                     "revert_observed": commits is not None, "packs": out_packs})
    return {"now": now.isoformat(), "attribution": attribution, "scans": len(scans), "prs": rows}


@dataclass
class Observed:
    tier: str
    unit: str          # "pack" or "pr"
    per_week: float    # units per week, last 14 days
    n_exposed: int
    failures: int
    reverted: int
    rate: float        # per-unit failure rate (linked undisputed recurrence or revert), exposed units
    lags: list[float]


def observe(data: dict[str, Any]) -> dict[str, Any]:
    """Volumes, failure rates and recurrence lags per tier, for each counting rule, plus the labelling load."""
    now = datetime.fromisoformat(data["now"])
    recent = now - timedelta(days=14)
    obs: dict[str, dict[str, Observed]] = {"pack": {}, "pr": {}}
    pack_units: dict[str, list[tuple[datetime, bool, float | None, bool]]] = defaultdict(list)
    pr_units: dict[str, list[tuple[datetime, bool, float | None, bool]]] = defaultdict(list)
    pending_at: list[datetime] = []
    harm: dict[str, list[tuple[datetime, bool, bool, list[float]]]] = defaultdict(list)
    for r in data["prs"]:
        merged = datetime.fromisoformat(r["merged_at"])
        packs = r["packs"]
        for p in packs:
            if p["proven"]:
                pack_units[p["tier"]].append((merged, p["linked_undisputed"], p["lag_days"], r["reverted"]))
            if p["linked_undisputed"] and p["came_back_at"]:
                pending_at.append(datetime.fromisoformat(p["came_back_at"]))
        if packs:  # harm counts on every PR, earning or not: an unproven PR that broke something still broke it
            harm[str(risk.highest(p["tier"] for p in packs))].append(
                (merged, r["reverted"], bool(r["reverted"] or r.get("fix_lags")),
                 [*r.get("revert_lags", []), *r.get("fix_lags", [])]))
        if packs and all(p["proven"] for p in packs):
            tier = risk.highest(p["tier"] for p in packs)
            lags = [p["lag_days"] for p in packs if p["linked_undisputed"]]
            pr_units[tier].append((merged, bool(lags), min(lags) if lags else None, r["reverted"]))
    for unit, units in (("pack", pack_units), ("pr", pr_units)):
        for tier in risk.TIERS:
            us = units.get(tier, [])
            exposed = [u for u in us if now - u[0] >= timedelta(days=EXPOSED_DAYS)]
            fails = sum(1 for u in exposed if u[1] or u[3])
            obs[unit][tier] = Observed(
                tier=tier, unit=unit, per_week=sum(1 for u in us if u[0] >= recent) / 2, n_exposed=len(exposed),
                failures=fails, reverted=sum(1 for u in exposed if u[3]),
                rate=fails / len(exposed) if exposed else 0.0,
                lags=[u[2] for u in us if u[2] is not None])
    for key, col in (("harm_revert", 1), ("harm_ff", 2)):
        obs[key] = {}
        for tier in risk.TIERS:
            us = [u for u in harm.get(tier, []) if now - u[0] >= timedelta(days=EXPOSED_DAYS)]
            k = sum(1 for u in us if u[col])
            # the earning stream is the proven PRs (as under the PR rule); harm strikes it at the rate seen on all
            obs[key][tier] = Observed(tier=tier, unit="pr", per_week=obs["pr"][tier].per_week, n_exposed=len(us),
                                      failures=k, reverted=0, rate=k / len(us) if us else 0.0,
                                      lags=[x for u in us if u[col] for x in u[3]] or [1.0])
    first = min((datetime.fromisoformat(r["merged_at"]) for r in data["prs"]), default=now)
    weeks = max(1.0, (now - first).days / 7)
    load = {"pending_per_week_all_time": round(len(pending_at) / weeks, 1),
            "pending_per_week_last_14d": round(sum(1 for t in pending_at if t >= recent) / 2, 1)}
    return {"obs": obs, "labelling": load, "weeks": round(weeks, 1)}


# ── simulation ───────────────────────────────────────────────────────────────

def _arrivals(rng: random.Random, per_week: float, days: float) -> list[float]:
    out, t, rate = [], 0.0, per_week / 7
    if rate <= 0:
        return out
    while True:
        t += rng.expovariate(rate)
        if t >= days:
            return out
        out.append(t)


def _failure_draw(rng: random.Random, p_rev: float, p_fail: float) -> str:
    """``revert``, ``other`` or ``""``. A revert is drawn first. Given it didn't happen, the other failure is drawn
    with probability ``(p_fail - p_rev) / (1 - p_rev)``, so the unconditional failure rate stays ``p_fail``."""
    if rng.random() < p_rev:
        return "revert"
    cond = (max(0.0, p_fail - p_rev) / (1.0 - p_rev)) if p_rev < 1.0 else 0.0
    if rng.random() < cond:
        return "other"
    return ""


def simulate(o: Observed, n: int, *, rule: str, confirm: float = 1.0, label_days: float = 3.0,
             trials: int = 400, seed: int = 546, window: str = "apart", block: str = "run") -> dict[str, Any]:
    """One tier under one rule. ``rule`` is ``pr`` (single strike, every break counts at once) or ``pack`` (a
    recurrence is pending for *label_days*, then confirmed with probability *confirm*; two confirmed failures in
    the last *n* demote). Reverts count at once under both. *window* says what "within the last *n*" means:
    ``apart``, the two failing packs merged fewer than *n* packs apart; ``latest``, both among the last *n* packs
    merged when the second is confirmed (at high volume a label's latency pushes the first out of that window).
    *block* says which pending recurrences hold promotion back: ``run``, one on a mature unit inside the run;
    ``any``, one on any unit since the last failure, immature ones too. Each trial runs a year plus 12 weeks from ``pr``.

    *n* must be at least 1: a run of no units is no evidence, and ``run >= 0`` holds from day one."""
    if n < 1:
        raise ValueError(f"n must be at least 1 (a run of evidence); got n={n}: with no runs nothing is earned")
    rng = random.Random(f"{seed}:{o.unit}:{o.tier}:{n}:{rule}:{confirm}")
    horizon = (REACH_CAP_WEEKS + HOLD_WEEKS) * 7
    lags = o.lags or [0.0]
    p_fail = o.rate
    p_rev = o.reverted / o.n_exposed if o.n_exposed else 0.0
    reach, held, demotions = [], [], []
    for _ in range(trials):
        merge_t = _arrivals(rng, o.per_week, horizon)
        events: list[tuple[float, int, int, str]] = []  # (time, order, unit index, "pend" | "fail" | "clear")
        for i, t in enumerate(merge_t):
            kind = _failure_draw(rng, p_rev, p_fail)
            if kind == "revert":
                events.append((t + rng.choice(lags), 1, i, "fail"))
            elif kind == "other":
                seen = t + rng.choice(lags)
                if rule == "pr":
                    events.append((seen, 1, i, "fail"))
                else:
                    events.append((seen, 0, i, "pend"))
                    events.append((seen + label_days, 1, i, "fail" if rng.random() < confirm else "clear"))
        events.sort()
        ev = 0
        fails: list[int] = []   # sorted indices of confirmed failures
        pending: set[int] = set()
        rank_merge, first, days_at, dem = False, None, 0, 0
        for day in range(1, int(horizon) + 1):
            new_fail, new_ids = False, []
            while ev < len(events) and events[ev][0] <= day:
                _t, _o, i, kind = events[ev]
                ev += 1
                if kind == "pend":
                    pending.add(i)
                elif kind == "clear":
                    pending.discard(i)
                else:
                    pending.discard(i)
                    bisect.insort(fails, i)
                    new_fail = True
                    new_ids.append(i)
            merged = bisect.bisect_right(merge_t, day)
            mature = bisect.bisect_right(merge_t, day - MATURE_DAYS)
            last_fail = fails[-1] if fails else -1
            if rank_merge and new_fail:
                if window == "latest":
                    strikes = len(fails) - bisect.bisect_left(fails, merged - n)
                else:
                    strikes = max((sum(1 for j in fails if abs(j - i) < n) for i in new_ids), default=0)
                if rule == "pr" or strikes >= 2:
                    rank_merge, dem = False, dem + (first is not None and day > first)
            if not rank_merge:
                run = mature - (last_fail + 1)
                blocked = any(last_fail < i < (mature if block == "run" else merged) for i in pending)
                if run >= n and not blocked:
                    rank_merge = True
                    if first is None:
                        first = day
            if first is not None and day > first and day <= first + HOLD_WEEKS * 7:
                days_at += rank_merge
            if first is not None and day > first + HOLD_WEEKS * 7:
                break
            if first is None and day > REACH_CAP_WEEKS * 7:
                break
        if first is None:
            reach.append(None)
        else:
            reach.append(first / 7)
            held.append(days_at / (HOLD_WEEKS * 7))
            demotions.append(dem)
    got = [r for r in reach if r is not None]
    return {"reached": len(got) / trials,
            "weeks_to_rank_median": round(sorted(got)[len(got) // 2], 1) if got else None,
            "held_share": round(sum(held) / len(held), 2) if held else None,
            "demotions_per_12w": round(sum(demotions) / len(demotions), 2) if demotions else None,
            "bound": round(bound(n, rule), 4)}


def _binom_cdf(k: int, n: int, p: float) -> float:
    """P(X <= k) for X ~ Binomial(n, p).

    Each term is ``exp(lgamma(n+1) - lgamma(i+1) - lgamma(n-i+1) + i*log(p) + (n-i)*log1p(-p))``.
    ``math.comb(n, i)`` times a float overflows once the coefficient exceeds ~1.8e308 (n ≈ 1030 near i ≈ n/2),
    and ``p**i`` can underflow to 0 while the coefficient is still huge. p in {0, 1} is handled apart from the logs.
    """
    if k < 0:
        return 0.0
    if k >= n:
        return 1.0
    if p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 0.0
    log_p = math.log(p)
    log_q = math.log1p(-p)
    log_n = math.lgamma(n + 1)
    return sum(math.exp(log_n - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * log_p + (n - i) * log_q)
               for i in range(k + 1))


def bound(n: int, rule: str, alpha: float = 0.05) -> float:
    """The failure rate below which holding the rank puts the unit, at 1 - *alpha*: a unit at ``merge`` under
    ``pr`` has 0 failures since a run of *n*; under ``pack`` it can hold with 1 confirmed failure in its last *n*
    (only the second demotes), so the bound is the Clopper-Pearson upper bound for 1 in *n*, and it is on
    *confirmed* failures only.

    *n* < 1 is rejected: ``_binom_cdf`` is 1 for every p when n = 0, so the bisection walks ``lo`` up to 1.0 and
    this used to return the maximal bound 1.0 — a unit with no runs at all would read as "below any threshold",
    i.e. as if it had earned the rank. No evidence is not evidence of safety, so there is no bound to state."""
    if rule not in ("pr", "pack"):
        raise ValueError(f"unknown rule {rule!r}: expected 'pr' or 'pack'")
    if n < 1:
        raise ValueError(f"n must be at least 1 (a run of evidence); got n={n}: with no runs there is no "
                         f"failure-rate bound to state, it is not 1.0")
    k = 0 if rule == "pr" else 1
    lo, hi = 0.0, 1.0
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if _binom_cdf(k, n, mid) > alpha else (lo, mid)
    return hi


# ── the separated rule: harm is a run, effectiveness is a rate ───────────────
#
# Harm (the change broke something: a revert, optionally a fix-forward) is judged per PR: a clean run of n, single
# strike. Effectiveness (the fix didn't hold: a linked, undisputed recurrence) is a rolling rate over the last W
# packs in the tier against a tolerance T: promote when its one-sided 95% upper bound is below T, demote only when
# its lower bound is above T. ``raw`` uses the linked rate; ``confirmed`` multiplies it by the real share a person's
# labelled sample shows (15 a week, the last 4 weeks' labels), the sample's uncertainty carried into the bound by
# multiplying the two rates' 97.5% Clopper-Pearson bounds (Bonferroni: at least 95% jointly, so conservative).

LABELS_PER_WEEK = 15
LABEL_WEEKS = 4
_cp_cache: dict[tuple[int, int, float], tuple[float, float]] = {}


def _cp(k: int, n: int, conf: float = 0.95) -> tuple[float, float]:
    """One-sided Clopper-Pearson (lower, upper) for k of n at *conf*."""
    from auditor.binomial import interval

    if (k, n, conf) not in _cp_cache:
        _cp_cache[(k, n, conf)] = interval(k, n, conf)
    return _cp_cache[(k, n, conf)]


def _confirmed(k: int, n: int, r: int, m: int) -> tuple[float, float]:
    """One-sided (lower, upper), jointly at least 95%, on (k/n) x (r/m): each rate's 97.5% bounds multiplied. With
    no labels the share is unknown: (0, the raw upper bound)."""
    if m == 0:
        return 0.0, _cp(k, n)[1]
    (lo_k, hi_k), (lo_r, hi_r) = _cp(k, n, 0.975), _cp(r, m, 0.975)
    return lo_k * lo_r, hi_k * hi_r


def rate_verdict(k: int, n: int, w: int, t: float, *, mode: str, r: int = 0, m: int = 0) -> str:
    """``short`` (fewer than w/2 packs), ``below`` (upper bound under t: may promote), ``above`` (lower bound over
    t: demotes) or ``unclear`` (neither: holds whatever rank it has)."""
    if 2 * n < w:
        return "short"
    lo, hi = _cp(k, n) if mode == "raw" else _confirmed(k, n, r, m)
    return "below" if hi < t else "above" if lo > t else "unclear"


def simulate_separated(harm: Observed | None, eff: Observed | None, n: int, *, w: int = 300, t: float = 0.06,
                       mode: str = "raw", share: float = 0.33, trials: int = 200, seed: int = 546) -> dict[str, Any]:
    """The separated rule for one tier: *harm* (a PR stream; None leaves it out) and *eff* (a pack stream; None
    leaves it out). Start at ``pr``; ``merge`` needs a harm run of *n* and the rate ``below`` t; a harm event or the
    rate ``above`` t demotes. Same horizon and outputs as :func:`simulate`."""
    rng = random.Random(f"{seed}:sep:{harm and harm.tier}:{eff and eff.tier}:{n}:{w}:{t}:{mode}:{share}")
    horizon = (REACH_CAP_WEEKS + HOLD_WEEKS) * 7
    reach: list[float | None] = []
    held: list[float] = []
    demotions: list[int] = []
    by_harm: list[int] = []
    for _ in range(trials):
        pr_t = _arrivals(rng, harm.per_week, horizon) if harm else []
        harm_ev = sorted((t0 + rng.choice(harm.lags), i) for i, t0 in enumerate(pr_t)
                         if harm and rng.random() < harm.rate)
        pk_t = _arrivals(rng, eff.per_week, horizon) if eff else []
        rec_ev = sorted((t0 + rng.choice(eff.lags or [0.0]), i, rng.random() < share) for i, t0 in enumerate(pk_t)
                        if eff and rng.random() < eff.rate)
        he = re_ = 0
        harm_fail: list[int] = []
        seen: list[int] = []
        week_recs: list[bool] = []
        labels: list[list[bool]] = []
        rank_merge, first, days_at, dem, dem_h = False, None, 0, 0, 0
        for day in range(1, int(horizon) + 1):
            new_harm = False
            while he < len(harm_ev) and harm_ev[he][0] <= day:
                bisect.insort(harm_fail, harm_ev[he][1])
                he, new_harm = he + 1, True
            while re_ < len(rec_ev) and rec_ev[re_][0] <= day:
                bisect.insort(seen, rec_ev[re_][1])
                week_recs.append(rec_ev[re_][2])
                re_ += 1
            if day % 7 == 0:  # a person labels a random sample of the week's recurrences
                labels = [*labels[-(LABEL_WEEKS - 1):], rng.sample(week_recs, min(LABELS_PER_WEEK, len(week_recs)))]
                week_recs = []
            harm_ok = True
            if harm:
                mature = bisect.bisect_right(pr_t, day - MATURE_DAYS)
                harm_ok = mature - ((harm_fail[-1] if harm_fail else -1) + 1) >= n
            verdict = "below"
            if eff:
                hi = bisect.bisect_right(pk_t, day - EXPOSED_DAYS)
                lo = max(0, hi - w)
                k = bisect.bisect_left(seen, hi) - bisect.bisect_left(seen, lo)
                flat = [x for wk in labels for x in wk]
                verdict = rate_verdict(k, hi - lo, w, t, mode=mode, r=sum(flat), m=len(flat))
            if rank_merge and (new_harm or verdict == "above"):
                rank_merge = False
                if first is not None and day > first:
                    dem, dem_h = dem + 1, dem_h + new_harm
            elif not rank_merge and harm_ok and verdict == "below":
                rank_merge = True
                if first is None:
                    first = day
            if first is not None and first < day <= first + HOLD_WEEKS * 7:
                days_at += rank_merge
            if (first is not None and day > first + HOLD_WEEKS * 7) or (first is None and day > REACH_CAP_WEEKS * 7):
                break
        if first is None:
            reach.append(None)
        else:
            reach.append(first / 7)
            held.append(days_at / (HOLD_WEEKS * 7))
            demotions.append(dem)
            by_harm.append(dem_h)
    got = sorted(x for x in reach if x is not None)
    return {"reached": len(got) / trials,
            "weeks_to_rank_median": round(got[len(got) // 2], 1) if got else None,
            "held_share": round(sum(held) / len(held), 2) if held else None,
            "demotions_per_12w": round(sum(demotions) / len(demotions), 2) if demotions else None,
            "harm_demotions_per_12w": round(sum(by_harm) / len(by_harm), 2) if by_harm else None,
            "bound": round(bound(n, "pr"), 4) if harm else None}


def replay(data: dict[str, Any], *, w: int, t: float, mode: str, share: tuple[int, int] = (6, 22),
           agent: str | None = None) -> dict[str, list[str]]:
    """The effectiveness verdict per tier at the end of each week of real history (and now), from what was known
    then: packs merged EXPOSED_DAYS before it, recurrences seen by it. ``confirmed`` uses *share* (real, labelled),
    by default the hand-checked sample on #558."""
    now = datetime.fromisoformat(data["now"])
    rows = [r for r in data["prs"] if agent is None or r["agent"] == agent]
    first = min((datetime.fromisoformat(r["merged_at"]) for r in rows), default=now)
    ends = [first + timedelta(days=7 * i) for i in range(1, int((now - first).days / 7) + 1)]
    if not ends or ends[-1] < now:  # a history of whole weeks already ends now
        ends.append(now)
    packs = sorted(((datetime.fromisoformat(r["merged_at"]), p) for r in rows for p in r["packs"] if p["proven"]),
                   key=lambda x: x[0])
    out: dict[str, list[str]] = {}
    for tier in risk.TIERS:
        verdicts = []
        for end in ends:
            known = [p for m, p in packs if p["tier"] == tier and m <= end - timedelta(days=EXPOSED_DAYS)][-w:]
            k = sum(1 for p in known if p["came_back_at"] and datetime.fromisoformat(p["came_back_at"]) <= end)
            verdicts.append(f"{rate_verdict(k, len(known), w, t, mode=mode, r=share[0], m=share[1])}"
                            f"({k}/{len(known)})")
        out[tier] = verdicts
    return out


def harm_runs(data: dict[str, Any], agent: str, *, fix_forward: bool) -> dict[str, int]:
    """Each tier's harm run for *agent* now: mature PRs (all packs proven) since its last harm."""
    now = datetime.fromisoformat(data["now"])
    out = {}
    for tier in risk.TIERS:
        run = 0
        for r in sorted(data["prs"], key=lambda r: datetime.fromisoformat(r["merged_at"])):
            if r["agent"] != agent or not r["packs"] or risk.highest(p["tier"] for p in r["packs"]) != tier:
                continue
            if r["reverted"] or (fix_forward and r.get("fix_lags")):
                run = 0
            elif all(p["proven"] for p in r["packs"]) and \
                    now - datetime.fromisoformat(r["merged_at"]) >= timedelta(days=MATURE_DAYS):
                run += 1
        out[tier] = run
    return out


def separated(data: dict[str, Any], *, trials: int, ws: tuple[int, ...] = (300, 600),
              raw_ts: tuple[float, ...] = (0.04, 0.06, 0.08), conf_ts: tuple[float, ...] = (0.01, 0.02, 0.03),
              shares: tuple[float, ...] = (0.25, 0.33, 0.5)) -> dict[str, Any]:
    """The separated rule's grid: harm alone, effectiveness alone, the two together, and the real-history replay."""
    seen = observe(data)
    obs = seen["obs"]
    ns = NS["agreed"]
    harm_rows = [{"tier": tier, "n": ns[tier], "harm": key, "rate": round(obs[key][tier].rate, 4),
                  "k": obs[key][tier].failures, "of": obs[key][tier].n_exposed,
                  **simulate_separated(obs[key][tier], None, ns[tier], trials=trials)}
                 for key in ("harm_revert", "harm_ff") for tier in risk.TIERS]
    eff_rows = []
    for tier in risk.TIERS:
        for w in ws:
            for t in raw_ts:
                eff_rows.append({"tier": tier, "w": w, "mode": "raw", "t": t, "share": None,
                                 **simulate_separated(None, obs["pack"][tier], 0, w=w, t=t, mode="raw",
                                                      trials=trials)})
            for t in conf_ts:
                for s in shares:
                    eff_rows.append({"tier": tier, "w": w, "mode": "confirmed", "t": t, "share": s,
                                     **simulate_separated(None, obs["pack"][tier], 0, w=w, t=t, mode="confirmed",
                                                          share=s, trials=trials)})
    both = [{"tier": tier, "n": ns[tier], "rule": label,
             **simulate_separated(obs["harm_revert"][tier], obs["pack"][tier], ns[tier], w=300, t=t, mode=mode,
                                  share=0.33, trials=trials)}
            for tier in risk.TIERS
            for label, mode, t in (("harm run + raw rate (W 300, T 6%)", "raw", 0.06),
                                   ("harm run + confirmed rate (W 300, T 2%, 33% real)", "confirmed", 0.02))]
    replays = {f"{mode} W{w} T{t:.0%}": replay(data, w=w, t=t, mode=mode)
               for w in ws for mode, ts in (("raw", raw_ts), ("confirmed", conf_ts)) for t in ts}
    opus = "claude-code:claude-opus-5.5"
    load = seen["labelling"]
    return {"harm": harm_rows, "effectiveness": eff_rows, "together": both, "replay": replays,
            "harm_runs_now": {"revert": harm_runs(data, opus, fix_forward=False),
                              "revert_or_fix_forward": harm_runs(data, opus, fix_forward=True)},
            "labelling": {**load, "sampled_per_week": min(LABELS_PER_WEEK, load["pending_per_week_last_14d"])}}


def _print_separated(rep: dict[str, Any]) -> None:
    def f(x: Any, pct: bool = False) -> str:
        return "-" if x is None else f"{x:.0%}" if pct else f"{x}"

    print("\nseparated rule: HARM (single strike, PR run of N)")
    print(f"{'tier':7} {'n':>4} {'harm':12} {'rate':>12} {'reached':>8} {'weeks':>6} {'held':>5} {'dem':>5} {'bound':>6}")
    for r in rep["harm"]:
        print(f"{r['tier']:7} {r['n']:4} {r['harm']:12} {r['k']:>4}/{r['of']:<4} {r['reached']:8.0%} "
              f"{f(r['weeks_to_rank_median']):>6} {f(r['held_share']):>5} {f(r['demotions_per_12w']):>5} "
              f"{r['bound']:6.1%}")
    print("\nseparated rule: EFFECTIVENESS (rolling rate over the last W packs; promote on UB < T, demote on LB > T)")
    print(f"{'tier':7} {'W':>4} {'mode':10} {'T':>4} {'real':>5} {'reached':>8} {'weeks':>6} {'held':>5} {'dem':>5}")
    for r in rep["effectiveness"]:
        print(f"{r['tier']:7} {r['w']:4} {r['mode']:10} {r['t']:4.0%} {f(r['share'], True):>5} {r['reached']:8.0%} "
              f"{f(r['weeks_to_rank_median']):>6} {f(r['held_share']):>5} {f(r['demotions_per_12w']):>5}")
    print("\nseparated rule: both (harm on reverts)")
    for r in rep["together"]:
        print(f"{r['tier']:7} {r['n']:4} {r['rule']:52} {r['reached']:5.0%} {f(r['weeks_to_rank_median']):>6} "
              f"{f(r['held_share']):>5} {f(r['demotions_per_12w']):>5} (harm {f(r['harm_demotions_per_12w'])})")
    print("\nreal history, effectiveness verdict at each week's end (k/n in the window); confirmed uses 6/22 real")
    for name, by in rep["replay"].items():
        print(f"  {name:22} " + "  ".join(f"{t}: {' '.join(v)}" for t, v in by.items()))
    print(f"\nOpus harm runs now (mature proven PRs since the last harm): {rep['harm_runs_now']}")
    lab = rep["labelling"]
    print(f"labelling: all {lab['pending_per_week_last_14d']}/week (last 14 d) vs sampled "
          f"{lab['sampled_per_week']}/week")


# ── report ───────────────────────────────────────────────────────────────────

def report(data: dict[str, Any], *, trials: int, confirms: tuple[float, ...], label_days: float,
           block: str = "run") -> dict[str, Any]:
    seen = observe(data)
    rows = []
    for ns_name, ns in NS.items():
        for tier in risk.TIERS:
            n = ns[tier]
            o = seen["obs"]["pr"][tier]
            rows.append({"N": ns_name, "tier": tier, "n": n, "rule": "pr, signal c, single strike",
                         **simulate(o, n, rule="pr", trials=trials)})
            o = seen["obs"]["pack"][tier]
            for c in confirms:
                rows.append({"N": ns_name, "tier": tier, "n": n, "rule": f"pack, two strikes, {round(c * 100)}% real",
                             **simulate(o, n, rule="pack", confirm=c, label_days=label_days, trials=trials,
                                         block=block)})
            rows.append({"N": ns_name, "tier": tier, "n": n, "rule": "pack, 33%, last-n-at-label window",
                         **simulate(o, n, rule="pack", confirm=0.33, label_days=label_days, trials=trials,
                                    window="latest", block=block)})
    obs = {u: {t: {k: v for k, v in vars(o).items() if k != "lags"} | {"lag_days_median": (
        sorted(o.lags)[len(o.lags) // 2] if o.lags else None), "same_day": sum(1 for x in o.lags if x < 1)}
        for t, o in by.items()} for u, by in seen["obs"].items()}
    blind = sum(1 for r in data["prs"] if not r["revert_observed"])
    return {"attribution": data["attribution"], "scans": data["scans"], "weeks": seen["weeks"], "observed": obs,
            "prs": len(data["prs"]), "prs_without_mirror_history": blind,
            "labelling": seen["labelling"], "label_days": label_days, "block": block, "trials": trials, "rows": rows}


def _print(rep: dict[str, Any]) -> None:
    label = "trailer (the PRs' Agent: lines, not server-verified)" if rep["attribution"] == "trailer" else "verified"
    print(f"attribution: {label}; scans read: {rep['scans']}; {rep['prs']} PRs over {rep['weeks']} weeks "
          f"({rep['prs_without_mirror_history']} with no mirror history: reverts unseen)")
    print(f"\nobserved (rate over units merged {EXPOSED_DAYS}+ days ago; volume = last 14 days)")
    print(f"{'unit':5} {'tier':7} {'per wk':>7} {'exposed':>7} {'fail':>5} {'rate':>7} {'lag med':>8}")
    for u, by in rep["observed"].items():
        for t, o in by.items():
            lag = "-" if o["lag_days_median"] is None else f"{o['lag_days_median']:.1f}d"
            print(f"{u:5} {t:7} {o['per_week']:7.1f} {o['n_exposed']:7} {o['failures']:5} {o['rate']:7.3f} {lag:>8}")
    lab = rep["labelling"]
    print(f"\nlabelling load (linked, undisputed recurrences to review): {lab['pending_per_week_last_14d']}/week "
          f"over the last 14 days, {lab['pending_per_week_all_time']}/week over the period; label latency "
          f"assumed {rep['label_days']} days; pending blocks promotion: {rep['block']}; {rep['trials']} trials per row")
    print(f"\n{'N':7} {'tier':7} {'n':>4}  {'rule':34} {'reached':>8} {'weeks':>6} {'held':>5} {'dem/12w':>8} "
          f"{'bound':>7}")
    for r in rep["rows"]:
        wk = "-" if r["weeks_to_rank_median"] is None else f"{r['weeks_to_rank_median']}"
        held = "-" if r["held_share"] is None else f"{r['held_share']:.2f}"
        dem = "-" if r["demotions_per_12w"] is None else f"{r['demotions_per_12w']:.2f}"
        print(f"{r['N']:7} {r['tier']:7} {r['n']:4}  {r['rule']:34} {r['reached']:8.0%} {wk:>6} {held:>5} "
              f"{dem:>8} {r['bound']:7.1%}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("output_dir", type=Path, help="An audit output dir (or a copy of one)")
    ap.add_argument("--attribution", choices=("trailer", "verified"), default="trailer")
    ap.add_argument("--no-db", action="store_true", help="Skip the findings DB (scan-sourced evidence is lost)")
    ap.add_argument("--trials", type=int, default=400)
    ap.add_argument("--confirm", default="0.25,0.33,0.5", help="Shares of linked recurrences confirmed real")
    ap.add_argument("--label-days", type=float, default=3.0, help="Days from a recurrence to a person's label")
    ap.add_argument("--block", choices=("run", "any"), default="run",
                    help="Pending recurrences that hold promotion: on mature units in the run, or on any unit")
    ap.add_argument("--rule", choices=("separated", "compare"), default="separated",
                    help="separated (default): the shipped rule, harm as a run and effectiveness as a rate, with its "
                         "replay; compare: the earlier pr and pack rules side by side")
    ap.add_argument("--separated", action="store_const", const="separated", dest="rule", help=argparse.SUPPRESS)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    ignored = [f"--{k.replace('_', '-')}" for k in ("confirm", "label_days", "block")
               if getattr(a, k) != ap.get_default(k)]
    if ignored and a.rule == "separated":
        ap.error(f"{', '.join(ignored)} only applies to --rule compare")
    data = gather(a.output_dir, attribution=a.attribution, use_db=not a.no_db)
    if a.rule == "separated":
        sep = separated(data, trials=a.trials)
        if a.json:
            print(json.dumps(sep, indent=1, default=str))
        else:
            _print_separated(sep)
        return 0
    rep = report(data, trials=a.trials, confirms=tuple(float(x) for x in a.confirm.split(",")),
                 label_days=a.label_days, block=a.block)
    if a.json:
        print(json.dumps(rep, indent=1, default=str))
    else:
        _print(rep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
