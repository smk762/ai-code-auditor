"""Aggregations for the model API usage dashboard (``/ui/usage``, GET /audit/usage.json): every provider's spend per
model this budget month and last (``spend_by_provider``), budget and credit left (``accounts``), and the lane, process
and hour charts of the active profile's spend. Every figure set against the total or a provider's cap counts every
profile's spend, as the cap does.

Everything is computed from the spend ledger in local time, so "hungry periods" line up with
the timers (00:30 conductor, 00:45 batch review, hourly merge poll).

The JSON also carries a status line for pollers (``usage_status``), in the same vocabulary as
mithrandir's ``LATEST.json`` envelope: ``summary`` (one line, at most 200 chars), ``spoken``
(TTS-safe, like ``prs.json``'s) and ``severity`` (info | notice | warning | critical). Severity
uses the dashboard's thresholds: ``notice`` at 85% of a cap (projected total, or a lane spent),
``warning`` when the total is projected over its cap or a lane has hit its cap (that lane's calls
are refused) or a provider's recorded credit runs out before the month resets, ``critical`` when the total cap is
reached (every capped call is refused).

``GET /audit/usage.json`` serves :func:`usage_json`, which keeps each range's rendered answer in memory until the
ledger changes. Building one still costs a few tenths of a second, and pages poll it every few seconds from
several clients; while a merge refresh ran in the same process, one poll took 8 s. The answer is rebuilt when the
ledger's files change (any spend, reservation or credit reading written by any process), when the local day turns,
and at most :data:`MEMO_TTL_S` after it was built (the clock-derived fields, a ``limits.yaml`` edit, a new provider
key). So it is never older than the last write to the ledger, and never more than that long behind anything else.

The charts add up ``SpendLedger.usage_buckets``, not single calls: SQLite sums a month's calls into 15-minute buckets.
One entry stands for several calls, so a call count adds the entry's count, never 1.
"""
from __future__ import annotations

import json
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor.provider_credit import accounts, next_reset
from auditor.provider_spend import provider_spend
from auditor.providers import PROVIDERS, free_tier, key_set, key_source, key_var, provider_of
from auditor.spend_ledger import OUTSIDE_PROVIDERS, budget_month_start, get_ledger

TOP_PROCESSES = 12
ONE_OFF_PREFIX = "baseline:"
NEAR_CAP = 0.85  # same threshold as the dashboard's "Close to cap"
SUMMARY_MAX = 200


_next_reset = next_reset


def _recurring(row: tuple) -> bool:
    return row[2] != "manual" and not str(row[3]).startswith(ONE_OFF_PREFIX)


MEMO_TTL_S = 30.0
_memo_lock = threading.Lock()
_memo: dict[tuple[str, str, str], tuple[tuple[Any, ...], float, bytes]] = {}


def _ledger_version(path: Path) -> tuple[Any, ...]:
    """The ledger's files as they stand (SQLite in WAL mode writes the ``-wal`` file first, the db on checkpoint)."""
    out: list[tuple[int, int] | None] = []
    for p in (path, path.with_name(path.name + "-wal")):
        try:
            st = p.stat()
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


def usage_json(range_key: str = "month") -> bytes:
    """:func:`usage_data` rendered as JSON, rebuilt only when the ledger, the day or :data:`MEMO_TTL_S` says so
    (module docstring)."""
    from fastapi.responses import JSONResponse

    ledger = get_ledger()
    key = (range_key, str(ledger.path), ledger.scope())
    # stat before building: a write that lands during the build changes the version, so the next call rebuilds
    version = (_ledger_version(ledger.path), date.today())
    with _memo_lock:
        hit = _memo.get(key)
        if hit and hit[0] == version and time.monotonic() - hit[1] < MEMO_TTL_S:
            return hit[2]
        # built under the lock: pollers that miss together wait for one build instead of each running their own
        started = time.monotonic()
        body = bytes(JSONResponse(usage_data(range_key)).body)
        _memo[key] = (version, started, body)
        return body


# What each page of the web app reads of usage_data, besides generated_at, range and range_start.
SECTIONS: dict[str, tuple[str, ...]] = {
    "budget": ("month", "accounts", "lanes"),
    "burn": ("month", "cumulative"),
    "lanes": ("range_totals", "lanes", "days", "daily", "heatmap", "processes", "top_hours"),
    "models": ("range_totals", "spend_by_provider", "providers", "models"),
}


