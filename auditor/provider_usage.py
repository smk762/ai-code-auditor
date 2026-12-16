"""What Google itself says was spent and used (#1019): its bill, live API usage, and Antigravity's quota windows.

The spend ledger counts the calls this auditor makes. These figures come from the provider, so they also hold what
the ledger can't see: other services on the same account, and Google's own credits. ``auditor/google_collectors.py``
reads the three sources on the host (``ai-audit provider-usage sync``, every 5 minutes from a timer) and stores them
here; the API container only reads (``GET /audit/usage/google.json``, the Usage > Google page), so it needs no Google
credential.

Stored beside the ledger's own tables, in the same SQLite file (``AI_AUDIT_SPEND_DB``), because the credit readings
they are compared with are there:

- ``gcp_bill``: one row per usage hour, service, project and currency for the cost (``credit_id`` ''), and one per
  credit applied to it. Cost and credits are never in one row, so a line with two credits counts its cost once. A
  credit's amount is negative, as Google writes it: net = the sum of every row. ``usd`` is the amount divided by the
  row's own exchange rate (an account may be billed in another currency).
- ``live_usage``: one row per minute and label set from Cloud Monitoring, kept :data:`LIVE_KEEP_DAYS` days.
- ``agent_quota``: Antigravity's latest answer, one row per quota window.
- ``usage_sync``: per source, the last try, the last success and what went wrong. A failed read changes nothing else,
  so a page shows the last good figures and their age. Live usage also has a row per project for its usage and one
  for its quotas (``monitoring:usage:<project>``): where the next read resumes, and where its figures count back from.

A balance left is a person's credit reading (``ai-audit credit set``) minus the net bill for usage hours that began
after it. The hour the reading was taken in is left out: part of it is already in the balance read. Google's bill
lags by up to a day or more, so the figure says how far it reaches (``through``). A new export may start after the
reading: what was used in between is nowhere, so there is no balance until a newer reading.
"""
from __future__ import annotations

import math
import os
import sqlite3
import time
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from auditor.spend_ledger import DEFAULT_PATH, SpendLedger, budget_month_start, get_ledger

SOURCES = {"billing": "Google Cloud bill (BigQuery export)", "monitoring": "Live API usage (Cloud Monitoring)",
           "antigravity": "Antigravity quotas (agy)"}
LIVE_KEEP_DAYS = 14
HOUR = 3600
DAY = 86400
# The bill's service names that a provider account (auditor/providers.py) pays for. Google has used both Gemini names.
ACCOUNT_SERVICES = {"gemini": ("gemini api", "generative language api"), "vertex": ("vertex ai",)}
# Gemini's per-day quotas start again at midnight Pacific time.
QUOTA_DAY = ZoneInfo("America/Los_Angeles")

_DDL = (
    """CREATE TABLE IF NOT EXISTS gcp_bill (
           hour REAL NOT NULL, service TEXT NOT NULL, project TEXT NOT NULL, currency TEXT NOT NULL,
           credit_id TEXT NOT NULL DEFAULT '', credit_type TEXT NOT NULL DEFAULT '',
           amount REAL NOT NULL, usd REAL NOT NULL,
           PRIMARY KEY (hour, service, project, currency, credit_id, credit_type))""",
    """CREATE TABLE IF NOT EXISTS live_usage (
           minute REAL NOT NULL, metric TEXT NOT NULL, service TEXT NOT NULL DEFAULT '',
           project TEXT NOT NULL DEFAULT '', credential TEXT NOT NULL DEFAULT '', code_class TEXT NOT NULL DEFAULT '',
           model TEXT NOT NULL DEFAULT '', limit_name TEXT NOT NULL DEFAULT '', value REAL NOT NULL,
           PRIMARY KEY (minute, metric, service, project, credential, code_class, model, limit_name))""",
    """CREATE TABLE IF NOT EXISTS agent_quota (
           source TEXT NOT NULL, bucket TEXT NOT NULL, label TEXT NOT NULL, span TEXT NOT NULL,
           remaining_pct REAL, resets_at REAL, read_at REAL NOT NULL, PRIMARY KEY (source, bucket))""",
    """CREATE TABLE IF NOT EXISTS usage_sync (
           source TEXT PRIMARY KEY, status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
           tried_at REAL NOT NULL, ok_at REAL)""",
)


