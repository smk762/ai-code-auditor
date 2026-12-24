"""Spend: usage by section, the forecast, cost efficiency and pack savings."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from auditor.api_models import answers
from auditor.api_models.spend import (
    CostReport,
    Forecast,
    GoogleUsage,
    PlanWindows,
    PrUsageReport,
    SavingsHistory,
    SavingsReport,
    UsageBudget,
    UsageBurn,
    UsageLanes,
    UsageModels,
)
from auditor.routes import UI_TAG, output_dir

router = APIRouter(tags=[UI_TAG])

UsageRange = Literal["month", "7d", "14d", "30d", "90d"]


@router.get("/audit/usage/budget.json", responses=answers(UsageBudget))
def get_usage_budget() -> JSONResponse:
    """This budget month against its cap, budget and credit left per provider account, and each lane against its cap:
    those fields of ``/audit/usage.json``, as it serves them."""
    from auditor.usage_dashboard import usage_section

    return JSONResponse(usage_section("budget"))


@router.get("/audit/usage/burn.json", responses=answers(UsageBurn))
def get_usage_burn() -> JSONResponse:
    """Cumulative spend per day of the budget month and its projection to the reset, from ``/audit/usage.json``."""
    from auditor.usage_dashboard import usage_section

    return JSONResponse(usage_section("burn"))


@router.get("/audit/usage/lanes.json", responses=answers(UsageLanes))
def get_usage_lanes(range: UsageRange = "month") -> JSONResponse:
    """Spend per day and lane, per hour, and the processes and hours that spent most, from ``/audit/usage.json``."""
    from auditor.usage_dashboard import usage_section

    return JSONResponse(usage_section("lanes", range))


@router.get("/audit/usage/models.json", responses=answers(UsageModels))
def get_usage_models(range: UsageRange = "month") -> JSONResponse:
    """Spend per provider and model, this budget month, last and in the range, from ``/audit/usage.json``."""
    from auditor.usage_dashboard import usage_section

    return JSONResponse(usage_section("models", range))


@router.get("/audit/usage/google.json", responses=answers(GoogleUsage))
def get_usage_google() -> JSONResponse:
    """What Google says was billed and used, and Antigravity's quota windows, read from ``argus-tally``
    (``auditor/tally_client.py``), with each source's state. Read-only: it asks Google nothing."""
    from auditor.tally_client import google_usage

    return JSONResponse(google_usage())


@router.get("/audit/usage/windows.json", responses=answers(PlanWindows))
def get_usage_windows() -> JSONResponse:
    """Each provider plan window's burn rate against its time to reset: used and left, the rate so far and over the
    recent readings, the projection to the reset (spare, or running out and when) with what it was worked out from,
    or why there is none, read from ``argus-tally`` (``auditor/tally_client.py``). Read-only: it asks no provider
    anything."""
    from auditor.tally_client import plan_windows

    return JSONResponse(plan_windows())


@router.get("/audit/usage/forecast.json", responses=answers(Forecast))
def get_usage_forecast(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Each scheduled paid run in the next 7 days, its expected cost per stage and basis, and the caps it would
    breach (``auditor/spend_forecast.py``); the watchdog warns of those within ``spend.warn_hours_before``.
    Read-only, like usage.json."""
    from auditor.spend_forecast import forecast

    return JSONResponse(forecast(out_dir))


@router.get("/audit/cost/efficiency.json", responses=answers(CostReport))
def get_cost_efficiency_json(since: str | None = None, until: str | None = None,
                             out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Cost efficiency (#546 task 7): cost per successful outcome by action type, model and tier, the spend that
    achieved nothing by cause, cheaper-model cells with their verdicts, lanes that spend with no outcome measure, and
    estimates for unpriced work (``auditor/cost_efficiency.py``). Serves the report the nightly tail and
    ``POST /audit/cost/refresh`` write (the last 30 days, with ``generated_at``): building one is seconds of CPU, which
    never runs in this process. Another window is the CLI's: ``ai-audit cost-efficiency --since … --until …``.
    Read-only and display only: cost never moves a rank."""
    from auditor import cost_efficiency

    if since or until:
        raise HTTPException(status_code=400, detail=(
            "The API serves the stored report for the last 30 days only: building another window is seconds of CPU "
            "the API doesn't run. Use `ai-audit cost-efficiency --since <date> --until <date>` on the host."))
    rep = cost_efficiency.load_report(out_dir)
    if rep is None:
        raise HTTPException(status_code=404, detail=(
            "No cost efficiency report yet: it is written after each nightly audit, or POST /audit/cost/refresh."))
    return JSONResponse(rep)


@router.get("/audit/cost/prs.json", responses=answers(PrUsageReport))
def get_cost_prs_json(limit: int = Query(200, ge=0, le=5000), out_dir: str = Depends(output_dir)) -> JSONResponse:
    """What each PR cost (#1612): tokens, billed dollars and, never added to them, an estimate at list prices, from the
    interactive and loop sessions that worked on it, with what no PR accounts for by reason
    (``auditor/pr_usage.py``). ``prs`` holds the *limit* costliest of ``prs_total``, all in the enabled repos of the
    ecosystem config; every other repo's are one nameless line, ``outside``, and the totals count both.
    Serves the last 30 days and today as the nightly step wrote them (``generated_at``). Another window is the CLI's:
    ``ai-audit pr-usage --since … --until …``. Read-only and display only: no cap, gate or rank reads it."""
    from auditor import pr_usage

    rep = pr_usage.load_report(out_dir)
    if rep is None:
        raise HTTPException(status_code=404, detail=(
            "No usage per PR yet: it is written after each nightly audit. `ai-audit pr-usage` builds one on the host."))
    rep = pr_usage.hide_outside(rep, pr_usage.covered_repos())  # a repo may have been disabled since the night
    return JSONResponse({**rep, "prs_total": len(rep["prs"]), "prs": rep["prs"][:limit]})


@router.get("/audit/pack-savings.json", responses=answers(SavingsReport | SavingsHistory))
def get_pack_savings_json(history: bool = False, out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Estimated token savings from agent packs (latest report, or the trend with ?history=1)."""
    from auditor.pack_savings import load_history, load_report

    if history:
        return JSONResponse({"history": load_history(out_dir)})
    report = load_report(out_dir)
    if report is None:
        raise HTTPException(
            status_code=404,
            detail="No pack savings yet: run `ai-audit pack-savings` or POST /audit/pack-savings/refresh.",
        )
    return JSONResponse(report)
