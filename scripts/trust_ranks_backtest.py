#!/usr/bin/env python3
"""Backtest the trust-rank rules (#546 task 4) on an audit output dir: what each rule would have done.

It compares two rules side by side, per risk tier:

- ``pr``: the rule on #558. The unit is a merged agent PR, counted in its highest pack's tier. A PR with an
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

    python scripts/trust_ranks_backtest.py reports --trials 400 [--json]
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

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from auditor import risk  # noqa: E402
from auditor import trust_metrics as tm  # noqa: E402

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
        reverted = bool(tm.classify_followups(pr, commits)["reverts"]) if commits is not None else False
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
    for r in data["prs"]:
        merged = datetime.fromisoformat(r["merged_at"])
        packs = r["packs"]
        for p in packs:
            if p["proven"]:
                pack_units[p["tier"]].append((merged, p["linked_undisputed"], p["lag_days"], r["reverted"]))
            if p["linked_undisputed"] and p["came_back_at"]:
                pending_at.append(datetime.fromisoformat(p["came_back_at"]))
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


def simulate(o: Observed, n: int, *, rule: str, confirm: float = 1.0, label_days: float = 3.0,
             trials: int = 400, seed: int = 546, window: str = "apart", block: str = "run") -> dict[str, Any]:
    """One tier under one rule. ``rule`` is ``pr`` (single strike, every break counts at once) or ``pack`` (a
    recurrence is pending for *label_days*, then confirmed with probability *confirm*; two confirmed failures in
    the last *n* demote). Reverts count at once under both. *window* says what "within the last *n*" means:
    ``apart``, the two failing packs merged fewer than *n* packs apart; ``latest``, both among the last *n* packs
    merged when the second is confirmed (at high volume a label's latency pushes the first out of that window).
    *block* says which pending recurrences hold promotion back: ``run``, one on a mature unit inside the run;
    ``any``, one on any unit since the last failure, immature ones too. Each trial runs a year plus 12 weeks from ``pr``."""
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
            if rng.random() < p_rev:
                events.append((t + rng.choice(lags), 1, i, "fail"))
            elif rng.random() < max(0.0, p_fail - p_rev):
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
    return sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(k + 1))


def bound(n: int, rule: str, alpha: float = 0.05) -> float:
    """The failure rate below which holding the rank puts the unit, at 1 - *alpha*: a unit at ``merge`` under
    ``pr`` has 0 failures since a run of *n*; under ``pack`` it can hold with 1 confirmed failure in its last *n*
    (only the second demotes), so the bound is the Clopper-Pearson upper bound for 1 in *n*, and it is on
    *confirmed* failures only."""
    k = 0 if rule == "pr" else 1
    lo, hi = 0.0, 1.0
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if _binom_cdf(k, n, mid) > alpha else (lo, mid)
    return hi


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
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    data = gather(a.output_dir, attribution=a.attribution, use_db=not a.no_db)
    rep = report(data, trials=a.trials, confirms=tuple(float(x) for x in a.confirm.split(",")),
                 label_days=a.label_days, block=a.block)
    if a.json:
        print(json.dumps(rep, indent=1, default=str))
    else:
        _print(rep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
