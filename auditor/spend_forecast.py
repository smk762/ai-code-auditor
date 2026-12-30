"""Spend forecast: warn a day before a scheduled paid run that a cap it draws on won't cover it.

On 2026-12-08 the nightly batch review's pack-classification stage was refused mid-run: its ``classes`` lane had $1.50
left and the stage wanted $2.48. Nothing said so beforehand. This module compares, for each scheduled paid job, what
its next runs are expected to cost with what is left in every cap they draw on, and the watchdog's ``forecast`` check
turns each shortfall due within ``spend.warn_hours_before`` into a notice (a warning sent once per run and cap).

- **Jobs**: :data:`JOBS`, each a ``contrib/systemd/user`` unit and the ledger lanes its stages charge. Every lane the
  code charges (``action_record.LANE_TYPES``) is either a job's or in :data:`UNSCHEDULED`
  (``test_spend_forecast::test_every_ledger_lane_is_a_jobs_or_listed_unscheduled``), and a lane the live ledger
  charged in the last 30 days that is neither is a notice of its own.
- **When**: the timers snapshot (``auditor/timers.py``, ``<output_dir>/timers.json``, written each hour by the
  watchdog): a timer's next run, repeated daily or weekly by its ``OnCalendar``, and a unit started by another
  (``OnSuccess=``: the pack loop after the batch review) at its starter's runs plus the starter's median duration.
- **Expected cost**: the most the job's own runs spent in that lane, over its last :data:`HISTORY_RUNS` finished runs
  in the journal (each run's start-to-end window from the snapshot, summed from the ledger). The max, not a mean:
  a refused stage mid-run costs a night, a notice a glance, and a stage that was refused last time (as classes was)
  spent less than it needed, which a mean would believe. No finished run: "no history", never a guess. The pack
  loop never spends past each provider's night budget (``spend.pack_loop_night_usd.<provider>``), so each
  provider's share is capped there (none set: the loop doesn't run).
- **Caps**: each lane's monthly cap (this profile's spend, less live reservations), the provider account's monthly
  cap (Anthropic's is ``spend.total_usd``; every profile's spend), and a recorded credit reading. Runs due before a
  cap are walked in time order, so two runs that each fit but not together are caught at the second. Only the
  jobs' own past costs count: never the account's overall burn rate, which one large early run (the first wiki
  build) inflates for a week. A run after the budget month's reset is checked against a fresh month.
- **Before morning**: Anthropic's credit and monthly total are also checked as one figure against everything due
  before the next :data:`MORNING_HOUR` local time: the runs above, what is left of the ones under way
  (:func:`_under_way`), and the lanes no timed run sizes (:data:`UNSCHEDULED`, :data:`FREQUENT`, any no job names and
  other profiles') at the median of their last 7 days. One notice per morning, with about when it runs out
  (:func:`before_morning`). Credit is only known from a recorded reading, so no reading, or one older than
  :data:`READING_STALE_DAYS`, is a weekly notice of its own.
- **Margin**: the expected cost times ``1 + spend.warn_margin_pct / 100``.

Read-only: the ledger opens ``mode=ro``, nothing calls a model, and nothing here runs a job's ``--dry-run``.
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Any

from auditor import limits

DAY = 86400.0
HISTORY_RUNS = 7
HORIZON_DAYS = 7  # what the route and the page show; the watchdog warns within spend.warn_hours_before of it
SNAPSHOT_STALE_S = 3 * 3600  # the watchdog rewrites it hourly
MORNING_HOUR = 8  # local: when the night's runs stop starting sessions (the pack loop's --until)
READING_STALE_DAYS = 7  # the ledger runs a little under the bill, so a credit reading drifts with age


@dataclass(frozen=True, slots=True)
class Job:
    unit: str  # contrib/systemd/user/<unit>.service
    label: str
    stages: tuple[tuple[str, str], ...]  # (ledger lane, what the stage is)


JOBS: tuple[Job, ...] = (
    Job("ai-audit-batch-review", "nightly batch review",
        (("audit_batch", "the Opus review"), ("classes", "pack classification"))),
    Job("ai-audit-pack-loop", "nightly pack loop", (("pack_loop", "pack-loop sessions"),)),
    # opt-in (install_overnight_timers.sh --day-pack-loop): a host without its timer has no unit in the snapshot
    Job("ai-audit-pack-loop-day", "daytime pack loop", (("pack_loop", "pack-loop sessions"),)),
    # opt-in (install_overnight_timers.sh --cleanup-crew), hourly under spend.pr_scanner_day_usd. The crew's
    # three bots share the lane and the day cap, so one of them stands for it here: three would count it three times
    Job("ai-audit-red-ci-bot", "cleanup crew", (("pr_scanner", "the cleanup crew's sessions"),)),
    Job("ai-audit-issues-audit-bot", "issues audit", (("issues_audit", "reading the open issues"),)),  # opt-in, as the crew
    Job("ai-audit-rest", "night conductor", (("conductor", "conductor tasks"), ("hunter_loop", "tool-loop hunters"))),
    Job("ai-audit-wiki-refresh", "weekly wiki refresh", (("wiki", "wiki pages"),)),
    Job("ai-audit-hunt-weekly", "weekly Opus bughunt", (("hunter_weekly", "the bughunt"),)),
)
# Units that run many times a day: the forecast lists only their next run, so their spend by morning is a daily rate.
FREQUENT = frozenset({"ai-audit-red-ci-bot"})
# Lanes no timer spends: each with why, so a new lane is a decision, not a silent gap.
UNSCHEDULED: dict[str, str] = {
    "audit": "merge and sync audits, per merge (the hourly merge poll and the API), not a run of fixed size",
    "eval": "model and prompt evals, run by hand",
    "fixer_eval": "scripts/fixer_eval_run.py, run by hand",
    "prose_rules": "`ai-audit prose-rules --llm`, run by hand",
    "recurrence": "the recurrence judge, retired by #415",
    "harm_council": "`ai-audit harm-council run`, run by hand",
    "ask": "the wiki's ask box, per question",
    "pr_audit": "the pre-merge audit trial, per registered PR (auditor/pr_audit.py)",
    "taste": "`ai-audit model-taste`, run by hand",
}


# What a scheduled lane's code does when its cap is short, for the warning's way past it.
ON_SHORT: dict[str, str] = {
    "audit_batch": "the review submits only what fits and leaves the rest for a later night",
    "classes": "the stage is refused mid-run (as on 2026-12-08), leaving new packs unclassified",
    "pack_loop": "the loop stops when the lane is spent",
    "pr_scanner": "the cleanup crew starts no session that doesn't fit, so blocked PRs wait for the nightly loop",
    "issues_audit": "the issues that don't fit wait for a later run",
    "conductor": "each task past the cap fails with the reason",
    "hunter_loop": "each hunter past the cap fails with the reason",
    "wiki": "the refresh builds only the repos that fit and defers the rest to the next week",
    "hunter_weekly": "the bughunt stops at the cap",
}


def scheduled_lanes() -> dict[str, Job]:
    return {lane: j for j in JOBS for lane, _ in j.stages}


# ── when ─────────────────────────────────────────────────────────────────────

_DAILY = re.compile(r"^\*-\*-\* \d{1,2}:\d{2}(:\d{2})?$")
_WEEKLY = re.compile(r"^(Mon|Tue|Wed|Thu|Fri|Sat|Sun) \*-\*-\* \d{1,2}:\d{2}(:\d{2})?$")


def period_s(schedule: str) -> float | None:
    """The repeat of an ``OnCalendar`` the units use: daily (``*-*-* 01:30:00``) or one weekday a week
    (``Sun *-*-* 04:30:00``). Anything else (several entries, hourly) is None: only its next run is known."""
    s = (schedule or "").strip()
    if _DAILY.match(s):
        return DAY
    if _WEEKLY.match(s):
        return 7 * DAY
    return None


def _epoch(iso: str) -> float | None:
    try:
        t = datetime.fromisoformat(str(iso))
    except (TypeError, ValueError):
        return None
    return (t if t.tzinfo else t.replace(tzinfo=UTC)).timestamp()


def occurrences(unit: dict[str, Any], units: dict[str, dict[str, Any]], now: float,
                horizon_s: float, _seen: frozenset[str] | None = None) -> list[tuple[float, float]]:
    """(start, timer time) of *unit*'s runs from *now* to *now* + *horizon_s*: its timer's next run and its repeats,
    or for a unit another starts (``started_by``), the starter's runs plus the starter's median duration. The timer
    time is the calendar's (the starter's, for a started unit): it doesn't move when a median does.

    A disabled or paused unit spends nothing, including one another unit starts. A ``started_by`` name already
    in the chain is a cycle: that unit contributes no runs instead of recursing until the stack overflows."""
    if unit.get("enabled") is False or unit.get("paused"):
        return []  # off, or paused on purpose in config (auditor/timers.py PAUSES): it spends nothing
    if starter_name := unit.get("started_by"):
        seen = _seen or frozenset()
        if starter_name in seen:
            return []
        starter = units.get(starter_name)
        if not starter:
            return []
        lag = float(starter.get("median_s") or 0)
        return [(t + lag, a) for t, a in occurrences(starter, units, now - lag, horizon_s, seen | {starter_name})
                if now <= t + lag <= now + horizon_s]
    first = _epoch(unit.get("next_run") or "")
    if first is None:
        return []
    step = period_s(unit.get("schedule") or "")
    out: list[tuple[float, float]] = []
    t = first
    while t <= now + horizon_s:
        if t >= now:
            out.append((t, t))
        if not step:
            break
        t += step
    return out


# ── what a run costs ─────────────────────────────────────────────────────────

@dataclass(slots=True)
class Estimate:
    lane: str
    usd: float | None  # None: no history
    by_account: dict[str, float] = field(default_factory=dict)
    runs: int = 0
    basis: str = ""


def _runs(unit: dict[str, Any]) -> list[tuple[float, float]]:
    out = []
    for r in unit.get("runs") or []:
        if r.get("result") not in ("success", "failed") or not r.get("ended_at"):
            continue
        a, b = _epoch(r.get("started_at") or ""), _epoch(r["ended_at"])
        if a is not None and b is not None and b > a:
            out.append((a, b))
    return sorted(out, reverse=True)[:HISTORY_RUNS]


def estimates(job: Job, unit: dict[str, Any], rows: list[tuple[float, str, str, float, str]],
              *, profile: str = "") -> dict[str, Estimate]:
    """Per lane of *job*: the most one of its last finished runs spent in it (*rows*: ts, lane, model, usd,
    profile). The pack loop's is capped per provider at ``spend.pack_loop_night_usd.<provider>``, and
    the nightly run's Claude share has ``spend.pack_loop_below_high_night_usd`` added."""
    from auditor.provider_credit import account_of

    runs = _runs(unit)
    out: dict[str, Estimate] = {}
    for lane, _ in job.stages:
        if not runs:
            out[lane] = Estimate(lane, None, basis="no history: no finished run in the journal window")
            continue
        # A budgeted provider's key is always there (None/0: it runs no session, so $0); an account the budgets
        # don't name (a hosted platform: vertex, bedrock) has no night budget to bound it, so it stays whole.
        nights = limits.pack_loop_night_usd() if lane == "pack_loop" else {}
        per: list[tuple[float, dict[str, float], float]] = []
        over: set[float] = set()  # the runs a night budget cuts, by start
        for a, b in runs:
            acc: dict[str, float] = {}
            for ts, ln, model, usd, prof in rows:
                if ln == lane and a <= ts < b and prof == profile:
                    acc[account_of(model)] = acc.get(account_of(model), 0.0) + usd
            # cut before the most is picked: a run over today's budgets may cost less under them than another
            capped = {k: min(v, nights[k] or 0.0) if k in nights else v for k, v in acc.items()}
            if capped != acc:
                over.add(a)
            per.append((sum(capped.values()), capped, a))
        top, acc, at = max(per, key=lambda x: (x[0], x[2]))
        day = datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d")
        basis = (f"the most of its last {len(runs)} run(s): ${top:.2f} on {day}" if len(runs) > 1
                 else f"its only run in the journal window: ${top:.2f} on {day}")
        if lane == "pack_loop":
            if at in over:
                basis += ", capped at each provider's spend.pack_loop_night_usd"
            # whole, on top of the runs before it: its first nights are in no history yet
            if (job.unit == "ai-audit-pack-loop" and nights["anthropic"] is not None
                    and (below := limits.usd("spend.pack_loop_below_high_night_usd"))):
                acc, top = {**acc, "anthropic": acc.get("anthropic", 0.0) + below}, top + below
                basis += f", plus the ${below:.2f} of spend.pack_loop_below_high_night_usd"
        out[lane] = Estimate(lane, top, acc or {"anthropic": top}, len(runs), basis)
    return out