def usage_section(name: str, range_key: str = "month") -> dict[str, Any]:
    """One page's part of :func:`usage_json`, so every page and poller shares the one kept answer."""
    data = json.loads(usage_json(range_key))
    return {k: data[k] for k in ("generated_at", "range", "range_start", *SECTIONS[name])}


def usage_data(range_key: str = "month") -> dict[str, Any]:
    ledger = get_ledger()
    now = datetime.now()
    today = now.date()
    m_start = budget_month_start(today)
    m_reset = _next_reset(m_start)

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
    # The month figures, burn and projection are measured against the total cap, which counts every profile's
    # spend (#986), Anthropic only; outside providers have their own caps (their panels).
    shared_rows = ledger.usage_buckets(since_ts)
    scope = ledger.scope()
    all_rows = [r for r in shared_rows if r[10] == scope]  # the active profile's: the range, lane and process charts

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

    for ts, lane, model, note, tin, tout, _batch, usd, n, _last, _profile in in_range:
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
        p["calls"] += n
        p["input_tokens"] += tin
        p["output_tokens"] += tout
        h = hours.setdefault((d, dt.hour), {"date": d, "hour": dt.hour, "cost": 0.0, "calls": 0,
                                            "lanes": defaultdict(float)})
        h["cost"] += usd
        h["calls"] += n
        h["lanes"][lane] += usd
        tokens_in += tin
        tokens_out += tout
        calls += n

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
        "accounts": accounts(ledger, now=now),
        # per provider and model, this budget month and last, every profile (auditor/provider_spend.py)
        "spend_by_provider": provider_spend(ledger, today=today),
        "providers": providers(shared_rows, m_start, r_start, today, ledger.provider_caps(), caps.get("total")),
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


