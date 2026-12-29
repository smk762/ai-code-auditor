"""What the fix loop's thinking trial (``auditor/effort_trial.py``) came to: ``ai-audit compare effort``.

Apart from the deal, which ``pack_loop`` imports, since the run logs' readers import ``pack_loop``. Read-only; it informs
a person and moves no rank.
"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from auditor import comparison_report, cost_efficiency
from auditor.effort_trial import DEFAULT
from auditor.model_outage import worked_usd
from auditor.model_registry import REGISTRY

UNNAMED = "fix-effort-1"  # the first trial: its earliest lines (from 2026-12-24) name a side and no salt


def _side(packs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    n, k = len(packs), sum(p["resolved"] for p in packs.values())
    usd = sum(p["usd"] for p in packs.values())
    per, interval = cost_efficiency.per_success(usd, k, n)
    return {"packs": n, "resolved": k, "rate": round(k / n, 4) if n else None, "usd": round(usd, 4),
            "usd_per_pack": round(usd / n, 4) if n else None, "usd_per_resolved": per,
            "usd_per_resolved_interval": interval,
            "output_tokens_per_pack": round(sum(p["out"] for p in packs.values()) / n) if n else None}


def _salt(r: dict[str, Any]) -> str:
    """The trial a run-log line belongs to, "" for none."""
    return str(r.get("effort_salt") or (UNNAMED if r.get("effort_arm") else ""))


def report(output_dir: str | Path) -> dict[str, Any]:
    """Each side's packs, resolves the server credits to the session's own agent, and cost with CI fixes, per model and
    over all of them, with the gap in resolve rate and the smallest one these counts could show. One trial's sessions
    only: the running one's, or the last one's when none runs. Read-only."""
    sessions, ci, _ = comparison_report.load_runs(output_dir)
    trial = REGISTRY.fix_loop_effort
    last = max((r for r in sessions if _salt(r)), key=lambda r: str(r.get("started_at") or ""), default={})
    salt = trial.salt if trial else _salt(last)
    forced: dict[tuple[str, str], list[str]] = defaultdict(list)  # when a person ran a model on a pack
    for r in sessions:
        if r.get("tier") == "forced":
            forced[str(r.get("model")), str((r.get("pick") or {}).get("id") or "")].append(str(r.get("started_at") or "")[:19])

    def ours(model: str, pid: str, since: str, at: str) -> bool:
        """Whether what happened to the pack at *at* follows the trial's session, not a person's forced one after it."""
        return at >= since and not any(since <= f <= at for f in forced[model, pid])

    # another salt deals the packs anew: with its sessions in, one pack could be on both sides
    sessions, ci = ([r for r in rows if salt and _salt(r) == salt] for rows in (sessions, ci))
    credits = comparison_report.load_credits(output_dir)
    packs: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    for r in sorted(sessions, key=lambda r: str(r.get("started_at") or "")):
        arm, pid = str(r.get("effort_arm") or ""), str((r.get("pick") or {}).get("id") or "")
        # forced: a person picked the pack; no cost, or one for tries nothing answered: the model never worked
        if not arm or not pid or r.get("preflight") or r.get("tier") == "forced" or not worked_usd(r):
            continue
        p = packs[str(r.get("model")), arm].setdefault(pid, {"since": str(r.get("started_at") or "")[:19], "usd": 0.0,
                                                             "out": 0, "agent": r.get("agent")})
        p["usd"] += float(r.get("cost_usd") or 0)
        p["out"] += int((r.get("tokens") or {}).get("out") or 0)
    for r in ci:
        fixed = packs.get((str(r.get("model")), str(r.get("effort_arm") or "")), {}).get(str(r.get("pack_id") or ""))
        if fixed and ours(str(r.get("model")), str(r.get("pack_id")), fixed["since"], str(r.get("started_at") or "")):
            fixed["usd"] += float(r.get("cost_usd") or 0)
            fixed["out"] += int((r.get("tokens") or {}).get("out") or 0)
    for (model, _), side in packs.items():
        for pid, p in side.items():
            p["resolved"] = any(agent == p["agent"] and ours(model, pid, p["since"], at) for at, agent in credits.get(pid, []))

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
    enough = min(a["packs"], b["packs"]) >= comparison_report.MIN_PER_ARM
    pooled = (a["resolved"] + b["resolved"]) / (a["packs"] + b["packs"]) if enough else None
    return {"effort": low, "salt": salt, "running": trial is not None, "rows": rows, "enough": enough,
            "min_packs": comparison_report.MIN_PER_ARM,
            "rate_gap": round(a["rate"] - b["rate"], 4) if enough else None,
            "rate_gap_interval": cost_efficiency.diff_interval(a["resolved"], a["packs"], b["resolved"], b["packs"])
            if enough else None,
            "detectable_gap": comparison_report.detectable_gap(a["packs"], b["packs"], pooled)}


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
