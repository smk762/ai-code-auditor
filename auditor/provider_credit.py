"""Per-provider budget left, credit left and run-out warning (the usage page, ``ai-audit budget``).

Budget left: this budget month's cap minus this month's spend. Anthropic's cap is ``spend.total_usd`` (the total
counts Anthropic, manual entries and anything else not an outside provider's); each outside provider's is
``spend.providers.<id>_usd`` (config/limits.yaml). No cap = no budget figure.

Credit left: the provider account's prepaid balance. No provider has a balance API we trust, so a person records a
reading (``ai-audit credit set <provider> <usd>``, or ``POST /audit/usage/credit`` from the usage page), kept in the
spend ledger's ``credit_reading`` table with its UTC time. Credit left = the latest reading minus the ledger's spend
for that provider recorded *after* the reading (every profile's: one account pays for all). A provider with no
reading has ``credit_left: null``, shown as "unknown", never $0. The ledger only sees this auditor's calls, so
other use of the same account makes the figure high: record a fresh reading now and then; its age is shown.

Run-out: the provider's recurring burn over the trailing 7 days (manual entries and ``baseline:`` one-offs left
out, like the page's projection) divides the credit left into a projected run-out date; ``warn`` is set when that
date comes before the budget month resets, or the credit is already spent.
"""
from __future__ import annotations

import calendar
import math
from datetime import UTC, date, datetime, timedelta
from typing import Any

from auditor import limits
from auditor.providers import PROVIDERS, provider_of
from auditor.spend_ledger import (
    OUTSIDE_PROVIDERS,
    SpendLedger,
    budget_month_start,
    get_ledger,
)

# Always listed; any other provider (OpenAI) only with spend this month, a cap or a reading.
ALWAYS = ("anthropic", "xai", "gemini")
BURN_DAYS = 7
ONE_OFF_PREFIX = "baseline:"


def next_reset(start: date) -> date:
    """The day the budget month starting *start* resets: a month on, clamped to that month's length."""
    month = start.month % 12 + 1
    year = start.year + (1 if start.month == 12 else 0)
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


def account_of(model: str) -> str:
    """The account a ledger row's spend comes out of: an outside provider's own, else Anthropic's (as the caps count)."""
    pid = provider_of(model)
    return pid if pid in OUTSIDE_PROVIDERS else "anthropic"


def _recurring(model: str, note: str) -> bool:
    return model != "manual" and not note.startswith(ONE_OFF_PREFIX)


def _money(v: float | None) -> float | None:
    return None if v is None else round(v, 4)


def accounts(ledger: SpendLedger | None = None, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """One entry per provider account (``ALWAYS``, plus any other with spend, a cap or a reading)."""
    ledger = ledger or get_ledger()
    now = now or datetime.now()
    today = now.date()
    reset = next_reset(budget_month_start(today))
    month_spent = ledger.spent_by_provider()
    pcaps = limits.provider_caps()
    burn_from = today - timedelta(days=BURN_DAYS - 1)
    burn_rows = ledger.all_rows_since(datetime(burn_from.year, burn_from.month, burn_from.day).timestamp())
    burn: dict[str, float] = {}
    for _ts, model, note, usd in burn_rows:
        if _recurring(model, note):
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


def run_out(left: float, per_day: float, today: date, reset: date) -> dict[str, Any] | None:
    """The projected run-out date of *left* at *per_day*, and whether it comes before *reset*; None when no
    spend is burning it."""
    if left <= 0:
        return {"date": today.isoformat(), "days": 0, "warn": True}
    if per_day <= 0:
        return None
    days = math.floor(left / per_day)
    if days > 3650:
        return None
    when = today + timedelta(days=days)
    return {"date": when.isoformat(), "days": days, "warn": when < reset}


def record(provider: str, usd: float, note: str = "", ledger: SpendLedger | None = None) -> dict[str, Any]:
    """Record a credit reading and return the provider's account entry as it now stands."""
    ledger = ledger or get_ledger()
    ledger.record_credit(provider, usd, note)
    return next(a for a in accounts(ledger) if a["id"] == provider)


def _usd(v: float | None) -> str:
    return "-" if v is None else f"${v:,.2f}"


def line(a: dict[str, Any]) -> str:
    """One plain-text line for ``ai-audit budget``."""
    b = a["budget"]
    budget = (f"budget {_usd(b['left'])} left of {_usd(b['cap'])}" if b["cap"] is not None
              else f"budget no cap ({_usd(b['spent'])} spent)")
    c = a["credit"]
    if c is None:
        credit = f"credit unknown (no reading: ai-audit credit set {a['id']} <usd>)"
    else:
        credit = (f"credit {_usd(a['credit_left'])} left ({_usd(c['reading'])} read {c['read_at']}, "
                  f"{c['age_days']:g} d ago, {_usd(c['spent_since'])} spent since)")
    ro = a["run_out"]
    tail = ""
    if ro is not None:
        tail = (f"; WARNING runs out ~{ro['date']}, before the {a['resets']} reset" if ro["warn"]
                else f"; runs out ~{ro['date']}")
    return f"  {a['id']:10s} {budget} · {credit}{tail}{key_note(a['id'])}"


def key_note(provider: str) -> str:
    """What ``ai-audit budget`` says of the key a provider's calls go on: a warning while it is the suite's shared
    one (another service's calls bill the same key), nothing for a provider without an own key."""
    from auditor.providers import BY_ID, key_source

    p = BY_ID.get(provider)
    if not p or not p.own_env:
        return ""
    src = key_source(provider)
    if src == "shared":
        return (f"; WARNING key shared with the suite ({p.key_env}): its console counts other services' calls "
                f"too; set {p.own_env}")
    return " · own key" if src == "own" else ""
