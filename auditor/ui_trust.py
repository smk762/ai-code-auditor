"""The trust pages' data, cut to what each page shows (``web/src/app/ui/trust``).

``trust.json`` is close to a megabyte, most of it ``by_unit`` and ``by_scope``, which no page reads. Each function
here takes parts of a document something else builds (``trust_metrics``, ``trust_status``, ``trust_policy``,
``trust_eval``) and changes none of its numbers: a page, the CLI and an agent reading the whole document see the same
ones. The whole documents stay at ``/audit/trust.json``, ``/audit/trust/ranks.json``, ``/audit/trust/policy.json``
and ``/audit/trust/eval.json``.
"""
from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

CAUSE_EXAMPLES = 8  # packs linked per cause; the count beside them is of all


def _keep(d: Mapping[str, Any], keys: Iterable[str]) -> dict[str, Any]:
    return {k: d.get(k) for k in keys}


def headline(report: Mapping[str, Any]) -> dict[str, Any]:
    """The headline numbers, from the trust report (``trust_metrics.load_report``)."""
    fr, prs, gc = report["false_resolve"], report.get("agent_prs"), report["gc"]
    return {
        "generated_at": report["generated_at"],
        "inputs": _keep(report["inputs"], ("finding_packs", "open_finding_packs", "runs", "first_scan")),
        "unverified_packs": report["headline"].get("unverified_packs") or 0,
        "false_resolve": _keep(fr, ("validator", "lint_only", "manual", "rate", "since_bar", "lint_only_since_bar",
                                    "rate_since_bar", "waiver_rate", "window")),
        "recurrence": _keep(report["recurrence"], ("observed", "regressed", "disputed", "disputed_rereports",
                                                   "pending", "unlanded", "rate")),
        "agent_prs": None if prs is None else _keep(prs, ("observed", "mature", "reverted", "fixed_forward", "rate",
                                                          "mature_days")),
        "scan_persistence": _keep(report["scan_persistence"], ("findings", "refound", "rate")),
        "reopen_rate": report["reopen"].get("rate"),
        "gc": {**_keep(gc, ("closed", "rate")), "not_gc": gc.get("not_gc")},
    }


def evidence(report: Mapping[str, Any]) -> dict[str, Any]:
    """Why packs end without a test, whether the tests show the bug, what nothing has run, and the rates per repo."""
    resolve, back, scans = (report[k]["by_repo"] for k in ("false_resolve", "recurrence", "scan_persistence"))
    repos = [{"repo": r,
              "validator": (resolve.get(r) or {}).get("validator", 0), "lint_rate": (resolve.get(r) or {}).get("rate"),
              "observed": (back.get(r) or {}).get("observed", 0), "regressed": (back.get(r) or {}).get("regressed", 0),
              "disputed": (back.get(r) or {}).get("disputed", 0), "persistence": (scans.get(r) or {}).get("rate")}
             for r in sorted({*resolve, *back, *scans})]
    causes = report["outcome_causes"]
    return {
        "generated_at": report["generated_at"], "repos": repos,
        "causes": {**_keep(causes, ("causes", "total", "by_cause", "by_outcome", "by_repo", "precision")),
                   "examples": {c: [_keep(e, ("pack_id", "repo", "title")) for e in ex[:CAUSE_EXAMPLES]]
                                for c, ex in causes["examples"].items()}},
        "fidelity": _keep(report["repro_fidelity"], ("repro_resolved", "labels", "n", "min_sample", "status",
                                                     "exercises_rate")),
        "runtime": {**_keep(report["runtime_unchecked"], ("total", "by_repo", "not_runtime")),
                    "items": [_keep(i, ("pack_id", "repo", "title", "needs", "waiver", "resolved_at"))
                              for i in report["runtime_unchecked"]["items"]]},
    }


def activity(report: Mapping[str, Any]) -> dict[str, Any]:
    """Packs that came back, the agents' merged PRs and the weekly finding flow."""
    prs = report.get("agent_prs")
    return {
        "generated_at": report["generated_at"],
        "recurrences": [_keep(e, ("pack_id", "repo", "path", "title", "kind", "resolved_at", "resolve_note", "evidence"))
                        for e in report["recurrence"]["examples"]],
        "recurrences_total": sum(int(report["recurrence"].get(k) or 0) for k in ("regressed", "disputed", "reverted")),
        "agent_prs": None if prs is None else {
            **_keep(prs, ("merged", "mature_days", "attribution")),
            "prs": [_keep(p, ("repo", "number", "title", "url", "merged_at", "pack_ids", "agent", "attribution",
                              "attribution_problem", "claimed_agents", "mature", "observed", "reverts", "fixes"))
                    for p in prs["prs"]]},
        "flow": report["flow"],
    }


