"""Agent trust: ranks, gates, tagging, harness changes, evidence, activity, comparisons and the policy's rules.

The whole documents an agent or the CLI reads (``/audit/trust.json``, ``/audit/trust/policy.json``,
``/audit/trust/eval.json``) stay in ``audit_api``; the pages read the parts of them they show (``auditor/ui_trust.py``).
The grants and their writes are in ``api_merge``, with the person-only auth.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from auditor.api_models import answers
from auditor.api_models.trust import (Comparisons, Finders, HarnessChanges, PackArm, TagForecast, Tagging, TrustActivity,
                                      TrustEarned, TrustEvidence, TrustFlow, TrustGates, TrustHeadline, TrustHistory,
                                      TrustRanks, TrustUnits, WriteRequests)
from auditor.api_models.trust_policy import PolicyMerge, PolicyRules, PolicyTag
from auditor.public_errors import public_error
from auditor.routes import UI_TAG, output_dir

router = APIRouter(tags=[UI_TAG])


def _report(out_dir: str) -> dict[str, Any]:
    from auditor.trust_metrics import load_report

    report = load_report(out_dir)
    if report is None:
        raise HTTPException(status_code=404,
                            detail="No trust metrics yet: run `ai-audit trust` or POST /audit/trust/refresh.")
    return report


@router.get("/audit/trust/headline.json", responses=answers(TrustHeadline))
def get_trust_headline_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """The headline numbers of ``/audit/trust.json``, without its per-repo, per-scope and per-unit tables."""
    from auditor import ui_trust

    return JSONResponse(ui_trust.headline(_report(out_dir)))


@router.get("/audit/trust/history.json", responses=answers(TrustHistory))
def get_trust_history_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """The recorded headline trend, oldest first: the same rows as ``/audit/trust.json?history=1``."""
    from auditor.trust_metrics import load_history

    return JSONResponse({"history": load_history(out_dir)})


@router.get("/audit/trust/evidence.json", responses=answers(TrustEvidence))
def get_trust_evidence_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """From ``/audit/trust.json``: why packs end unverified or waived, whether repro tests show the bug, fixes nothing
    has run against a live system, and the rates per repo."""
    from auditor import ui_trust

    return JSONResponse(ui_trust.evidence(_report(out_dir)))


@router.get("/audit/trust/activity.json", responses=answers(TrustActivity))
def get_trust_activity_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """From ``/audit/trust.json``: the packs that came back, the agents' merged PRs and the weekly finding flow."""
    from auditor import ui_trust

    return JSONResponse(ui_trust.activity(_report(out_dir)))


@router.get("/audit/trust/gates.json", responses=answers(TrustGates))
def get_trust_gates_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Every reliability gate with its threshold, minimum sample, last reading, bounds and whether a fail suspends
    everything, plus the epic's exit criteria (None before the first evaluation)."""
    from auditor import ui_trust

    return JSONResponse(ui_trust.gates(out_dir))


@router.get("/audit/trust/units.json", responses=answers(TrustUnits))
def get_trust_units_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Every agent and tier with a history as one row: rank, harm run, effectiveness and what blocks the next rank.
    The same numbers as ``ranks.json``, which gives one unit in full. 500 when the autonomy config is invalid."""
    from auditor import ui_trust

    try:
        return JSONResponse(ui_trust.units(out_dir))
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"the autonomy config is invalid: {public_error(exc)}") from exc


@router.get("/audit/trust/flow.json", responses=answers(TrustFlow))
def get_trust_flow_json(repo: str = "", range: Literal["day", "week"] = "week", out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Which packs each agent claimed in the stored action record's window (7 days), by risk tier, and who would merge
    their fixes now: a person, the server on the agent's rank, or the server on a grant. ``repo`` keeps one repo's;
    ``range`` is the last ``day`` or ``week`` of the stored record (a month waits on a longer stored summary).
    404 before the first stored record; 500 when the autonomy config is invalid."""
    from auditor import trust_flow

    try:
        return JSONResponse(trust_flow.build(out_dir, repo=repo, range_=range))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc.args[0])) from exc
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"the autonomy config is invalid: {public_error(exc)}") from exc