def providers(rows: list[tuple], m_start: date, r_start: date, today: date,
              provider_caps: dict[str, float | None] | None = None,
              total_cap: float | None = None) -> list[dict[str, Any]]:
    """One entry per cloud provider whose key is set or that has spend this budget month, in
    ``PROVIDERS`` order. A provider with neither is left out, so its panel stays hidden. *rows* are
    ``SpendLedger.usage_buckets``'s."""
    def blank() -> dict[str, Any]:
        return {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cost": 0.0}

    stats: dict[str, dict[str, Any]] = {}
    for ts, lane, model, _note, tin, tout, _batch, usd, n, last, _profile in rows:
        pid = provider_of(model)
        if not pid or pid in ("local", "manual"):
            continue
        d = datetime.fromtimestamp(ts).date()
        s = stats.setdefault(pid, {"month": blank(), "range": blank(), "today_calls": 0, "last_used": None,
                                   "models": defaultdict(blank), "lanes": defaultdict(float)})
        for bucket, on in (("month", d >= m_start), ("range", d >= r_start)):
            if on:
                b = s[bucket]
                b["calls"] += n
                b["input_tokens"] += tin
                b["output_tokens"] += tout
                b["cost"] += usd
        if d >= r_start:
            m = s["models"][model]
            m["calls"] += n
            m["input_tokens"] += tin
            m["output_tokens"] += tout
            m["cost"] += usd
            s["lanes"][lane] += usd
        s["today_calls"] += n if d == today else 0
        s["last_used"] = max(s["last_used"] or 0.0, last)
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


def _dollars(usd: float) -> str:
    """Spoken money: whole dollars, no symbols."""
    if 0 < usd < 1:
        return "under a dollar"
    n = round(usd)
    return f"{n} dollar{'' if n == 1 else 's'}"


def _days(n: int) -> str:
    return f"{n} day{'' if n == 1 else 's'}"


def _cap_text(cap: float) -> str:
    """A cap in dollars with no trailing zeros: 190, 12345.67, never 1.5e+06."""
    return f"{cap:.2f}".rstrip("0").rstrip(".")


def _percent(spent: float, cap: float) -> int:
    """Whole percent of *cap* spent. Below the cap it stops at 99, so 100 always means the cap is reached."""
    if cap <= 0:  # a cap of 0 refuses every call: reached at zero spend, and a negative spend (a refund) is 0, not a division
        return 100 if spent >= cap else 0
    if spent >= cap:
        return round(100 * spent / cap)
    return max(0, min(round(100 * spent / cap), 99))


def _lanes_sentence(names: list[str], one: str, many: str) -> str:
    """Spoken lane names: "The audit batch lane <one>." or "The audit and wiki lanes <many>."."""
    spoken = [n.replace("_", " ") for n in names]
    if len(spoken) == 1:
        return f"The {spoken[0]} lane {one}."
    return f"The {', '.join(spoken[:-1])} and {spoken[-1]} lanes {many}."


def _credit_text(short: list[dict[str, Any]], *, dates: bool) -> str:
    """The accounts whose credit runs out, for the summary: one phrase per date, or one for them all without *dates*."""
    if len(short) == 1 and dates:
        return f"; {short[0]['label']} credit runs out ~{short[0]['run_out']['date']}"
    by_date: dict[str, list[str]] = defaultdict(list)
    for a in short:
        by_date[f" ~{a['run_out']['date']}" if dates else ""].append(a["label"])
    return "".join(f"; credit runs out{when}: {', '.join(names)}" for when, names in by_date.items())


def usage_status(data: dict[str, Any]) -> dict[str, str]:
    """``summary``, ``spoken`` and ``severity`` for the budget month in ``usage_data``'s output."""
    m = data["month"]
    spent, cap, projected, days_left = m["spent"], m["cap"], m["projected"], m["days_left"]
    # a total cap of 0 is a cap (it refuses every call); only None means no cap
    capped = cap is not None
    # a lane at 0 is switched off on purpose (a retired lane), so it raises nothing, as on the dashboard
    capped_lanes = [ln for ln in data.get("lanes") or [] if ln.get("cap")]
    at_cap = [ln["lane"] for ln in capped_lanes if ln["month_spent"] >= ln["cap"]]
    near = [ln["lane"] for ln in capped_lanes
            if NEAR_CAP * ln["cap"] <= ln["month_spent"] < ln["cap"]]

    # a provider account whose recorded credit runs out before the budget month resets (auditor/provider_credit.py)
    short = [a for a in data.get("accounts") or [] if (a.get("run_out") or {}).get("warn")]

    if capped and spent >= cap:
        severity = "critical"
    elif (capped and projected >= cap) or at_cap or short:
        severity = "warning"
    elif (capped and projected >= NEAR_CAP * cap) or near:
        severity = "notice"
    else:
        severity = "info"

    if capped:
        head = f"Claude API spend this month: ${spent:.2f} of ${_cap_text(cap)} cap ({_percent(spent, cap)}%)"
    else:
        head = f"Claude API spend this month: ${spent:.2f} (no cap)"
    lanes = ""
    if at_cap:
        lanes = f"; at lane cap: {', '.join(at_cap)}"
    elif near:
        lanes = f"; near lane cap: {', '.join(near)}"
    head = f"{head}, projected ${projected:.2f}; resets in {_days(days_left)}"
    credit = _credit_text(short, dates=True)
    if len(head + credit) > SUMMARY_MAX:
        credit = _credit_text(short, dates=False)
    # the lane list is the open-ended part, so it comes last: what is cut is the end of it, never which credit runs out
    summary = f"{head}{credit}{lanes}"
    if len(summary) > SUMMARY_MAX:
        summary = summary[:SUMMARY_MAX - 3].rstrip() + "..."

    if capped:
        pct = _percent(spent, cap)
        parts = [f"Claude API spend this month is {_dollars(spent)} of a {round(cap)} dollar cap, {pct} percent."]
    else:
        parts = [f"Claude API spend this month is {_dollars(spent)}, with no cap."]
    if capped and spent >= cap:
        parts.append("The monthly cap is reached, so capped calls are refused.")
    elif capped and projected >= cap:
        parts.append(f"At this rate it goes over the cap, reaching {_dollars(projected)}.")
    else:
        parts.append(f"At this rate it reaches {_dollars(projected)}.")
    if at_cap:
        parts.append(_lanes_sentence(at_cap, "has hit its cap", "have hit their caps"))
    elif near:  # as in the summary: a notice has to say which lane raised it
        parts.append(_lanes_sentence(near, "is close to its cap", "are close to their caps"))
    for a in short:
        days = a["run_out"]["days"]
        parts.append(f"{a['label']} credit is spent." if days <= 0 else
                     f"{a['label']} credit runs out before the reset, in about {_days(days)}.")
    parts.append(f"The budget resets in {_days(days_left)}.")
    return {"summary": summary, "spoken": " ".join(parts), "severity": severity}
