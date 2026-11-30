"""Harness change log (#223): each change to the harness, the metric that should judge it, and what it did.

The harness is what agents and the scan run inside: the scan and class prompts, guards and their seeds, the
evidence bar, the autonomy thresholds. A change to any of them is a claim to be measured
(*Self-Improvement Memory*, arXiv:2611.18856). ``reports/harness_changes.jsonl`` is append-only and holds two
kinds of line:

- ``change``: what changed and why, the metric that judges it, the expected effect (``better``: the metric
  moves its good way; ``hold``: it doesn't get worse), the date it can be judged (``GATE_WINDOW_DAYS`` on by
  default), a ``problem`` tag grouping changes aimed at the same recurring problem, and the metric's value
  when the change was recorded (``before``).
- ``observation``: the metric's value later, with its sample, and a verdict.

A metric is a gate id from ``trust_eval.json`` (its good direction comes from the gate's ``op``, its sample
and minimum from the gate) or ``manual:<name>`` for something measured offline, such as a model eval, that is
observed by hand. The nightly gates step observes due gate metrics. A verdict is ``insufficient`` whenever
either side is below its minimum sample or unmeasured, so a thin sample never reads as confirming a change.
Nothing here moves a status, a gate or an autonomy level.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

HISTORY_NAME = "harness_changes.jsonl"
COMPONENTS = ("scan_prompt", "class_prompt", "guard", "guard_seed", "evidence_bar", "autonomy", "other")
EXPECTS = ("better", "hold")
MANUAL = "manual:"
# An insufficient nightly observation is tried again after this long, not every night.
RETRY_INSUFFICIENT = timedelta(days=7)


class HarnessChangeError(ValueError):
    """A change or observation that can't be recorded as given."""


def _out(output_dir: str | Path | None) -> Path:
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")