@router.get("/audit/trust/earned.json", responses=answers(TrustEarned))
def get_trust_earned_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """What each agent has earned, by risk tier: its merged PRs that count toward a rank (the clean mature run),
    those still maturing, unproven or harmful, and the run its rank asks for. Counts from the autonomy state, not
    packs claimed (that is ``flow.json``). 500 when the state cannot be read."""
    from auditor import trust_flow

    try:
        return JSONResponse(trust_flow.earned(out_dir))
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise HTTPException(status_code=500, detail=f"the autonomy state is invalid: {public_error(exc)}") from exc


@router.get("/audit/trust/tagging/state.json", responses=answers(Tagging))
def get_trust_tagging_state_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """The tag levels and their conditions, the live tag grants, the last tags made and the last nightly step: the
    ``tagging`` block of ``ranks.json``. Local files only; what the next tag would do is ``tagging.json``."""
    from datetime import UTC, datetime

    from auditor import trust_status

    return JSONResponse(trust_status.tagging(Path(out_dir), datetime.now(UTC)))


def _policy(out_dir: str) -> dict[str, Any]:
    from auditor import trust_policy
    from auditor.comparisons import ComparisonsError

    try:
        return trust_policy.build(out_dir)
    except ComparisonsError as exc:
        raise HTTPException(status_code=500, detail=f"the comparisons config is invalid: {public_error(exc)}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"the autonomy config is invalid: {public_error(exc)}") from exc


@router.get("/audit/trust/policy/rules.json", responses=answers(PolicyRules))
def get_trust_policy_rules_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """From ``/audit/trust/policy.json``: what defines trust, how it is earned, what it unlocks, what overrides it."""
    from auditor import ui_trust

    return JSONResponse(ui_trust.policy_rules(_policy(out_dir)))


@router.get("/audit/trust/policy/merge.json", responses=answers(PolicyMerge))
def get_trust_policy_merge_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """From ``/audit/trust/policy.json``: the merge route, its conditions and credential, and what a merge grant is."""
    from auditor import ui_trust

    return JSONResponse(ui_trust.policy_merge(_policy(out_dir)))


@router.get("/audit/trust/policy/tag.json", responses=answers(PolicyTag))
def get_trust_policy_tag_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """From ``/audit/trust/policy.json``: the tag route and its conditions, what a tag grant is, and the live ones."""
    from auditor import ui_trust

    return JSONResponse(ui_trust.policy_tag(_policy(out_dir)))


@router.get("/audit/actions.json", responses=answers(WriteRequests))
def get_actions_json(days: int = 14, out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Write requests and refusals per route per day from the append-only action log (#269). Read-only."""
    from auditor import action_log

    return JSONResponse(action_log.summary(out_dir, days=max(1, min(days, 90))))


@router.get("/audit/trust/ranks.json", responses=answers(TrustRanks))
def get_trust_ranks_json(agent: str = "", tier: str = "", out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Where each agent stands in each tier (#546 task 8): ``trust_status.build``, the same answer as ``ai-audit trust
    status``. Read-only, no GitHub call. 422 for an unknown tier; 500 when the autonomy config is invalid."""
    from auditor import risk, trust_status

    if tier and not risk.is_tier(tier):
        raise HTTPException(status_code=422, detail=f"tier must be one of {list(risk.TIERS)}")
    try:
        return JSONResponse(trust_status.build(out_dir, agent=agent.strip(), tier=tier))
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"the autonomy config is invalid: {public_error(exc)}") from exc


TAG_FORECAST_TTL_S = 300  # GitHub is read a few times per granted repo and level: one answer serves reloads for this long
_tag_forecast_cache: dict[str, Any] = {"key": None, "at": 0.0, "doc": None}
_tag_forecast_lock = threading.Lock()


@router.get("/audit/trust/tagging.json", responses=answers(TagForecast))
def get_trust_tagging_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """For each repo with a live tag grant, what the tag route would do at each level now, or the reason it wouldn't
    (``trust_status.tag_forecast``: ``server_tag.decide``, which reads the forge with the read token and creates
    nothing). The trust page loads it after the rest. One answer is kept ``TAG_FORECAST_TTL_S`` seconds, until the
    live grants change. Read-only, no auth."""
    from auditor import tag_grants, trust_status

    # the grants' content, not only their ids: a grant changed in place (same id, another level) is a new answer
    grants = sorted(json.dumps(g, sort_keys=True, default=str) for g in tag_grants.live(out_dir))
    key = json.dumps([out_dir, grants])
    with _tag_forecast_lock:
        c = dict(_tag_forecast_cache)
    if c["key"] == key and c["doc"] is not None and time.monotonic() - c["at"] < TAG_FORECAST_TTL_S:
        return JSONResponse({**c["doc"], "cached": True})
    doc = trust_status.tag_forecast(out_dir)
    with _tag_forecast_lock:
        _tag_forecast_cache.update(key=key, at=time.monotonic(), doc=doc)
    return JSONResponse({**doc, "cached": False})


@router.get("/audit/trust/comparisons.json", responses=answers(Comparisons))
def get_trust_comparisons_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """The hash-split comparisons' paired report (#546 task 6, ``auditor/comparison_report.py``): per comparison
    and arm, packs assigned, attempted, resolved with credited evidence, wontfix, errors, skipped and why, later
    outcomes and cost per resolved pack; per pair, the gap with its interval and what the n can detect. Serves the
    report the nightly tail, the pack loop and ``POST /audit/trust/comparisons/refresh`` write: building one walks
    the whole pack index, which never runs in this process. It informs a person: nothing reads it to move a rank."""
    from auditor import comparison_report

    rep = comparison_report.load_report(out_dir)
    if rep is None:
        raise HTTPException(status_code=404, detail=(
            "No comparisons report yet: it is written after each nightly audit and pack-loop run, or POST "
            "/audit/trust/comparisons/refresh, or `ai-audit compare report` on the host."))
    return JSONResponse(rep)


@router.get("/audit/trust/finders.json", responses=answers(Finders))
def get_trust_finders_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """What each model of the finders mix found in the batch review (#1636, ``auditor/finder_report.py``): units
    reviewed and deferred, findings, what became of them and cost, each rate with its n and 95% interval; per pair of
    models better, worse or not_enough_data. The report the nightly audit or ``ai-audit mix report`` stored."""
    from auditor import finder_report

    rep = finder_report.load_report(out_dir)
    if rep is None:
        raise HTTPException(status_code=404, detail="No finder report yet: the nightly audit writes it, or run "
                                                    "`ai-audit mix report` on the host.")
    return JSONResponse(rep)


@router.get("/audit/trust/comparisons/assign", responses=answers(PackArm))
def get_trust_comparison_assign(pack: str = Query(..., min_length=1, max_length=200),
                                out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Which comparison and arm *pack* falls in, and why: each comparison of its tier in order with the hash it
    computed, and the route the pack loop would give it now. Read-only; 404 for a pack the index doesn't hold."""
    from auditor import comparison_report
    from auditor.comparisons import ComparisonsError

    try:
        return JSONResponse(comparison_report.assign(out_dir, pack))
    except comparison_report.NotFound:
        raise HTTPException(status_code=404, detail=f"no pack {pack!r} in the pack index") from None
    except ComparisonsError as exc:
        raise HTTPException(status_code=500, detail=f"the comparisons config is invalid: {public_error(exc)}") from exc


@router.get("/audit/trust/harness-changes.json", responses=answers(HarnessChanges))
def get_harness_changes_json(
    state: str = Query(default="", description="waiting | as_expected | no_change | contrary | insufficient"),
    limit: int | None = Query(default=None, ge=1, le=500, description="changes returned; all of them by default"),
    offset: int = Query(default=0, ge=0),
    out_dir: str = Depends(output_dir),
) -> JSONResponse:
    """Harness change log (#223), newest first: each change, the metric that judges it, and its latest verdict. The
    counts and the spend are of every change, whatever the filter; ``total`` is how many the filter leaves."""
    from auditor import ui_trust
    from auditor.harness_changes import report

    return JSONResponse(ui_trust.change_page(report(out_dir), state=state, limit=limit, offset=offset))