def units(output_dir: str | Path) -> dict[str, Any]:
    """Every agent and tier with a history as one row, from ``trust_status.build``: the numbers the ranks page lists.
    One unit in full is ``/audit/trust/ranks.json?agent=&tier=``. Raises ValueError for an invalid autonomy config."""
    from auditor import harm_labels, trust_status

    doc = trust_status.build(output_dir)
    waiting = harm_labels.pending(output_dir)
    rows = []
    for c in doc["units"]:
        if not c["history"]:
            continue
        run, needs = c["run"], c["next"]["needs"]
        rows.append({
            **_keep(c, ("unit", "agent", "tier", "in_state", "rank", "badges")),
            "may_merge": c["unlocks"]["may_merge"], "merge_by_grant": c["unlocks"]["route_may_merge_by_grant"],
            "next_rank": c["next"]["rank"], "blocker": needs[0]["text"] if needs else None, "blockers": len(needs),
            "run": run["run"], "n": run["n"], "fraction": c["next"]["progress"]["fraction"], "harms": run["harms"],
            "maturing": run["maturing"]["count"], "waiting_labels": run["candidates"]["count"],
            **_keep(c["effectiveness"], ("verdict", "came_back", "packs", "min_sample", "lower", "upper", "tolerance"))})
    return {
        **_keep(doc, ("generated_at", "refreshed_at", "state_has_ranks", "policy", "grants_live", "suspensions_active",
                      "harm_label_page")),
        "pending_harm_candidates": len(waiting),
        "pending_harm_candidates_verified": sum(1 for c in waiting if c.get("counts")),
        "units": rows,
        "no_history": [_keep(c, ("agent", "tier", "rank")) for c in doc["units"] if not c["history"]],
    }


def gates(output_dir: str | Path) -> dict[str, Any]:
    """The reliability gates as the code defines them (``trust_policy.gates``), each with its last reading, its bounds
    and whether a fail suspends everything, and the epic's exit criteria. ``summary`` and ``exit`` are None before the
    first ``ai-audit eval trust``."""
    from auditor import trust_eval, trust_policy

    try:
        latest = json.loads((Path(output_dir) / trust_eval.REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        latest = {}
    if not isinstance(latest, dict):
        latest = {}
    readings = latest.get("gates")
    read = {g.get("id"): g for g in readings if isinstance(g, dict)} if isinstance(readings, list) else {}
    doc = trust_policy.gates(output_dir)
    rows = [{**g, "interval": (read.get(g["id"]) or {}).get("interval"),
             "bound_note": (read.get(g["id"]) or {}).get("bound_note") or ""} for g in doc["gates"]]
    return {**doc, "gates": rows, "summary": latest.get("summary"), "exit": latest.get("exit")}


def policy_rules(doc: Mapping[str, Any]) -> dict[str, Any]:
    """``trust_policy.build``'s rules: everything but the units, the gates and the merge and tag routes."""
    return {**_keep(doc, ("generated_at", "profile", "defines", "earned")),
            "unlocks": _keep(doc["unlocks"], ("ranks", "tokens", "model_tiers")),
            "overrides": _keep(doc["overrides"], ("suspensions", "config_overrides", "sensitive", "policy_paths",
                                                  "merge_caps"))}


def policy_merge(doc: Mapping[str, Any]) -> dict[str, Any]:
    """What the merge route needs to merge a PR, and what a merge grant is. The live ones are ``grants.json``."""
    return {"merge_route": doc["unlocks"]["merge_route"],
            "merge_grants": _keep(doc["overrides"]["merge_grants"], ("rule", "source"))}


def policy_tag(doc: Mapping[str, Any]) -> dict[str, Any]:
    """What the tag route needs to tag a repo, and the live tag grants without the route's answer for each (that reads
    GitHub: ``tag-grants.json``)."""
    return {"tag_route": doc["unlocks"]["tag_route"], "tag_grants": doc["overrides"]["tag_grants"]}


def change_page(report: Mapping[str, Any], *, state: str = "", limit: int | None = None,
                offset: int = 0) -> dict[str, Any]:
    """``harness_changes.report`` with only the changes in *state*, ``limit`` of them from *offset*. The counts and
    the spend stay those of every change; ``total`` is how many are in *state*."""
    rows = [c for c in report["changes"] if not state or c["state"] == state]
    return {**report, "changes": rows[offset:] if limit is None else rows[offset:offset + limit], "total": len(rows)}