# ── what is left ─────────────────────────────────────────────────────────────

@dataclass(slots=True)
class Cap:
    key: str  # the limits key, auditor/limits.py (or "credit:<provider>")
    label: str
    cap: float | None
    spent: float
    left: float  # after live reservations
    reset: date | None  # a run on or after this date sees a fresh month (None: a credit balance never resets)


@dataclass(slots=True)
class Ledger:
    rows: list[tuple[float, str, str, float, str]]  # ts, lane, model, usd, profile
    month_rows: list[tuple[float, str, str, float, str, str]]  # + note
    reserved: dict[tuple[str, str, str], float]  # (lane, provider, profile) -> usd
    readings: dict[str, tuple[float, float]]  # provider -> (ts, usd)
    lanes_30d: set[str]


def read_ledger(db: Path, now: float, month_start_ts: float) -> Ledger | None:
    """What the forecast reads, ``mode=ro``. None when there is no ledger file, or it has no ``spend`` table."""
    if not db.is_file():
        return None
    since = min(month_start_ts, now - 35 * DAY)
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "spend" not in tables:
            return None  # empty file, or only reservation/credit_reading: not a ledger
        cols = {r[1] for r in conn.execute("PRAGMA table_info(spend)")}
        prof = "COALESCE(profile,'')" if "profile" in cols else "''"
        raw = [(float(t), str(ln), str(m), float(c), "" if p is None else str(p), "" if n is None else str(n))
               for t, ln, m, c, p, n in conn.execute(
            f"SELECT ts, lane, model, cost_usd, {prof}, COALESCE(note,'') FROM spend WHERE ts >= ? AND ts < ?",
            (since, now))]
        reserved: dict[tuple[str, str, str], float] = {}
        if "reservation" in tables:
            for ln, pv, pf, usd in conn.execute("SELECT lane, provider, profile, SUM(usd) FROM reservation "
                                                "WHERE expires_at > ? GROUP BY lane, provider, profile", (now,)):
                reserved[(ln, pv, pf)] = float(usd)
        readings: dict[str, tuple[float, float]] = {}
        if "credit_reading" in tables:
            for pv, ts, usd in conn.execute("SELECT provider, ts, usd FROM credit_reading WHERE ts <= ? "
                                            "ORDER BY ts, rowid", (now,)):
                readings[pv] = (float(ts), float(usd))  # the latest wins
    finally:
        conn.close()
    return Ledger(rows=[(t, ln, m, c, p) for t, ln, m, c, p, _ in raw],
                  month_rows=[r for r in raw if r[0] >= month_start_ts], reserved=reserved, readings=readings,
                  lanes_30d={r[1] for r in raw if r[0] >= now - 30 * DAY})


