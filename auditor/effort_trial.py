"""The fix loop's thinking trial: a share of each named model's packs runs at a lower reasoning effort, the rest at the
provider's default, so the two can be compared on like work (``fix_loop_effort`` in ``config/models.yaml``).

A comparison (``auditor/comparisons.py``) tells its arms apart by model, so it can't split one model by effort. This
deal is made after it, inside the model the pack was given: ``sha256("<salt>:<pack id>")`` alone decides it
(``auditor/hash_deal.py``), so a pack keeps its effort on every retry, and its PR's CI fixes run at the same one. Review
sessions are left at the default: they judge another session's work.

Each session's run-log line says which side it was on (``effort_arm``: the effort, or ``default``), and :func:`report`
(``ai-audit compare effort``) counts only lines that do, so sessions from before the trial are never its control.
It informs a person; it moves no rank and changes no route.
"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from auditor.hash_deal import point
from auditor.model_registry import REGISTRY, EffortTrial

DEFAULT = "default"


def deal(model: str, pack_id: str, trial: EffortTrial | None = None) -> str:
    """The side *pack_id* is on when *model* works it: the trial's effort, :data:`DEFAULT`, or "" for a model that isn't
    in the trial (or with no trial)."""
    trial = trial or REGISTRY.fix_loop_effort
    # "gemini/gemini-helium" is in it as "gemini-helium"; the same model behind a router is not
    if trial is None or model.split("/", 1)[-1] not in trial.models:
        return ""
    return trial.effort if point(trial.salt, pack_id) < trial.share_pct else DEFAULT


def sent(arm: str) -> str:
    """The ``reasoning_effort`` a session on side *arm* sends: "" leaves it out, which is the provider's default."""
    return "" if arm == DEFAULT else arm


def _side(packs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    from auditor import cost_efficiency

    n, k = len(packs), sum(p["resolved"] for p in packs.values())
    usd = sum(p["usd"] for p in packs.values())
    per, interval = cost_efficiency.per_success(usd, k, n)
    return {"packs": n, "resolved": k, "rate": round(k / n, 4) if n else None, "usd": round(usd, 4),
            "usd_per_pack": round(usd / n, 4) if n else None, "usd_per_resolved": per,
            "usd_per_resolved_interval": interval,
            "output_tokens_per_pack": round(sum(p["out"] for p in packs.values()) / n) if n else None}


def report(output_dir: str | Path) -> dict[str, Any]:
    """Each side's packs, resolves the server credits to the session's own agent, and cost with CI fixes, per model and
    over all of them, with the gap in resolve rate and the smallest one these counts could show. Read-only."""
    from auditor import cost_efficiency
    from auditor.comparison_report import MIN_PER_ARM, detectable_gap, load_credits, load_runs

    sessions, ci, _ = load_runs(output_dir)
    credits = load_credits(output_dir)
    packs: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    for r in sorted(sessions, key=lambda r: str(r.get("started_at") or "")):
        arm, pid = str(r.get("effort_arm") or ""), str((r.get("pick") or {}).get("id") or "")
        # forced: a person picked the pack; no cost: refused or failed before the model worked
        if not arm or not pid or r.get("preflight") or r.get("tier") == "forced" or not r.get("cost_usd"):
            continue
        p = packs[str(r.get("model")), arm].setdefault(pid, {"since": str(r.get("started_at") or "")[:19], "usd": 0.0,
                                                             "out": 0, "agent": r.get("agent")})
        p["usd"] += float(r.get("cost_usd") or 0)
        p["out"] += int((r.get("tokens") or {}).get("out") or 0)
    for r in ci:
        if p := packs.get((str(r.get("model")), str(r.get("effort_arm") or "")), {}).get(str(r.get("pack_id") or "")):
            p["usd"] += float(r.get("cost_usd") or 0)
            p["out"] += int((r.get("tokens") or {}).get("out") or 0)
    for side in packs.values():
        for pid, p in side.items():
            p["resolved"] = any(agent == p["agent"] and at >= p["since"] for at, agent in credits.get(pid, []))

    trial = REGISTRY.fix_loop_effort
    low = trial.effort if trial else next((a for _, a in packs if a != DEFAULT), "low")
    both: dict[str, dict[str, dict[str, Any]]] = {low: {}, DEFAULT: {}}
    rows = []
    for model in sorted({m for m, _ in packs}):
        for arm in (low, DEFAULT):
            got = packs.get((model, arm), {})
            rows.append({"model": model, "effort": arm, **_side(got)})
            both[arm].update({f"{model} {pid}": p for pid, p in got.items()})
    a, b = _side(both[low]), _side(both[DEFAULT])
    rows += [{"model": "all", "effort": low, **a}, {"model": "all", "effort": DEFAULT, **b}]
    enough = min(a["packs"], b["packs"]) >= MIN_PER_ARM
    pooled = (a["resolved"] + b["resolved"]) / (a["packs"] + b["packs"]) if enough else None
    return {"effort": low, "running": trial is not None, "rows": rows, "enough": enough, "min_packs": MIN_PER_ARM,
            "rate_gap": round(a["rate"] - b["rate"], 4) if enough else None,
            "rate_gap_interval": cost_efficiency.diff_interval(a["resolved"], a["packs"], b["resolved"], b["packs"])
            if enough else None,
            "detectable_gap": detectable_gap(a["packs"], b["packs"], pooled)}


def render(rep: dict[str, Any]) -> str:
    def usd(v: float | None) -> str:
        return "-" if v is None else f"${v:.2f}"

    lines = [f"Fix-loop thinking trial: {rep['effort']} against the provider's default"
             + ("" if rep["running"] else " (not running now)"),
             " ".join((f"{'model':28} {'effort':8} {'packs':>5} {'resolved':>8} {'rate':>5}",
                       f"{'$/pack':>7} {'$/resolved':>10} {'out tok/pack':>12}"))]
    for r in rep["rows"]:
        rate = "-" if r["rate"] is None else f"{r['rate']:.0%}"
        out = r["output_tokens_per_pack"]
        lines.append(f"{r['model']:28} {r['effort']:8} {r['packs']:5} {r['resolved']:8} {rate:>5} "
                     f"{usd(r['usd_per_pack']):>7} {usd(r['usd_per_resolved']):>10} {'-' if out is None else out:>12}")
    if not rep["enough"]:
        lines.append(f"Not enough data: at least {rep['min_packs']} packs on each side before a gap is read.")
    else:
        lo, hi = rep["rate_gap_interval"]
        lines.append(f"Resolve rate, {rep['effort']} minus default: {rep['rate_gap'] * 100:+.0f} points, 90% interval "
                     f"{lo * 100:+.0f}..{hi * 100:+.0f}. Only a gap over ~{rep['detectable_gap'] * 100:.0f} points "
                     "would show with these counts.")
    return "\n".join(lines)
