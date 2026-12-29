"""The usage document worked out one ledger row at a time: the oracle for ``auditor.usage_dashboard.usage_data``.

This is ``usage_data``, and ``provider_credit.accounts`` in it, as they were before they added up SQL's sums
(``SpendLedger.usage_buckets``, ``cost_by_model_after``), kept as they stood so ``test_usage_grouping`` can hold the
grouped version to them. It is slow on a real ledger and simple to check: every row is one call, dated by its own
timestamp. The parts that never read single rows (spend by provider, the status line, a run-out date) are the real
ones. When a figure on the page changes on purpose, change it here too.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Any

from auditor import limits
from auditor.provider_credit import ALWAYS, BURN_DAYS, account_of, next_reset, run_out
from auditor.provider_spend import provider_spend
from auditor.providers import (
    PROVIDERS,
    free_tier,
    key_set,
    key_source,
    key_var,
    provider_of,
)
from auditor.spend_ledger import (
    OUTSIDE_PROVIDERS,
    SpendLedger,
    budget_month_start,
    get_ledger,
)
from auditor.usage_dashboard import ONE_OFF_PREFIX, TOP_PROCESSES, usage_status


def _money(v: float | None) -> float | None:
    return None if v is None else round(v, 4)


def _accounts(ledger: SpendLedger, now: datetime) -> list[dict[str, Any]]:
    today = now.date()
    reset = next_reset(budget_month_start(today))
    month_spent = ledger.spent_by_provider()
    pcaps = limits.provider_caps()
    burn_from = today - timedelta(days=BURN_DAYS - 1)
    burn_rows = ledger.all_rows_since(datetime(burn_from.year, burn_from.month, burn_from.day).timestamp())
    burn: dict[str, float] = {}
    for _ts, model, note, usd in burn_rows:
        if model != "manual" and not note.startswith(ONE_OFF_PREFIX):
            acc = account_of(model)
            burn[acc] = burn.get(acc, 0.0) + usd

    out = []
    for p in PROVIDERS:
        spent = month_spent["total"] if p.id == "anthropic" else month_spent.get(p.id, 0.0)
        cap = limits.usd("spend.total_usd") if p.id == "anthropic" else pcaps.get(p.id)
        reading = ledger.latest_credit(p.id)
        if p.id not in ALWAYS and not spent and (cap is None or (p.hosted and not cap)) and reading is None:
            continue
        per_day = burn.get(p.id, 0.0) / BURN_DAYS
        entry: dict[str, Any] = {
            "id": p.id, "label": p.label,
            "budget": {"cap": cap, "spent": _money(spent), "left": _money(cap - spent) if cap is not None else None},
            "burn_per_day": _money(per_day),
            "resets": reset.isoformat(),
            "credit": None, "credit_left": None, "run_out": None,
        }
        if reading is not None:
            at, usd, note = reading
            since = sum(c for _t, m, _n, c in ledger.all_rows_since(at) if account_of(m) == p.id)
            left = usd - since
            entry["credit_left"] = _money(left)
            entry["credit"] = {
                "reading": _money(usd), "note": note, "spent_since": _money(since),
                "read_at": datetime.fromtimestamp(at, UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
                "age_days": round(max(0.0, now.timestamp() - at) / 86400, 1),
            }
            entry["run_out"] = run_out(left, per_day, today, reset)
        out.append(entry)
    return out


def _recurring(row: tuple) -> bool:
    return row[2] != "manual" and not str(row[3]).startswith(ONE_OFF_PREFIX)


def usage_by_rows(range_key: str, now: datetime) -> dict[str, Any]:
    ledger = get_ledger()
    today = now.date()
    m_start = budget_month_start(today)
    m_reset = next_reset(m_start)

    if range_key == "month":
        r_start = m_start
    else:
        try:
            days = max(1, min(int(str(range_key).rstrip("d") or 14), 90))
        except ValueError:  # "week", "1.5d", a stale URL: the default window, not a 500
            days = 14
        r_start = today - timedelta(days=days - 1)
    since = min(r_start, m_start)
    since_ts = datetime(since.year, since.month, since.day).timestamp()
    all_rows = ledger.rows_since(since_ts)  # the active profile's: the range, lane and process charts
    # The month figures, burn and projection are measured against the total cap, which counts every profile's
    # spend (#986), Anthropic only; outside providers have their own caps (their panels).
    shared_rows = ledger.rows_since(since_ts, every_profile=True)

    def toward_cap(some: list[tuple]) -> list[tuple]:
        return [r for r in some if provider_of(r[2]) not in OUTSIDE_PROVIDERS]

    def this_month(some: list[tuple]) -> float:
        return sum(r[7] for r in some if datetime.fromtimestamp(r[0]).date() >= m_start)

    rows = toward_cap(shared_rows)
    month_spent = this_month(rows)
    other_profiles = max(month_spent - this_month(toward_cap(all_rows)), 0.0)
    in_range = [r for r in all_rows if datetime.fromtimestamp(r[0]).date() >= r_start]

    # Burn rate from the last 7 days (or since month start if shorter), counting only recurring
    # spend: manual entries (evals) and one-offs (note "baseline:…", e.g. a full-repo Opus sweep)
    # still count against caps but would wildly inflate the projection.
    burn_from = max(m_start, today - timedelta(days=6))
    burn_days = (today - burn_from).days + 1
    burn = sum(r[7] for r in rows if _recurring(r)
               and datetime.fromtimestamp(r[0]).date() >= burn_from) / burn_days
    one_off = sum(r[7] for r in rows if not _recurring(r)
                  and datetime.fromtimestamp(r[0]).date() >= m_start)
    days_left = max((m_reset - today).days, 0)
    caps = ledger.caps()

    days_axis = [(r_start + timedelta(days=i)).isoformat() for i in range((today - r_start).days + 1)]
    daily: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    heat: dict[str, list[float]] = {d: [0.0] * 24 for d in days_axis}
    by_lane: dict[str, float] = defaultdict(float)
    by_model: dict[str, float] = defaultdict(float)
    by_process: dict[str, dict[str, Any]] = {}
    hours: dict[tuple[str, int], dict[str, Any]] = {}
    tokens_in = tokens_out = calls = 0

    for ts, lane, model, note, tin, tout, _batch, usd in in_range:
        dt = datetime.fromtimestamp(ts)
        d = dt.date().isoformat()
        daily[d][lane] += usd
        if d in heat:
            heat[d][dt.hour] += usd
        by_lane[lane] += usd
        by_model[model] += usd
        proc_name = f"{lane} · {note}" if note else f"{lane} · (unlabelled)"
        p = by_process.setdefault(proc_name, {"name": proc_name, "lane": lane, "cost": 0.0, "calls": 0,
                                              "input_tokens": 0, "output_tokens": 0})
        p["cost"] += usd
        p["calls"] += 1
        p["input_tokens"] += tin
        p["output_tokens"] += tout
        h = hours.setdefault((d, dt.hour), {"date": d, "hour": dt.hour, "cost": 0.0, "calls": 0,
                                            "lanes": defaultdict(float)})
        h["cost"] += usd
        h["calls"] += 1
        h["lanes"][lane] += usd
        tokens_in += tin
        tokens_out += tout
        calls += 1

    lanes = sorted(set(by_lane) | {k for k in caps if k != "total"},
                   key=lambda name: -by_lane.get(name, 0.0))
    procs = sorted(by_process.values(), key=lambda p: -p["cost"])
    top_procs = procs[:TOP_PROCESSES]
    if len(procs) > TOP_PROCESSES:
        rest = procs[TOP_PROCESSES:]
        top_procs.append({"name": f"Other ({len(rest)})", "lane": "other",
                          "cost": sum(p["cost"] for p in rest), "calls": sum(p["calls"] for p in rest),
                          "input_tokens": sum(p["input_tokens"] for p in rest),
                          "output_tokens": sum(p["output_tokens"] for p in rest)})
    top_hours = sorted(hours.values(), key=lambda h: -h["cost"])[:10]
    for h in top_hours:
        h["top_lane"] = max(h["lanes"].items(), key=lambda kv: kv[1])[0]
        h["lanes"] = dict(h["lanes"])

    # Cumulative spend across the budget month, for the burn-vs-cap chart. The last
    # point is the reset itself, so its projection uses the same day count as days_left.
    cum, running = [], 0.0
    month_days = [(m_start + timedelta(days=i)) for i in range((m_reset - m_start).days + 1)]
    per_day_month: dict[date, float] = defaultdict(float)
    for r in rows:
        dd = datetime.fromtimestamp(r[0]).date()
        if dd >= m_start:
            per_day_month[dd] += r[7]
    for dd in month_days:
        if dd > today:
            cum.append({"date": dd.isoformat(), "actual": None,
                        "projected": round(running + burn * (dd - today).days, 4)})
            continue
        running += per_day_month.get(dd, 0.0)
        cum.append({"date": dd.isoformat(), "actual": round(running, 4),
                    "projected": round(running, 4) if dd == today else None})

    out = {
        # per provider account: budget left, credit left from a person's reading, run-out (auditor/provider_credit.py)
        "accounts": _accounts(ledger, now),
        # per provider and model, this budget month and last, every profile (auditor/provider_spend.py)
        "spend_by_provider": provider_spend(ledger, today=today),
        "providers": _providers(shared_rows, m_start, r_start, today, ledger.provider_caps(), caps.get("total")),
        "generated_at": now.isoformat(timespec="seconds"),
        "range": range_key,
        "range_start": r_start.isoformat(),
        "month": {
            "start": m_start.isoformat(),
            "resets": m_reset.isoformat(),
            "days_left": days_left,
            "spent": round(month_spent, 4),
            # the part of ``spent`` other audit profiles made: in no lane or process below, but in the same cap
            "other_profiles": round(other_profiles, 4),
            "cap": caps.get("total"),
            "burn_per_day": round(burn, 4),
            "one_off": round(one_off, 4),
            # Same date basis as days_left and the chart's last point (the reset):
            # today through resets, one burn-day per day left.
            "projected": round(month_spent + burn * days_left, 4),
        },
        "range_totals": {"cost": round(sum(by_lane.values()), 4), "calls": calls,
                         "input_tokens": tokens_in, "output_tokens": tokens_out},
        "lanes": [
            {"lane": name, "cost": round(by_lane.get(name, 0.0), 4),
             "month_spent": round(ledger.spent(name, profile=ledger.scope()), 4), "cap": caps.get(name)}
            for name in lanes
        ],
        "models": [{"model": k, "cost": round(v, 4)} for k, v in sorted(by_model.items(), key=lambda kv: -kv[1])],
        "days": days_axis,
        "daily": {d: {k: round(v, 4) for k, v in daily[d].items()} for d in days_axis},
        "heatmap": {d: [round(x, 4) for x in v] for d, v in heat.items()},
        "processes": [{**p, "cost": round(p["cost"], 4)} for p in top_procs],
        "top_hours": [{**h, "cost": round(h["cost"], 4)} for h in top_hours],
        "cumulative": cum,
    }
    out.update(usage_status(out))
    return out


def _providers(rows: list[tuple], m_start: date, r_start: date, today: date,
              provider_caps: dict[str, float | None] | None = None,
              total_cap: float | None = None) -> list[dict[str, Any]]:
    """One entry per cloud provider whose key is set or that has spend this budget month, in
    ``PROVIDERS`` order. A provider with neither is left out, so its panel stays hidden."""
    def blank() -> dict[str, Any]:
        return {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cost": 0.0}

    stats: dict[str, dict[str, Any]] = {}
    for ts, lane, model, _note, tin, tout, _batch, usd in rows:
        pid = provider_of(model)
        if not pid or pid in ("local", "manual"):
            continue
        d = datetime.fromtimestamp(ts).date()
        s = stats.setdefault(pid, {"month": blank(), "range": blank(), "today_calls": 0, "last_used": None,
                                   "models": defaultdict(blank), "lanes": defaultdict(float)})
        for bucket, on in (("month", d >= m_start), ("range", d >= r_start)):
            if on:
                b = s[bucket]
                b["calls"] += 1
                b["input_tokens"] += tin
                b["output_tokens"] += tout
                b["cost"] += usd
        if d >= r_start:
            m = s["models"][model]
            m["calls"] += 1
            m["input_tokens"] += tin
            m["output_tokens"] += tout
            m["cost"] += usd
            s["lanes"][lane] += usd
        s["today_calls"] += d == today
        s["last_used"] = max(s["last_used"] or 0.0, ts)
    out = []
    for p in PROVIDERS:
        s = stats.get(p.id)
        if not key_set(p.id) and not (s and s["month"]["calls"]):
            continue
        s = s or {"month": blank(), "range": blank(), "today_calls": 0, "last_used": None,
                  "models": {}, "lanes": {}}
        out.append({
            "id": p.id, "label": p.label, "key_env": key_var(p.id), "key_set": key_set(p.id),
            # "shared": the suite's key, which other services' calls bill too (auditor/providers.py: own keys)
            "key_source": key_source(p.id), "own_key_env": p.own_env,
            # Anthropic spends against the total cap; every other provider against its own.
            "cap": total_cap if p.id == "anthropic" else (provider_caps or {}).get(p.id),
            "free_tier": free_tier(p.id),
            "month": {**s["month"], "cost": round(s["month"]["cost"], 4)},
            "range": {**s["range"], "cost": round(s["range"]["cost"], 4)},
            "today_calls": s["today_calls"],
            "last_used": (datetime.fromtimestamp(s["last_used"]).isoformat(timespec="seconds")
                          if s["last_used"] else None),
            "models": sorted(({"model": k, **v, "cost": round(v["cost"], 4)} for k, v in s["models"].items()),
                             key=lambda m: (-m["cost"], -m["calls"])),
            "lanes": {k: round(v, 4) for k, v in s["lanes"].items()},
        })
    return out