@dataclass(frozen=True, slots=True)
class BillRow:
    hour: float  # epoch of the usage hour's start
    service: str
    project: str
    currency: str
    amount: float
    usd: float
    credit_id: str = ""  # '' on the cost itself
    credit_type: str = ""


@dataclass(frozen=True, slots=True)
class LiveRow:
    minute: float  # epoch of the minute's end
    metric: str  # requests | output_tokens | quota_usage | quota_limit | quota_exceeded
    value: float
    service: str = ""  # for a quota_*: the quota metric's name
    project: str = ""
    credential: str = ""
    code_class: str = ""
    model: str = ""
    limit_name: str = ""


@dataclass(frozen=True, slots=True)
class QuotaRow:
    bucket: str
    label: str  # the model group
    span: str  # 5h | weekly | '' when the answer doesn't say
    remaining_pct: float | None  # None: the answer didn't say
    resets_at: float | None  # None: an unused window has no reset


class UsageStore:
    """The tables above. Each call opens the file for itself: the timer's process writes while the API reads."""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path or os.getenv("AI_AUDIT_SPEND_DB") or DEFAULT_PATH)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._open()) as db, db:
            for ddl in _DDL:
                db.execute(ddl)

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self.path), timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def _all(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with closing(self._open()) as db:
            return db.execute(sql, tuple(args)).fetchall()

    # ── writing ──────────────────────────────────────────────────────────────
    def replace_bill(self, since: float, rows: list[BillRow]) -> None:
        """The bill from usage hour *since* on is *rows*: what was stored for those hours goes, in one transaction. So
        a repeat changes nothing, and a late correction replaces the figure it corrects."""
        if any(r.hour < since for r in rows):
            raise ValueError("a bill row from before the window being replaced")
        with closing(self._open()) as db, db:
            db.execute("DELETE FROM gcp_bill WHERE hour >= ?", (since,))
            db.executemany(
                "INSERT INTO gcp_bill (hour, service, project, currency, credit_id, credit_type, amount, usd) "
                "VALUES (?,?,?,?,?,?,?,?)",
                [(r.hour, r.service, r.project, r.currency, r.credit_id, r.credit_type, r.amount, r.usd) for r in rows])

    def has_bill(self, since: float) -> bool:
        return bool(self._all("SELECT 1 FROM gcp_bill WHERE hour >= ? LIMIT 1", (since,)))

    def add_live(self, rows: list[LiveRow], *, part: str, project: str, now: float) -> None:
        """Store one read of *project*'s *part* (``usage`` or ``quotas``), and that it was read. Each minute's value goes
        over the one before it: a minute read again may have grown."""
        with closing(self._open()) as db, db:
            db.executemany(
                "INSERT OR REPLACE INTO live_usage (minute, metric, service, project, credential, code_class, model, "
                "limit_name, value) VALUES (?,?,?,?,?,?,?,?,?)",
                [(r.minute, r.metric, r.service, r.project, r.credential, r.code_class, r.model, r.limit_name, r.value)
                 for r in rows])
            db.execute("DELETE FROM live_usage WHERE minute < ?", (now - LIVE_KEEP_DAYS * DAY,))
            self._mark(db, f"monitoring:{part}:{project}", "ok", "", now)

    def live_read_at(self, part: str, project: str) -> float | None:
        """When *project*'s *part* was last read."""
        return (self.last_sync(f"monitoring:{part}:{project}") or {}).get("ok_at")

    def keep_projects(self, projects: list[str]) -> None:
        """Forget the reads of any project not in *projects*: one no longer watched leaves the live figures."""
        keep = [f"monitoring:{part}:{p}" for part in ("usage", "quotas") for p in projects]
        with closing(self._open()) as db, db:
            db.execute(f"DELETE FROM usage_sync WHERE source LIKE 'monitoring:%' AND source NOT IN "
                       f"({','.join('?' * len(keep))})", keep)

    def replace_quota(self, source: str, rows: list[QuotaRow], *, now: float) -> None:
        with closing(self._open()) as db, db:
            db.execute("DELETE FROM agent_quota WHERE source = ?", (source,))
            db.executemany("INSERT INTO agent_quota (source, bucket, label, span, remaining_pct, resets_at, read_at) "
                           "VALUES (?,?,?,?,?,?,?)",
                           [(source, r.bucket, r.label, r.span, r.remaining_pct, r.resets_at, now) for r in rows])

    def synced(self, source: str, status: str, detail: str, *, now: float) -> None:
        """Record a try: *status* is ``ok``, ``error`` or ``off``. The last success stays on record through the others."""
        with closing(self._open()) as db, db:
            self._mark(db, source, status, detail, now)

    @staticmethod
    def _mark(db: sqlite3.Connection, source: str, status: str, detail: str, now: float) -> None:
        db.execute(
            "INSERT INTO usage_sync (source, status, detail, tried_at, ok_at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(source) DO UPDATE SET status=excluded.status, detail=excluded.detail, "
            "tried_at=excluded.tried_at, ok_at=COALESCE(excluded.ok_at, usage_sync.ok_at)",
            (source, status, detail, now, now if status == "ok" else None))

    # ── reading ──────────────────────────────────────────────────────────────
    def last_sync(self, source: str) -> dict[str, Any] | None:
        rows = self._all("SELECT * FROM usage_sync WHERE source = ?", (source,))
        return dict(rows[0]) if rows else None

    def bill(self, since: float) -> list[sqlite3.Row]:
        """Cost, credits and net in USD per service from usage hour *since*, dearest first."""
        return self._all(
            "SELECT service, SUM(CASE WHEN credit_id='' AND credit_type='' THEN usd ELSE 0 END) AS gross, "
            "SUM(CASE WHEN credit_id='' AND credit_type='' THEN 0 ELSE usd END) AS credits, SUM(usd) AS net, "
            "GROUP_CONCAT(DISTINCT project) AS projects FROM gcp_bill WHERE hour >= ? GROUP BY service "
            "ORDER BY gross DESC, service", (since,))

    def billed_through(self) -> float | None:
        """The end of the last usage hour on the bill."""
        hour = self._all("SELECT MAX(hour) AS h FROM gcp_bill")[0]["h"]
        return None if hour is None else float(hour) + HOUR

    def billed_from(self) -> float | None:
        """The start of the first usage hour on the bill."""
        hour = self._all("SELECT MIN(hour) AS h FROM gcp_bill")[0]["h"]
        return None if hour is None else float(hour)

    def net_after(self, account: str, at: float) -> float:
        """*account*'s net bill in USD for the usage hours that began after *at*."""
        names = ACCOUNT_SERVICES[account]
        return float(self._all(
            f"SELECT COALESCE(SUM(usd), 0) AS net FROM gcp_bill WHERE hour > ? AND LOWER(service) IN "
            f"({','.join('?' * len(names))})", (at, *names))[0]["net"])

    def live(self, now: float) -> dict[str, list[dict[str, Any]]] | None:
        """Live usage: requests per service and key, output tokens per model, and the Gemini quotas; None when no project
        was ever read. Each project's day and hour count back from its own last read, not *now*: after a failed read
        the minutes since are unknown, not 0."""
        if not self._all("SELECT 1 FROM usage_sync WHERE source LIKE 'monitoring:usage:%' LIMIT 1"):
            return None
        read = "FROM live_usage u JOIN usage_sync s ON s.source = 'monitoring:usage:' || u.project"
        requests = self._all(
            f"SELECT service, project, credential, SUM(value) AS day, "
            f"SUM(CASE WHEN minute > s.ok_at - {HOUR} THEN value ELSE 0 END) AS hour, "
            f"SUM(CASE WHEN code_class != '2xx' THEN value ELSE 0 END) AS failed "
            f"{read} WHERE metric='requests' AND minute > s.ok_at - {DAY} GROUP BY service, project, credential "
            f"ORDER BY day DESC, service, credential")
        tokens = self._all(
            f"SELECT model, SUM(value) AS day, SUM(CASE WHEN minute > s.ok_at - {HOUR} THEN value ELSE 0 END) AS hour "
            f"{read} WHERE metric='output_tokens' AND minute > s.ok_at - {DAY} GROUP BY model ORDER BY day DESC, model")
        return {"requests": [dict(r) for r in requests], "output_tokens": [dict(r) for r in tokens],
                "limits": self._limits(now)}

    def _limits(self, now: float) -> list[dict[str, Any]]:
        """Each Gemini quota used or refused in the day up to its project's last quota read. ``used`` is the busiest
        minute of that read's last hour for a per-minute limit, and the total since midnight Pacific for a per-day one;
        None for any other kind, and for a per-day one not read since that midnight."""
        midnight = datetime.fromtimestamp(now, QUOTA_DAY).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        out = []
        for r in self._all("SELECT service, project, model, limit_name, s.ok_at AS read_at, "
                           "SUM(CASE WHEN metric='quota_exceeded' THEN value ELSE 0 END) AS refused "
                           "FROM live_usage u JOIN usage_sync s ON s.source = 'monitoring:quotas:' || u.project "
                           "WHERE metric IN ('quota_usage','quota_exceeded') AND minute > s.ok_at - ? "
                           "GROUP BY service, project, model, limit_name ORDER BY model, limit_name", (DAY,)):
            key = (r["service"], r["project"], r["model"], r["limit_name"])
            where = "service=? AND project=? AND model=? AND limit_name=?"
            cap = self._all(f"SELECT value FROM live_usage WHERE metric='quota_limit' AND {where} "
                            "ORDER BY minute DESC LIMIT 1", key)
            used = None
            if "PerMinute" in r["limit_name"]:
                used = self._all(f"SELECT COALESCE(MAX(value),0) AS v FROM live_usage WHERE metric='quota_usage' AND {where} "
                                 "AND minute > ?", (*key, r["read_at"] - HOUR))[0]["v"]
            elif "PerDay" in r["limit_name"] and r["read_at"] > midnight:
                used = self._all(f"SELECT COALESCE(SUM(value),0) AS v FROM live_usage WHERE metric='quota_usage' AND {where} "
                                 "AND minute > ?", (*key, midnight))[0]["v"]
            out.append({"model": r["model"], "project": r["project"], "limit_name": r["limit_name"], "used": used,
                        "limit": cap[0]["value"] if cap else None, "refused": r["refused"]})
        return out

    def quotas(self, source: str) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM agent_quota WHERE source = ? ORDER BY label, span", (source,))


def iso(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _usd(v: float) -> float:
    return round(v, 4) + 0.0  # no -0.0


def report(store: UsageStore | None = None, ledger: SpendLedger | None = None, *,
           now: datetime | None = None) -> dict[str, Any]:
    """Everything the page, the route and ``ai-audit provider-usage show`` print. A source that never ran is None or
    an empty list, never a zero."""
    store, ledger = store or UsageStore(), ledger or get_ledger()
    at = now.timestamp() if now else time.time()
    start = budget_month_start(datetime.fromtimestamp(at).date())
    since = datetime(start.year, start.month, start.day).timestamp()
    sources = []
    for sid, label in SOURCES.items():
        s = store.last_sync(sid) or {"status": "never", "detail": "", "tried_at": None, "ok_at": None}
        sources.append({"id": sid, "label": label, "status": s["status"], "detail": s["detail"],
                        "tried_at": iso(s["tried_at"]), "ok_at": iso(s["ok_at"])})

    through, first = store.billed_through(), store.billed_from()
    billing, balances = None, []
    if through is not None and first is not None:
        rows = [{"service": r["service"], "projects": sorted(p for p in (r["projects"] or "").split(",") if p),
                 "gross": _usd(r["gross"]), "credits": _usd(r["credits"]), "net": _usd(r["net"])}
                for r in store.bill(since)]
        billing = {"month_start": start.isoformat(), "through": iso(through), "services": rows,
                   "gross": _usd(sum(r["gross"] for r in rows)), "credits": _usd(sum(r["credits"] for r in rows)),
                   "net": _usd(sum(r["net"] for r in rows)),
                   "ledger_gemini": _usd(ledger.spent_by_provider().get("gemini", 0.0))}
        for account in ACCOUNT_SERVICES:
            reading = ledger.latest_credit(account)
            if reading is not None and first <= reading[0]:  # else the hours between them are on no bill we have
                net = store.net_after(account, reading[0])
                balances.append({"provider": account, "reading": _usd(reading[1]), "read_at": iso(reading[0]),
                                 "net_since": _usd(net), "left": _usd(reading[1] - net), "through": iso(through)})

    quotas = [{"group": r["label"], "window": r["span"], "remaining_pct": r["remaining_pct"],
               "resets_at": iso(r["resets_at"]), "read_at": iso(r["read_at"]),
               # the window has started again since it was read, so what was left then says nothing now
               "stale": r["resets_at"] is not None and r["resets_at"] <= at}
              for r in store.quotas("antigravity")]
    return {"generated_at": iso(at), "sources": sources, "billing": billing, "balances": balances,
            "live": store.live(at), "quotas": quotas}


def lines(rep: dict[str, Any]) -> list[str]:
    """Plain text for ``ai-audit provider-usage show``."""
    out = ["Sources:"]
    for s in rep["sources"]:
        out.append(f"  {s['id']:12s} {s['status']:6s} last read {s['ok_at'] or 'never'}"
                   + (f" · {s['detail']}" if s["detail"] else ""))
    if b := rep["billing"]:
        out.append(f"Google's bill from {b['month_start']}, through {b['through']} (USD): ${b['net']:,.2f} net = "
                   f"${b['gross']:,.2f} cost, ${b['credits']:,.2f} credits")
        out += [f"  {r['service'][:40]:40s} ${r['net']:>10,.2f} net  ${r['gross']:>10,.2f} cost  "
                f"${r['credits']:>10,.2f} credits" for r in b["services"]]
        out.append(f"  (this auditor's ledger has ${b['ledger_gemini']:,.2f} of Gemini calls)")
    out += [f"Balance {x['provider']}: ${x['left']:,.2f} left = ${x['reading']:,.2f} read {x['read_at']} minus "
            f"${x['net_since']:,.2f} billed since, through {x['through']}" for x in rep["balances"]]
    if live := rep["live"]:
        out.append("Live usage, the 24 h up to each project's last read:")
        out += [f"  {r['service']} {r['credential'] or '(no key)'}: {r['day']:,.0f} requests ({r['hour']:,.0f} in the last "
                f"hour), {r['failed']:,.0f} failed" for r in live["requests"]]
        out += [f"  {r['model']}: {r['day']:,.0f} output tokens ({r['hour']:,.0f} in the last hour)"
                for r in live["output_tokens"]]
        out += [f"  {r['model']} {r['limit_name']}: {'?' if r['used'] is None else format(r['used'], ',.0f')} of "
                f"{'?' if r['limit'] is None else format(r['limit'], ',.0f')}, refused {r['refused']:,.0f}"
                for r in live["limits"]]
    for q in rep["quotas"]:
        left = "unknown" if q["stale"] or q["remaining_pct"] is None else f"{math.floor(q['remaining_pct'])}% left"
        when = ("has reset since it was read" if q["stale"] else f"resets {q['resets_at']}" if q["resets_at"]
                else "not started" if q["remaining_pct"] == 100 else "reset time unknown")
        out.append(f"Antigravity {q['group']} {q['window'] or '(window not given)'}: {left}, {when} (read {q['read_at']})")
    return out