def _lines(out: Path) -> list[dict[str, Any]]:
    try:
        raw = (out / HISTORY_NAME).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    rows = []
    for ln in raw:
        try:
            obj = json.loads(ln)
        except ValueError:
            continue  # a bad line spoils only itself
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _append(out: Path, row: dict[str, Any]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    with (out / HISTORY_NAME).open("a", encoding="utf-8") as fh:  # append-only: nothing is ever rewritten
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def _gates(out: Path) -> dict[str, dict[str, Any]]:
    from auditor.trust_eval import REPORT_NAME

    try:
        rep = json.loads((out / REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(g.get("id")): g for g in rep.get("gates") or [] if isinstance(g, dict)}


def _gate_reading(g: dict[str, Any]) -> dict[str, Any]:
    return {"value": g.get("value"), "n": g.get("n"), "min_n": g.get("min_n"), "status": g.get("status")}


def load(output_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """Every change, oldest first, each with its ``observations`` in order."""
    changes: dict[str, dict[str, Any]] = {}
    for row in _lines(_out(output_dir)):
        if row.get("type") == "change" and row.get("id") and row["id"] not in changes:
            changes[row["id"]] = {**row, "observations": []}
        elif row.get("type") == "observation" and row.get("change_id") in changes:
            changes[row["change_id"]]["observations"].append(row)
    return list(changes.values())


def add(output_dir: str | Path | None, *, component: str, change: str, rationale: str, metric: str,
        expect: str = "better", problem: str = "", judge_days: int | None = None, better: str = "",
        before: dict[str, Any] | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Record a change. A gate metric's ``before`` is read from the current gate; a manual one takes
    *before* (``value``/``n``/``min_n``) and *better* (``up`` or ``down``) from the caller."""
    from auditor.trust_metrics import GATE_WINDOW_DAYS

    out = _out(output_dir)
    if component not in COMPONENTS:
        raise HarnessChangeError(f"component must be one of {', '.join(COMPONENTS)}")
    if expect not in EXPECTS:
        raise HarnessChangeError(f"expect must be one of {', '.join(EXPECTS)}")
    if not change.strip() or len(rationale.strip()) < 20:
        raise HarnessChangeError("say what changed, and why in at least 20 characters")
    metric = metric.strip()
    if metric.startswith(MANUAL):
        if better not in ("up", "down"):
            raise HarnessChangeError("a manual metric needs --better up or down")
        reading = {k: (before or {}).get(k) for k in ("value", "n", "min_n")}
    else:
        gate = _gates(out).get(metric)
        if gate is None:
            raise HarnessChangeError(f"{metric!r} is not a gate in trust_eval.json (run `ai-audit eval trust`), "
                                     f"and not {MANUAL}<name>")
        better = "down" if gate.get("op") == "<=" else "up"
        reading = _gate_reading(gate)
    at = now or datetime.now(UTC)
    digest = hashlib.sha256(f"{at.isoformat()}|{component}|{metric}|{change}".encode()).hexdigest()[:6]
    cid, taken = f"hc-{at:%Y%m%d}-{digest}", {c["id"] for c in load(out)}
    n = 1
    while cid in taken:  # ids are never reused: observations name them
        n += 1
        cid = f"hc-{at:%Y%m%d}-{digest}-{n}"
    row = {
        "type": "change",
        "id": cid,
        "at": at.isoformat(), "component": component, "change": change.strip(), "rationale": rationale.strip(),
        "metric": metric, "better": better, "expect": expect, "problem": problem.strip(),
        "judge_after": (at + timedelta(days=GATE_WINDOW_DAYS if judge_days is None else judge_days)).isoformat(),
        "before": reading,
    }
    _append(out, row)
    return row


def verdict(change: dict[str, Any], after: dict[str, Any]) -> str:
    """``as_expected``, ``no_change``, ``contrary`` or ``insufficient``."""
    before = change.get("before") or {}
    for side in (before, after):
        n, min_n, value = side.get("n"), side.get("min_n"), side.get("value")
        if side.get("status") == "insufficient" or value is None or n is None or min_n is None or n < min_n:
            return "insufficient"
    delta = float(after["value"]) - float(before["value"])
    if change.get("better") == "down":
        delta = -delta
    if change.get("expect") == "hold":
        return "contrary" if delta < 0 else "as_expected"
    return "as_expected" if delta > 0 else "contrary" if delta < 0 else "no_change"


def observe(output_dir: str | Path | None, change_id: str, *, after: dict[str, Any] | None = None,
            source: str = "manual", now: datetime | None = None) -> dict[str, Any]:
    """Record the metric's value now. A gate metric is read from the current gate unless *after* is given."""
    out = _out(output_dir)
    change = next((c for c in load(out) if c["id"] == change_id), None)
    if change is None:
        raise HarnessChangeError(f"no change {change_id!r}")
    if after is None:
        if change["metric"].startswith(MANUAL):
            raise HarnessChangeError("a manual metric is observed with --value, --n and --min-n")
        gate = _gates(out).get(change["metric"])
        if gate is None:
            raise HarnessChangeError(f"gate {change['metric']!r} is not in trust_eval.json")
        after = _gate_reading(gate)
    reading = {k: after.get(k) for k in ("value", "n", "min_n", "status") if k in after}
    row = {"type": "observation", "change_id": change_id, "at": (now or datetime.now(UTC)).isoformat(),
           "source": source, "after": reading, "verdict": verdict(change, reading)}
    _append(out, row)
    return row


def observe_due(output_dir: str | Path | None = None, *, now: datetime | None = None) -> dict[str, int]:
    """Nightly: observe each gate metric past its judge date that has no decisive verdict yet. An insufficient
    one is tried again after ``RETRY_INSUFFICIENT``. Manual metrics are left to whoever measures them."""
    out, now = _out(output_dir), now or datetime.now(UTC)
    counts = {"observed": 0, "not_due": 0, "decided": 0, "waiting": 0, "manual": 0}
    for c in load(out):
        if c["metric"].startswith(MANUAL):
            counts["manual"] += 1
            continue
        if datetime.fromisoformat(c["judge_after"]) > now:
            counts["not_due"] += 1
            continue
        obs = c["observations"]
        if any(o.get("verdict") != "insufficient" for o in obs):
            counts["decided"] += 1
            continue
        if obs and now - datetime.fromisoformat(obs[-1]["at"]) < RETRY_INSUFFICIENT:
            counts["waiting"] += 1
            continue
        try:
            observe(out, c["id"], source="nightly", now=now)
            counts["observed"] += 1
        except HarnessChangeError as exc:  # a gate that's gone: say so, try again next time
            logger.warning("harness change %s: %s", c["id"], exc)
    return counts


def report(output_dir: str | Path | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """Every change with its latest observation, newest first, and counts by state."""
    now = now or datetime.now(UTC)
    rows, counts = [], {"waiting": 0, "as_expected": 0, "no_change": 0, "contrary": 0, "insufficient": 0}
    for c in load(output_dir):
        last = c["observations"][-1] if c["observations"] else None
        state = last["verdict"] if last else "waiting"
        counts[state] = counts.get(state, 0) + 1
        rows.append({**{k: v for k, v in c.items() if k != "observations"}, "latest": last, "state": state,
                     "observations": len(c["observations"]),
                     "due": datetime.fromisoformat(c["judge_after"]) <= now})
    return {"changes": rows[::-1], "counts": counts}


def observe_quietly(output_dir: str | Path | None = None) -> dict[str, Any]:
    """Pipeline tail, after the gates it reads: :func:`observe_due`. Never raises."""
    try:
        return observe_due(output_dir)
    except Exception as exc:  # noqa: BLE001 — the change log is bookkeeping, never fatal
        logger.warning("harness change observations failed: %s", exc)
        return {"error": str(exc)}