def caps_left(led: Ledger, now: float, *, profile: str = "") -> dict[str, Cap]:
    from auditor import provider_credit
    from auditor.providers import BY_ID
    from auditor.spend_ledger import budget_month_start

    today = datetime.fromtimestamp(now).date()
    reset = provider_credit.next_reset(budget_month_start(today))
    sched = scheduled_lanes()
    out: dict[str, Cap] = {}
    for lane, cap in limits.lane_caps().items():
        if lane not in sched or cap is None:
            continue
        spent = sum(c for _, ln, _, c, p, _ in led.month_rows if ln == lane and p == profile)
        held = sum(v for (ln, _, pf), v in led.reserved.items() if ln == lane and pf == profile)
        out[f"lane:{lane}"] = Cap(f"spend.lanes.{lane}_usd", f"the {lane} lane", cap, spent, cap - spent - held, reset)
    accounts = {"anthropic": ("spend.total_usd", limits.usd("spend.total_usd")),
                **{p: (f"spend.providers.{p}_usd", c) for p, c in limits.provider_caps().items()}}
    for acc, (key, cap) in accounts.items():
        if cap is not None:
            spent = sum(c for _, _, m, c, _, _ in led.month_rows if provider_credit.account_of(m) == acc)
            held = sum(v for (_, pv, _), v in led.reserved.items()
                       if (pv if pv in limits.OUTSIDE_PROVIDERS else "anthropic") == acc)
            label = f"{BY_ID[acc].label if acc in BY_ID else acc}'s monthly total"
            out[f"account:{acc}"] = Cap(key, label, cap, spent, cap - spent - held, reset)
        if acc in led.readings:
            at, usd = led.readings[acc]
            since = sum(c for t, _, m, c, _ in led.rows if t > at and provider_credit.account_of(m) == acc)
            read = datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d")
            out[f"credit:{acc}"] = Cap(f"credit:{acc}", f"{BY_ID[acc].label if acc in BY_ID else acc}'s credit "
                                       f"(${usd:.2f} read {read})", None, since, usd - since, None)
    return out


