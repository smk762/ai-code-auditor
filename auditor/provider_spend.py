"""Spend, tokens and calls per provider and per model, this budget month and the one before (the usage page's
"Spend by provider and model" card, ``spend_by_provider`` in /audit/usage.json, and ``ai-audit budget``).

Budget months start on ``spend.reset_day`` (config/limits.yaml), as the caps count them: this month runs from its
start to the next reset, last month from the start before it up to this month's start. Every profile's rows count,
since one account pays for them all (as the credit card in auditor/provider_credit.py counts them).

A row's provider is ``auditor.providers.provider_of`` its model. Anthropic, xAI and Gemini are always listed, $0
included; OpenAI and ``other`` (manual entries such as evals, local models, a model no provider prefix names) only
when they have a call or spend in either month. Manual entries count toward the Anthropic total cap but are shown as
``other`` here: they have no model, so they aren't Anthropic tokens.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from auditor.provider_credit import ALWAYS, next_reset
from auditor.providers import BY_ID, PROVIDERS, provider_of
from auditor.spend_ledger import SpendLedger, budget_month_start, get_ledger

OTHER = "other"
OTHER_LABEL = "Other (manual entries, local and unrecognised models)"
MONTHS = ("this", "last")


def _epoch(d: date) -> float:
    return datetime(d.year, d.month, d.day).timestamp()


def _blank() -> dict[str, Any]:
    return {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cost": 0.0}


def _add(into: dict[str, Any], calls: int, tin: int, tout: int, usd: float) -> None:
    into["calls"] += calls
    into["input_tokens"] += tin
    into["output_tokens"] += tout
    into["cost"] += usd


def _rounded(b: dict[str, Any]) -> dict[str, Any]:
    return {**b, "cost": round(b["cost"], 4)}


def months(today: date | None = None) -> dict[str, dict[str, str]]:
    """This and last budget month: ``start`` (inclusive) and ``until`` (the exclusive reset), ISO dates."""
    today = today or date.today()
    this = budget_month_start(today)
    last = budget_month_start(this - timedelta(days=1))
    return {"this": {"start": this.isoformat(), "until": next_reset(this).isoformat()},
            "last": {"start": last.isoformat(), "until": this.isoformat()}}


def provider_spend(ledger: SpendLedger | None = None, *, today: date | None = None) -> dict[str, Any]:
    """``months`` (as months()), ``providers`` (one entry each: ``this`` and ``last`` totals and ``models``, each
    with both months), and ``totals`` per month across every provider."""
    ledger = ledger or get_ledger()
    span = months(today)
    this_start = date.fromisoformat(span["this"]["start"])
    last_start = date.fromisoformat(span["last"]["start"])
    windows = {"this": (_epoch(this_start), None), "last": (_epoch(last_start), _epoch(this_start))}

    stats: dict[str, dict[str, Any]] = {}
    totals = {m: _blank() for m in MONTHS}
    for month, (since, until) in windows.items():
        for model, calls, tin, tout, usd in ledger.totals_by_model(since, until):
            pid = provider_of(model)
            pid = pid if pid in BY_ID else OTHER
            p = stats.setdefault(pid, {"this": _blank(), "last": _blank(), "models": {}})
            m = p["models"].setdefault(model, {"this": _blank(), "last": _blank()})
            for b in (p[month], m[month], totals[month]):
                _add(b, calls, tin, tout, usd)

    out = []
    for pid, label in [(p.id, p.label) for p in PROVIDERS] + [(OTHER, OTHER_LABEL)]:
        s = stats.get(pid)
        if s is None and pid not in ALWAYS:
            continue  # nothing in either month, and not one of the three always shown
        s = s or {"this": _blank(), "last": _blank(), "models": {}}
        models = sorted(({"model": k, "this": _rounded(v["this"]), "last": _rounded(v["last"])}
                         for k, v in s["models"].items()),
                        key=lambda m: (-m["this"]["cost"], -m["last"]["cost"], -m["this"]["calls"], m["model"]))
        out.append({"id": pid, "label": label, "this": _rounded(s["this"]), "last": _rounded(s["last"]),
                    "models": models})
    return {"months": span, "providers": out, "totals": {m: _rounded(b) for m, b in totals.items()}}


def _cell(b: dict[str, Any]) -> str:
    usd = "$" + format(b["cost"], ",.2f")
    return (f"{usd:>10} {b['calls']:>7,} calls {b['input_tokens']:>13,} in {b['output_tokens']:>12,} out")


def lines(data: dict[str, Any]) -> list[str]:
    """Plain-text lines for ``ai-audit budget``: one per provider, then its models, both months side by side."""
    t, last = data["months"]["this"], data["months"]["last"]
    head = (f"Spend per provider and model (every profile): this month from {t['start']} | "
            f"last month {last['start']} to {t['start']}")
    out = [head]
    for p in data["providers"]:
        out.append(f"  {p['id']:10s} {'':27s} {_cell(p['this'])} | {_cell(p['last'])}")
        for m in p["models"]:
            out.append(f"    {m['model'][:36]:36s} {_cell(m['this'])} | {_cell(m['last'])}")
    return out