# ── the forecast ─────────────────────────────────────────────────────────────

@dataclass(slots=True)
class Due:
    at: float
    timer_at: float
    job: Job
    est: dict[str, Estimate]
    started: float | None = None  # under way since then


@dataclass(slots=True)
class Basis:
    """What a forecast was worked out from."""
    now: float
    margin: float
    profile: str
    led: Ledger
    caps: dict[str, Cap]
    due: list[Due]  # under way first, then by start


@dataclass(slots=True)
class Hit:
    cap: str
    key: str
    label: str
    left: float
    need: float  # this run's share, with margin
    before: float  # earlier runs' in the window, with margin
    spent: float
    cap_usd: float | None


def _fmt_when(at: float, now: float) -> str:
    utc = datetime.fromtimestamp(at, UTC)
    local = datetime.fromtimestamp(at).astimezone()
    hours = (at - now) / 3600
    return (f"{utc:%a %Y-%m-%d %H:%M} UTC ({local:%a %H:%M} {local.tzname() or 'local'}, "
            f"in {hours:.0f}h)")


def forecast(output_dir: str | Path, *, now: float | None = None, ledger_path: str | Path | None = None,
             snapshot: dict[str, Any] | None = None, horizon_days: float = HORIZON_DAYS) -> dict[str, Any]:
    """Each scheduled paid run in the next *horizon_days*, its expected cost per stage and the caps it would
    breach. ``warn`` marks the runs within ``spend.warn_hours_before``."""
    return _forecast(output_dir, now=now, ledger_path=ledger_path, snapshot=snapshot, horizon_days=horizon_days)[0]


def _forecast(output_dir: str | Path, *, now: float | None = None, ledger_path: str | Path | None = None,
              snapshot: dict[str, Any] | None = None, horizon_days: float = HORIZON_DAYS,
              ) -> tuple[dict[str, Any], Basis | None]:
    """:func:`forecast`, and what it was worked out from (None without a snapshot or a ledger)."""
    from auditor.spend_ledger import DEFAULT_PATH, SpendLedger, budget_month_start

    now = time.time() if now is None else now
    profile = SpendLedger.scope()
    margin = limits.number("spend.warn_margin_pct") / 100
    warn_s = limits.number("spend.warn_hours_before") * 3600
    out: dict[str, Any] = {"generated_at": datetime.fromtimestamp(now, UTC).isoformat(timespec="seconds"),
                           "warn_hours_before": warn_s / 3600, "margin_pct": margin * 100, "runs": [],
                           "problems": [], "unmapped_lanes": [], "unscheduled_lanes": dict(UNSCHEDULED)}
    if snapshot is None:
        from auditor.timers import REPORT_NAME

        try:
            snapshot = json.loads((Path(output_dir) / REPORT_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            snapshot = None
    if not snapshot:
        out["problems"].append("no timers snapshot (ai-audit timers, or the hourly watchdog, writes it)")
        return out, None
    made = _epoch(snapshot.get("generated_at") or "")
    if made is None or now - made > SNAPSHOT_STALE_S:
        out["problems"].append(f"the timers snapshot is from {snapshot.get('generated_at') or 'an unknown time'}: "
                               "next runs and run history may be out of date")
    today = datetime.fromtimestamp(now).date()
    start = budget_month_start(today)
    start_ts = datetime(start.year, start.month, start.day).timestamp()
    led = read_ledger(Path(ledger_path or os.getenv("AI_AUDIT_SPEND_DB") or DEFAULT_PATH), now, start_ts)
    if led is None:
        out["problems"].append("no spend ledger")
        return out, None
    sched = scheduled_lanes()
    out["unmapped_lanes"] = sorted(led.lanes_30d - set(sched) - set(UNSCHEDULED))
    caps = caps_left(led, now, profile=profile)
    by_lane: dict[str, float] = {}
    for _, ln, _, usd, prof, _ in led.month_rows:
        if prof == profile:
            by_lane[ln] = by_lane.get(ln, 0.0) + usd
    out["month_by_lane"] = {k: round(v, 4) for k, v in sorted(by_lane.items(), key=lambda x: -x[1])}
    out["caps"] = {k: {**asdict(c), "reset": c.reset.isoformat() if c.reset else None} for k, c in caps.items()}
    units = {str(u.get("unit")): u for u in snapshot.get("units") or []}

    due: list[Due] = []
    for job in JOBS:
        unit = units.get(job.unit)
        if unit is None:
            continue
        if job.unit == "ai-audit-pack-loop" and not any(limits.pack_loop_night_usd().values()):
            continue  # no night budget anywhere: the loop doesn't run
        est = estimates(job, unit, led.rows, profile=profile)
        for at, anchor in occurrences(unit, units, now, horizon_days * DAY):
            due.append(Due(at, anchor, job, est))
    due.sort(key=lambda d: d.at)
    under_way = _under_way(units, due, led, now, profile)

    used: dict[str, float] = {k: 0.0 for k in caps}  # earlier runs' need, with margin
    for d in due:
        at, anchor, job, est = d.at, d.timer_at, d.job, d.est
        run_day = datetime.fromtimestamp(at).date()
        hits: list[Hit] = []
        no_hist: list[str] = []
        stages = []
        need: dict[str, float] = {}
        for lane, what in job.stages:
            e = est[lane]
            stages.append({"lane": lane, "stage": what, "expected_usd": e.usd, "basis": e.basis, "runs": e.runs})
            if e.usd is None:
                no_hist.append(lane)
                continue
            if f"lane:{lane}" in caps:
                need[f"lane:{lane}"] = need.get(f"lane:{lane}", 0.0) + e.usd * (1 + margin)
            for acc, usd in e.by_account.items():
                for k in (f"account:{acc}", f"credit:{acc}"):
                    if k in caps:
                        need[k] = need.get(k, 0.0) + usd * (1 + margin)
        for k, c in caps.items():
            if c.reset is not None and run_day >= c.reset:
                continue  # a fresh month by then
            mine = need.get(k, 0.0)
            if mine and used[k] + mine > c.left:
                hits.append(Hit(k, c.key, c.label, c.left, mine, used[k], c.spent, c.cap))
            elif not mine and c.left <= 0 and any(k == f"lane:{ln}" for ln in no_hist):
                hits.append(Hit(k, c.key, c.label, c.left, 0.0, 0.0, c.spent, c.cap))  # spent, and no figure needed
            used[k] += mine
        out["runs"].append({"unit": job.unit, "job": job.label, "at": datetime.fromtimestamp(at, UTC)
                            .isoformat(timespec="seconds"), "when": _fmt_when(at, now),
                            "timer_at": datetime.fromtimestamp(anchor, UTC).isoformat(timespec="seconds"),
                            "warn": at - now <= warn_s, "stages": stages, "no_history": no_hist,
                            "hits": [asdict(h) for h in hits]})
    return out, Basis(now, margin, profile, led, caps, sorted([*under_way, *due], key=lambda d: d.at))


def _running_since(unit: dict[str, Any], now: float) -> float | None:
    last = next((r for r in unit.get("runs") or [] if r.get("result") != "skipped"), None)  # newest first
    at = _epoch(last.get("started_at") or "") if last and last.get("result") == "running" else None
    return at if at is not None and now - DAY <= at <= now else None


def _under_way(units: dict[str, dict[str, Any]], due: list[Due], led: Ledger, now: float, profile: str) -> list[Due]:
    """The runs already started, and the ones a started run will start (the pack loop, while the batch review runs).
    Once a timer fires its next run is tomorrow's, so :func:`occurrences` no longer lists either."""
    out: list[Due] = []
    for job in JOBS:
        unit = units.get(job.unit)
        if unit is None or job.unit in FREQUENT:
            continue
        if job.unit == "ai-audit-pack-loop" and not any(limits.pack_loop_night_usd().values()):
            continue
        since = _running_since(unit, now)
        if since is not None:
            out.append(Due(now, since, job, estimates(job, unit, led.rows, profile=profile), started=since))
            continue
        starter = units.get(unit.get("started_by") or "") or {}
        since = _running_since(starter, now)
        if since is None or unit.get("enabled") is False or unit.get("paused"):
            continue
        ran = any((_epoch(r.get("started_at") or "") or 0) >= since for r in unit.get("runs") or []
                  if r.get("result") != "skipped")
        if not ran and not any(d.job is job and d.at < _next_morning(now) for d in due):
            at = max(now, since + float(starter.get("median_s") or 0))
            out.append(Due(at, since, job, estimates(job, unit, led.rows, profile=profile)))
    return out


def _still_to_spend(b: Basis, d: Due, cap: str) -> float:
    """USD of *d*'s expected cost, with the margin, that *cap* hasn't already paid: all of it, or for a run under way
    what its lanes haven't spent since it started."""
    from auditor.provider_credit import account_of

    account = cap.split(":", 1)[1]
    usd = sum(e.by_account.get(account, 0.0) for e in d.est.values() if e.usd is not None) * (1 + b.margin)
    if d.started is None:
        return usd
    gone = sum(c for ts, ln, m, c, p in b.led.rows
               if ts >= d.started and ln in d.est and p == b.profile and account_of(m) == account)
    return max(0.0, usd - gone)


def _next_morning(now: float) -> float:
    local = datetime.fromtimestamp(now)
    at = local.replace(hour=MORNING_HOUR, minute=0, second=0, microsecond=0)
    return (at if at > local else at + timedelta(days=1)).timestamp()


def _daily_rate(b: Basis, account: str) -> float:
    """USD a day *account* spends in the lanes no timed run sizes (and in any lane for another profile, whose runs
    aren't forecast here but draw on the same account): the median of the last 7 days, so one day's large eval
    doesn't become every day's."""
    from auditor.provider_credit import account_of

    sized = {ln for j in JOBS if j.unit not in FREQUENT for ln, _ in j.stages}
    days = [0.0] * 7
    for ts, ln, model, usd, prof in b.led.rows:
        i = int((b.now - ts) // DAY)
        if 0 <= i < 7 and (ln not in sized or prof != b.profile) and account_of(model) == account:
            days[i] += usd
    return median(days)


def before_morning(b: Basis, cap: str) -> dict[str, Any]:
    """Whether *cap* (an ``account:`` or ``credit:`` key of ``b.caps``) lasts to the next morning: what is due by
    then with the margin, and about when it runs out (``out_at``, None when it lasts).

    Live reservations aren't taken off a monthly total here (a credit balance never has them off): a session's hold is
    its worst case and comes and goes within the hour, and each return would send the same morning's notice again."""
    account = cap.split(":", 1)[1]
    c = b.caps[cap]
    left = c.left if c.cap is None else c.cap - c.spent
    morning = end = _next_morning(b.now)
    if c.reset is not None:  # what is spent after the budget month turns is the next month's
        end = min(end, datetime(c.reset.year, c.reset.month, c.reset.day).timestamp())
    rate = _daily_rate(b, account) * (1 + b.margin) / DAY
    runs = [(d, _still_to_spend(b, d, cap)) for d in b.due if d.at < end and d.job.unit not in FREQUENT]
    out_at, during, spent = (b.now if left <= 0 else None), "", 0.0
    for d, usd in [*runs, (None, 0.0)]:
        at = d.at if d else end
        if out_at is None and rate and spent + rate * (at - b.now) > left:
            out_at = b.now + (left - spent) / rate  # between runs
        if out_at is None and d and spent + usd + rate * (at - b.now) > left:
            out_at, during = at, d.job.label
        spent += usd
    other = rate * (end - b.now)
    return {"morning": morning, "left": left, "need": spent + other, "other": other, "out_at": out_at,
            "during": during, "runs": [(d.job.label, usd) for d, usd in runs if usd > 0],
            "no_history": sorted({d.job.label for d, _ in runs if any(e.usd is None for e in d.est.values())})}


# ── the watchdog check ───────────────────────────────────────────────────────

def _usd(v: float) -> str:
    return f"${v:,.2f}"


def _top_lanes(f: dict[str, Any]) -> str:
    top = sorted(((ln, s) for ln, s in (f.get("month_by_lane") or {}).items() if s and s > 0),
                 key=lambda kv: kv[1], reverse=True)[:3]
    return ", ".join(f"{ln} {_usd(s)}" for ln, s in top)


def _check(name: str, status: str, detail: str, next_step: str = "", alert_key: str = "") -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail, "next_step": next_step, "alert_key": alert_key}


def _morning_checks(b: Basis) -> list[dict[str, str]]:
    """Anthropic's credit or monthly total running out before the next morning, and a credit reading too old (or
    missing) to tell."""
    out: list[dict[str, str]] = []
    topup = "Top up Anthropic in the Console, then record the balance: ai-audit credit set anthropic <usd>"
    for cap in ("credit:anthropic", "account:anthropic"):
        if cap not in b.caps:
            continue
        c, m = b.caps[cap], before_morning(b, cap)
        if m["out_at"] is None or not m["need"]:
            continue
        day = datetime.fromtimestamp(m["morning"]).strftime("%Y-%m-%d")
        parts = [f"{label} {_usd(usd)}" for label, usd in m["runs"]]
        if m["other"] >= 0.01:
            parts.append(f"unscheduled work {_usd(m['other'])}")
        when = ("is already spent" if m["left"] <= 0 else
                f"runs out around {_fmt_when(m['out_at'], b.now)}" + (f", in the {m['during']}" if m["during"] else ""))
        detail = (f"Claude stops before morning: {c.label} {when}. {_usd(m['left'])} is left and {_usd(m['need'])} is "
                  f"due by {MORNING_HOUR:02d}:00 on {day}, with the {b.margin * 100:g}% margin ({', '.join(parts)})"
                  + (f"; no history to size the {', the '.join(m['no_history'])}" if m["no_history"] else ""))
        step = topup if cap.startswith("credit:") else (
            f"Raise {c.key} in {limits.spend_file()} to at least "
            f"{_usd(math.ceil((c.cap or 0) + m['need'] - m['left']))}, and the Console workspace limit it mirrors")
        out.append(_check(f"forecast:morning:{c.key}", "warn", detail, step, alert_key=day))
    # Within a day (and an hour, for a clock change), not before morning: once the night's runs are done nothing is due
    # by 08:00, and alert() forgets a notice that goes away, so it would be sent again every day.
    runs = [d for d in b.due if d.at <= b.now + DAY + 3600 and d.job.unit not in FREQUENT]
    if any(e.by_account.get("anthropic") for d in runs for e in d.est.values()):
        reading = b.led.readings.get("anthropic")
        if reading is None or b.now - reading[0] > READING_STALE_DAYS * DAY:
            said = ("no Anthropic credit balance is recorded" if reading is None else
                    f"the Anthropic credit balance was last recorded {(b.now - reading[0]) / DAY:.0f} days ago")
            year, week, _ = datetime.fromtimestamp(b.now).isocalendar()
            out.append(_check("forecast:reading:anthropic", "warn",
                             f"{said}, so nothing can warn reliably before Claude's credit runs out",
                             "Read the balance in the Console, then: ai-audit credit set anthropic <usd>",
                             alert_key=f"{year}-W{week:02d}"))
    return out


def checks(output_dir: str | Path, **kw: Any) -> list[dict[str, str]]:
    """The watchdog's ``forecast`` check, as its ``Check`` fields: one notice per (run, cap) that won't cover a run
    due within ``spend.warn_hours_before``, keyed on the run's timer time so it is sent once per run, not hourly."""
    f, basis = _forecast(output_dir, **kw)
    out: list[dict[str, str]] = []
    for p in f["problems"]:
        out.append(_check("forecast:inputs", "warn", p, "Run ai-audit timers on the host, then ai-audit watchdog",
                         alert_key="inputs"))
    for lane in f["unmapped_lanes"]:
        out.append(_check(f"forecast:unmapped:{lane}", "warn",
                         f"the ledger charged the {lane} lane in the last 30 days, but no scheduled job in "
                         "auditor/spend_forecast.py JOBS names it and UNSCHEDULED doesn't list it, so no run of it "
                         "is forecast", "Add it to the job whose stage spends it, or to UNSCHEDULED with why",
                         alert_key="unmapped"))
    warned = 0
    for r in f["runs"]:
        if not r["warn"]:
            continue
        by_lane = {s["lane"]: s for s in r["stages"]}
        for h in r["hits"]:
            warned += 1
            lane = h["cap"].removeprefix("lane:") if h["cap"].startswith("lane:") else ""
            if lane and h["need"] == 0:
                s = by_lane[lane]
                detail = (f"{r['job']}: {s['stage']} ({lane} lane) is due {r['when']}, but {h['key']} is spent "
                          f"({_usd(h['spent'])} of {_usd(h['cap_usd'] or 0)} this budget month, "
                          f"{_usd(h['left'])} left), so it will be refused at once; no history to size it")
                step = (f"Raise {h['key']} in {limits.spend_file()} (applies on the next read); if not, "
                        f"{ON_SHORT.get(lane, 'the stage is refused at the cap')}")
            else:
                stages = [s for s in r["stages"] if s["expected_usd"] is not None
                          and (s["lane"] == lane or not lane)]
                exp = "; ".join(f"{s['stage']} ({s['lane']}) ~{_usd(s['expected_usd'])}, {s['basis']}"
                                for s in stages)
                gap = h["before"] + h["need"] - h["left"]
                earlier = (f", after {_usd(h['before'])} for the runs due before it"
                           if h["before"] > 0.005 else "")
                what = f"{stages[0]['stage']} ({lane} lane) in the {r['job']}" if lane and stages else f"the {r['job']}"
                detail = (f"{what} is due {r['when']}: expected {exp}; with the {f['margin_pct']:g}% margin it "
                          f"needs {_usd(h['need'])}{earlier}, but {h['label']} ({h['key']}) has {_usd(h['left'])} "
                          f"left, {_usd(gap)} short")
                if h["key"].startswith("credit:"):
                    step = (f"Top up the account, then record the balance: ai-audit credit set "
                            f"{h['key'].split(':', 1)[1]} <usd>")
                elif lane:
                    step = (f"Raise {h['key']} in {limits.spend_file()} to at least "
                            f"{_usd(math.ceil((h['cap_usd'] or 0) + gap))} (applies on the next read, no restart); "
                            f"if not, {ON_SHORT.get(lane, 'the stage is refused at the cap')}")
                else:
                    burning = _top_lanes(f)
                    step = (f"Raise {h['key']} in {limits.spend_file()} to at least "
                            f"{_usd(math.ceil((h['cap_usd'] or 0) + gap))}"
                            + (" (and the Console workspace limit it mirrors)" if h["key"] == "spend.total_usd" else "")
                            + (f", or cut the lane that is burning (this month: {burning})" if burning else ""))
            out.append(_check(f"forecast:{r['unit']}:{h['key']}", "warn", detail, step, alert_key=r["timer_at"]))
    if basis is not None:
        out += _morning_checks(basis)
    # problems and unmapped lanes already emitted warn checks; an ok beside them is an all-clear the inputs don't support
    if not warned and not f["problems"] and not f["unmapped_lanes"]:
        soon = [r for r in f["runs"] if r["warn"]]
        later = sum(1 for r in f["runs"] if not r["warn"] and r["hits"])
        out.append(_check("forecast", "ok",
                         f"{len(soon)} scheduled paid run(s) due within {f['warn_hours_before']:g}h, each within "
                         "its caps" + (f"; {later} later in the week would not be (/ui/usage)" if later else "")))
    return out
